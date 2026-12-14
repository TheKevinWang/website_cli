"""Task-owned physical browser coordination, including late-published locators."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from ..errors import OperationError
from ..sessions.coordination import Coordinator, physical_keys
from ..sessions.models import BrowserInstance


@dataclass
class BrowserPhysicalScope:
    stack: AsyncExitStack
    coordinator: Coordinator
    owner: asyncio.Task[object] | None
    timeout: float = 120
    keys: set[str] = field(default_factory=set)
    active: bool = True
    on_publish: Callable[[BrowserInstance], Awaitable[None]] | None = None

    async def acquire(self, keys: Iterable[str]) -> None:
        if not self.active:
            raise OperationError("RESOURCE_SCOPE_UNAVAILABLE", "Physical scope is closed")
        if self.owner is not asyncio.current_task():
            raise OperationError("NESTED_TASK_OWNERSHIP", "Physical scope belongs to another task")
        extra = set(keys) - self.keys
        if extra:
            await self.stack.enter_async_context(self.coordinator.hold(extra, timeout=self.timeout))
            self.keys.update(extra)


_current: ContextVar[BrowserPhysicalScope | None] = ContextVar(
    "website_cli_physical_scope", default=None
)


async def publish_browser(instance: BrowserInstance) -> None:
    """Acquire newly learned aliases before an authoritative repository publishes them."""
    current = _current.get()
    if current is not None and current.active:
        await current.acquire(physical_keys(instance))
        if current.on_publish is not None:
            await current.on_publish(instance)


@asynccontextmanager
async def browser_scope(
    coordinator: Coordinator,
    keys: Iterable[str],
    *,
    timeout: float = 120,
    on_publish: Callable[[BrowserInstance], Awaitable[None]] | None = None,
) -> AsyncIterator[BrowserPhysicalScope]:
    parent = _current.get()
    if parent is not None and parent.active:
        if parent.coordinator is not coordinator:
            raise OperationError("NESTED_CONTEXT_CONFLICT", "Physical scope changes coordinator")
        await parent.acquire(keys)
        yield parent
        return
    async with AsyncExitStack() as stack:
        scope = BrowserPhysicalScope(
            stack, coordinator, asyncio.current_task(), timeout, on_publish=on_publish
        )
        await scope.acquire(keys)
        token = _current.set(scope)
        try:
            yield scope
        finally:
            scope.active = False
            _current.reset(token)
