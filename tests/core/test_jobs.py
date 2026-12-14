import asyncio
from contextlib import asynccontextmanager

import pytest

from website_cli.errors import OperationError
from website_cli.jobs import DefaultJobRunner, JobBatchCancelled, JobBatchState


async def test_order_bound_slots_and_resources():
    active = peak = 0
    entered, exited, calls = [], [], []

    @asynccontextmanager
    async def scope(slot):
        entered.append(slot)
        try:
            yield object()
        finally:
            exited.append(slot)

    async def process(item, worker):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        calls.append((item, worker.slot, worker.resource))
        await asyncio.sleep((4 - item) * 0.001)
        active -= 1
        return str(item)

    result = await DefaultJobRunner().run(range(4), process, concurrency=2, worker_scope=scope)
    assert [r.data for r in result.results] == ["0", "1", "2", "3"]
    assert peak == 2 and sorted(entered) == sorted(exited) == [0, 1]
    for slot in entered:
        assert len({id(resource) for _, s, resource in calls if s == slot}) == 1


async def test_stop_rechecks_after_hook_and_preserves_running():
    waiting, failed = asyncio.Event(), asyncio.Event()
    calls = []

    async def before(item, worker):
        if item == 2:
            waiting.set()
            await failed.wait()

    async def process(item, worker):
        calls.append(item)
        if item == 1:
            await waiting.wait()
            failed.set()
            raise OperationError("LOST_REPLY", "Unknown outcome", outcome="unknown")
        return item

    result = await DefaultJobRunner().run(
        range(4), process, concurrency=2, before_job=before, stop_on_error=True
    )
    assert calls == [0, 1]
    assert [r.status for r in result.results] == ["completed", "failed", "skipped", "skipped"]


@pytest.mark.parametrize("phase", ["setup", "run", "cleanup"])
async def test_cancellation_settles_once_and_preserves_progress(phase):
    ready, finish = asyncio.Event(), asyncio.Event()
    cleaned = []

    @asynccontextmanager
    async def scope(slot):
        try:
            if phase == "setup":
                ready.set()
                await finish.wait()
            yield slot
        finally:
            if phase == "cleanup":
                ready.set()
                await finish.wait()
            await asyncio.sleep(0.001)
            cleaned.append(slot)

    async def process(item, worker):
        if phase == "run" and item == 1:
            ready.set()
            await finish.wait()
        return item

    state = JobBatchState()
    task = asyncio.create_task(
        DefaultJobRunner().run([0, 1], process, worker_scope=scope, state=state)
    )
    await ready.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()  # Repeated caller cancellation must not interrupt child cleanup.
    finish.set()
    with pytest.raises(JobBatchCancelled) as caught:
        await task
    assert cleaned == [0]
    assert caught.value.result == state.snapshot()
    assert state.snapshot().cancelled
    if phase == "run":
        assert [r.status for r in state.snapshot().results] == ["completed", "cancelled"]
    if phase == "cleanup":
        assert all(r.status == "completed" for r in state.snapshot().results)


async def test_fatal_exception_settles_peers_and_preserves_original():
    ready = asyncio.Event()
    cleaned = []
    original = RuntimeError("private infrastructure detail")

    async def process(item, worker):
        if item == 0:
            await ready.wait()
            raise original
        try:
            ready.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.append(item)

    state = JobBatchState()
    with pytest.raises(RuntimeError) as caught:
        await DefaultJobRunner().run(
            [0, 1, 2], process, concurrency=2, error_classifier=lambda exc: None, state=state
        )
    assert caught.value is original and cleaned == [1]
    assert [r.status for r in state.snapshot().results] == ["failed", "cancelled", "skipped"]


async def test_cleanup_failure_does_not_replace_completed_result():
    @asynccontextmanager
    async def scope(slot):
        yield None
        raise OSError("secret")

    async def process(item, worker):
        return item

    state = JobBatchState()
    with pytest.raises(OSError):
        await DefaultJobRunner().run([1], process, worker_scope=scope, state=state)
    result = state.snapshot()
    assert result.results[0].data == 1
    assert result.cleanup_errors[0].code == "RESOURCE_CLEANUP_FAILED"
    assert "secret" not in str(result)


async def test_default_classification_and_no_replay():
    calls = []

    async def process(item, worker):
        calls.append(item)
        raise ValueError("secret")

    result = await DefaultJobRunner().run(["a", "b"], process)
    assert calls == ["a", "b"]
    assert all(r.error.code == "INTERNAL" for r in result.results)
    assert "secret" not in str(result)


async def test_original_fatal_failure_survives_cleanup_failure():
    original = RuntimeError("original")

    @asynccontextmanager
    async def scope(slot):
        try:
            yield slot
        finally:
            raise OSError("cleanup")

    async def process(item, worker):
        raise original

    state = JobBatchState()
    with pytest.raises(RuntimeError) as caught:
        await DefaultJobRunner().run(
            [0], process, worker_scope=scope, error_classifier=lambda exc: None, state=state
        )
    assert caught.value is original
    assert state.snapshot().cleanup_errors[0].code == "RESOURCE_CLEANUP_FAILED"


async def test_cancelled_hook_cannot_start_reserved_job_before_settlement_task_runs():
    ready, resume = asyncio.Event(), asyncio.Event()
    calls = []

    async def before(item, worker):
        ready.set()
        await resume.wait()

    async def process(item, worker):
        calls.append(item)

    task = asyncio.create_task(DefaultJobRunner().run([0], process, before_job=before))
    await ready.wait()
    task.cancel()
    resume.set()
    with pytest.raises(JobBatchCancelled) as caught:
        await task
    assert calls == []
    assert caught.value.result.results[0].status == "skipped"
