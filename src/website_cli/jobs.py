"""Bounded, policy-free jobs with explicit worker lifetime and settled progress."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Generic, Literal, Protocol, TypeVar, cast

from .errors import OperationError

T = TypeVar("T")
R = TypeVar("R")
W = TypeVar("W")
JobStatus = Literal["completed", "failed", "skipped", "cancelled"]


@dataclass(frozen=True)
class JobResult(Generic[R]):
    index: int
    status: JobStatus
    data: R | None = None
    error: OperationError | None = None


@dataclass(frozen=True)
class JobBatchResult(Generic[R]):
    results: tuple[JobResult[R], ...]
    cancelled: bool = False
    cleanup_errors: tuple[OperationError, ...] = ()


@dataclass
class WorkerContext(Generic[W]):
    slot: int
    resource: W | None = None
    jobs_started: int = 0


class JobBatchState(Generic[R]):
    """Caller-owned ledger, also available after an infrastructure exception."""

    def __init__(self) -> None:
        self._rows: list[JobResult[R] | None] = []
        self._cancelled = False
        self._cleanup_errors: list[OperationError] = []
        self._active = False

    def snapshot(self) -> JobBatchResult[R]:
        return JobBatchResult(
            tuple(row or JobResult(i, "skipped") for i, row in enumerate(self._rows)),
            self._cancelled,
            tuple(self._cleanup_errors),
        )


class JobBatchCancelled(asyncio.CancelledError):
    def __init__(self, result: JobBatchResult[object]) -> None:
        super().__init__("Job batch cancelled after worker settlement")
        self.result = result


class JobRunner(Protocol):
    async def run(
        self,
        items: Sequence[T],
        process: Callable[[T, WorkerContext[W]], Awaitable[R]],
        *,
        concurrency: int = 1,
        stop_on_error: bool = False,
        worker_scope: Callable[[int], AbstractAsyncContextManager[W]] | None = None,
        before_job: Callable[[T, WorkerContext[W]], Awaitable[None]] | None = None,
        error_classifier: Callable[[Exception], OperationError | None] | None = None,
        state: JobBatchState[R] | None = None,
    ) -> JobBatchResult[R]: ...


def _classify(error: Exception) -> OperationError:
    return (
        error
        if isinstance(error, OperationError)
        else OperationError("INTERNAL", "Job operation failed", outcome="unknown")
    )


class DefaultJobRunner:
    async def run(
        self,
        items: Sequence[T],
        process: Callable[[T, WorkerContext[W]], Awaitable[R]],
        *,
        concurrency: int = 1,
        stop_on_error: bool = False,
        worker_scope: Callable[[int], AbstractAsyncContextManager[W]] | None = None,
        before_job: Callable[[T, WorkerContext[W]], Awaitable[None]] | None = None,
        error_classifier: Callable[[Exception], OperationError | None] | None = None,
        state: JobBatchState[R] | None = None,
    ) -> JobBatchResult[R]:
        if concurrency < 1:
            raise OperationError("INVALID_INPUT", "Concurrency must be positive")
        ledger = state if state is not None else JobBatchState[R]()
        if ledger._active:
            raise OperationError("INVALID_INPUT", "Job progress is already in use")
        inputs = tuple(items)
        ledger._rows = [None] * len(inputs)
        ledger._cleanup_errors = []
        ledger._cancelled = False
        ledger._active = True
        cursor = 0
        stopped = False
        finalizing: set[int] = set()
        classify = error_classifier or _classify

        @asynccontextmanager
        async def empty_scope() -> AsyncIterator[None]:
            yield None

        async def worker(slot: int) -> None:
            nonlocal cursor, stopped
            phase = "setup"
            index: int | None = None
            running = False
            primary: BaseException | None = None
            try:
                scope = worker_scope(slot) if worker_scope else empty_scope()
                async with scope as resource:
                    context = WorkerContext[W](slot, resource)
                    try:
                        while cursor < len(inputs) and not stopped:
                            index = cursor
                            cursor += 1
                            phase = "before"
                            if before_job:
                                await before_job(inputs[index], context)
                            if stopped:
                                break
                            phase = "run"
                            running = True
                            context.jobs_started += 1
                            try:
                                data = await process(inputs[index], context)
                            except asyncio.CancelledError:
                                ledger._rows[index] = JobResult(index, "cancelled")
                                raise
                            except Exception as exc:
                                error = classify(exc)
                                ledger._rows[index] = JobResult(index, "failed", error=error)
                                if error is None:
                                    stopped = True
                                    raise
                                if stop_on_error:
                                    stopped = True
                            else:
                                ledger._rows[index] = JobResult(index, "completed", data)
                            finally:
                                running = False
                            index = None
                    except BaseException as exc:
                        primary = exc
                        raise
                    finally:
                        # This executes before __aexit__, including for cancellation.
                        if index is not None and ledger._rows[index] is None and running:
                            ledger._rows[index] = JobResult(index, "cancelled")
                        phase = "cleanup"
                        finalizing.add(slot)
            except BaseException as exc:
                stopped = True
                if (
                    phase == "cleanup"
                    and exc is not primary
                    and not isinstance(exc, asyncio.CancelledError)
                ):
                    ledger._cleanup_errors.append(
                        OperationError(
                            "RESOURCE_CLEANUP_FAILED",
                            "Worker cleanup failed; reconciliation required",
                            outcome="unknown",
                        )
                    )
                    if primary is not None:
                        raise primary from None
                raise

        workers = [
            asyncio.create_task(worker(slot), name=f"job-worker-{slot}")
            for slot in range(min(concurrency, len(inputs)))
        ]
        group = asyncio.gather(*workers)

        async def settle() -> None:
            nonlocal stopped
            stopped = True
            for slot, task in enumerate(workers):
                if not task.done() and slot not in finalizing:
                    task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await asyncio.gather(group, return_exceptions=True)

        try:
            # Shield the aggregate: only settle() delivers cancellation to workers.
            await asyncio.shield(group)
        except BaseException as exc:
            # Stop synchronously before scheduling settlement: a resumed hook
            # can otherwise invoke its reserved item ahead of that new task.
            stopped = True
            cancelled = isinstance(exc, asyncio.CancelledError)
            settlement = asyncio.create_task(settle())
            while not settlement.done():
                try:
                    await asyncio.shield(settlement)
                except asyncio.CancelledError:
                    cancelled = True
            settlement.result()
            if cancelled:
                ledger._cancelled = True
                raise JobBatchCancelled(cast(JobBatchResult[object], ledger.snapshot())) from None
            raise
        finally:
            ledger._active = False
        return ledger.snapshot()
