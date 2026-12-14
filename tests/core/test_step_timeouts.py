import asyncio

import pytest

from website_cli import ExecutionRuntime, OperationSpec, RunLogger, SessionKey, StepTimeoutError
from website_cli.run_logging import inspect_run, logged_step, steps


@pytest.mark.parametrize("logging", [False, True])
async def test_runtime_times_named_actions_and_settles_the_handler(tmp_path, logging):
    logs = tmp_path / "log"
    closed = []

    @logged_step("find_control")
    async def find_control():
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    async def handle(context):
        async with steps.section("form"):
            await find_control()

    runtime = ExecutionRuntime(
        root=tmp_path, coordination_root=tmp_path / "locks", enforce_deadline=False,
        environment={"WEBSITE_CLI_STEP_TIMEOUT": "0.015"},
        run_logger=RunLogger(logs if logging else None),
    )
    with pytest.raises(StepTimeoutError) as caught:
        await runtime.invoke(OperationSpec("echo", "open"), {}, session=SessionKey("echo"),
                             local_call=handle)
    assert caught.value.details == {"step": "find_control", "reason": "deadline"}
    assert caught.value.outcome == "unknown"
    assert closed == [True]
    if logging:
        failure = inspect_run(logs, next(logs.iterdir()).name)["failure"]
        assert failure["error"]["code"] == "STEP_TIMEOUT"
        assert failure["error"]["details"] == caught.value.details
        assert failure["step_path"] == "echo.open.form.find_control"
    else:
        assert not logs.exists()


async def test_each_step_gets_a_fresh_budget_and_can_override_it(tmp_path):
    async def handle(context):
        async with steps.section("batch"):
            for _ in range(3):
                async with steps.action("fast"):
                    await asyncio.sleep(0.075)
            async with steps.action("slow", timeout=1):
                await asyncio.sleep(0.225)
        return "done"

    runtime = ExecutionRuntime(
        root=tmp_path, coordination_root=tmp_path / "locks", enforce_deadline=False,
        settings={"step_timeout": 0.2},
    )
    assert await runtime.invoke(OperationSpec("echo", "batch"), {}, session=SessionKey("echo"),
                                local_call=handle) == "done"


async def test_stall_detection_only_extends_on_forward_progress():
    async def report_in_child():
        steps.progress(100)

    with pytest.raises(StepTimeoutError) as caught:
        async with steps.action("download", timeout=1, idle_timeout=0.15):
            for count in range(4):
                await asyncio.sleep(0.05)
                steps.progress(count + 1)
            for _ in range(20):
                await asyncio.create_task(report_in_child())
                steps.event("step.waiting")
                steps.progress(4)
                steps.progress(3)
                await asyncio.sleep(0.025)
    assert caught.value.details == {"step": "download", "reason": "idle", "completed": 4}


async def test_progress_cannot_remove_the_hard_cap_even_if_cancellation_is_swallowed():
    with pytest.raises(StepTimeoutError) as caught:
        async with steps.action("download", timeout=0.03, idle_timeout=1):
            try:
                steps.progress(1)
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                steps.progress(2)
    assert caught.value.details == {"step": "download", "reason": "deadline", "completed": 1}


async def test_action_preserves_an_inner_timeout_and_external_cancellation():
    with pytest.raises(TimeoutError, match="socket"):
        async with steps.action("download", timeout=1):
            raise TimeoutError("socket")

    started = asyncio.Event()

    async def work():
        async with steps.action("download", timeout=1):
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(work())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
