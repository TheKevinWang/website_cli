"""Cooperative deadlines for named actions, independent of diagnostic logging."""

import asyncio
import math
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .errors import OperationError, StepTimeoutError

_default_timeout: ContextVar[float | None] = ContextVar("website_cli_step_timeout", default=None)


@contextmanager
def step_timeout_scope(timeout: float | None) -> Iterator[None]:
    token = _default_timeout.set(timeout)
    try:
        yield
    finally:
        _default_timeout.reset(token)


@dataclass
class _Deadline:
    name: str
    owner: asyncio.Task[object] | None
    timer: asyncio.Timeout
    hard_due: float
    idle_due: float
    idle_timeout: float | None
    completed: int = 0

    def report(self, completed: int) -> None:
        if self.idle_timeout is None or self.owner is not asyncio.current_task():
            return
        now = asyncio.get_running_loop().time()
        if completed > self.completed and now < min(self.hard_due, self.idle_due):
            self.completed = completed
            self.idle_due = now + self.idle_timeout
            self.timer.reschedule(min(self.hard_due, self.idle_due))

    def error(self) -> StepTimeoutError:
        return StepTimeoutError(
            self.name, idle=self.idle_due < self.hard_due,
            completed=self.completed if self.idle_timeout is not None else None,
        )


_active: ContextVar[_Deadline | None] = ContextVar("website_cli_step_deadline", default=None)


def report_step_progress(completed: int) -> None:
    deadline = _active.get()
    if deadline is not None:
        if type(completed) is not int or completed < 0:
            raise OperationError("INVALID_INPUT", "Step progress must be a nonnegative integer")
        deadline.report(completed)


@asynccontextmanager
async def enforce_step_timeout(
    name: str, *, timeout: float | None, idle_timeout: float | None, inherit: bool
) -> AsyncIterator[None]:
    if timeout is None and inherit:
        timeout = _default_timeout.get()
    if timeout is None and idle_timeout is None:
        yield
        return
    for value in (timeout, idle_timeout):
        if value is not None and (not math.isfinite(value) or value <= 0):
            raise OperationError("INVALID_INPUT", "Step timeouts must be finite and positive")
    loop = asyncio.get_running_loop()
    now = loop.time()
    hard_due = now + timeout if timeout is not None else math.inf
    idle_due = now + idle_timeout if idle_timeout is not None else math.inf
    timer = asyncio.timeout_at(min(hard_due, idle_due))
    deadline = _Deadline(name, asyncio.current_task(), timer, hard_due, idle_due, idle_timeout)
    token = _active.set(deadline)
    try:
        async with timer:
            yield
            if timer.expired() or loop.time() >= min(deadline.hard_due, deadline.idle_due):
                raise deadline.error()
    except TimeoutError as error:
        if timer.expired():
            raise deadline.error() from error
        raise
    finally:
        _active.reset(token)
