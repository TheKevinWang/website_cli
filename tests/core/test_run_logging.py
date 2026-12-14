import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from website_cli import ExecutionRuntime, OperationError, OperationSpec, SessionKey
from website_cli.cli import app
from website_cli.run_logging import RunLogger, inspect_run, read_events, steps


def only_run(root: Path) -> str:
    return next(path.name for path in root.iterdir() if path.is_dir())


@pytest.mark.asyncio
async def test_disabled_logging_does_not_capture_or_write(tmp_path):
    called = False

    async def evidence():
        nonlocal called
        called = True
        return "page"

    async with RunLogger().operation("echo", "read", "work"):
        async with steps.action("open", evidence=evidence):
            raise_error = ValueError("original")
            with pytest.raises(ValueError, match="original"):
                raise raise_error
    assert not called
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_nested_failure_records_evidence_and_inspection(tmp_path):
    logger = RunLogger(tmp_path)

    async def evidence():
        return 'textbox "Subject line"'

    with pytest.raises(ValueError, match="missing input"):
        async with logger.operation("github", "pat.create", "alice"):
            async with steps.section("form"):
                async with steps.action("fill_name", evidence=evidence, expected="one input"):
                    steps.observe(matches=0, target="Note")
                    raise ValueError("missing input")
    run_id = only_run(tmp_path)
    summary = inspect_run(tmp_path, run_id)
    assert summary["status"] == "failed"
    failure = summary["failure"]
    assert failure["step_path"] == "github.pat.create.form.fill_name"
    assert failure["data"]["matches"] == 0
    assert failure["data"]["expected"] == "one input"
    assert "ValueError" in failure["error"]["stack"]
    assert (tmp_path / run_id / failure["artifacts"][0]).read_text() == 'textbox "Subject line"'
    result = read_events(tmp_path, run_id, limit=2)
    assert len(result["events"]) == 2
    assert result["has_more"]
    later = read_events(tmp_path, run_id, after=result["next_cursor"], limit=100)
    assert all(row["sequence"] > result["next_cursor"] for row in later["events"])


@pytest.mark.asyncio
async def test_concurrent_steps_have_independent_paths_and_repeated_instances(tmp_path):
    async with RunLogger(tmp_path).operation("echo", "batch", "work"):

        async def worker(name):
            async with steps.section(name):
                for _ in range(2):
                    async with steps.action("read"):
                        await asyncio.sleep(0)

        await asyncio.gather(worker("a"), worker("b"))
    rows = read_events(tmp_path, only_run(tmp_path))["events"]
    actions = [r for r in rows if r["event"] == "step.started" and r["kind"] == "action"]
    assert {r["step_path"] for r in actions} == {"echo.batch.a.read", "echo.batch.b.read"}
    assert len({r["step_id"] for r in actions}) == 4
    assert [r["sequence"] for r in rows] == list(range(1, len(rows) + 1))


@pytest.mark.asyncio
async def test_cancellation_and_broken_writer_preserve_original(tmp_path):
    with pytest.raises(asyncio.CancelledError):
        async with RunLogger(tmp_path).operation("echo", "read", "work"):
            async with steps.action("wait"):
                raise asyncio.CancelledError
    assert inspect_run(tmp_path, only_run(tmp_path))["status"] == "cancelled"
    blocked = tmp_path / "file"
    blocked.write_text("occupied")
    async with RunLogger(blocked).operation("echo", "read", "work"):
        async with steps.action("work"):
            pass


@pytest.mark.asyncio
async def test_runtime_logs_preflight_error_and_preserves_result(tmp_path):
    runtime = ExecutionRuntime(
        root=tmp_path / "state", coordination_root=tmp_path / "locks",
        run_logger=RunLogger(tmp_path / "logs"),
    )
    spec = OperationSpec("echo", "read")

    async def call(context):
        async with steps.action("read"):
            return 42

    assert await runtime.invoke(spec, {}, session=SessionKey("echo"), local_call=call) == 42
    with pytest.raises(OperationError):
        await runtime.invoke(spec, {}, session=SessionKey("echo"))
    statuses = [
        inspect_run(tmp_path / "logs", p.name)["status"] for p in (tmp_path / "logs").iterdir()
    ]
    assert sorted(statuses) == ["completed", "failed"]


def test_inspection_rejects_traversal_and_tolerates_interrupted_tail(tmp_path):
    with pytest.raises(OperationError):
        inspect_run(tmp_path, "../escape")
    run = tmp_path / "run-1"
    run.mkdir()
    (run / "events.jsonl").write_text(
        json.dumps({"sequence": 1, "event": "operation.started"}) + '\n{"sequence":'
    )
    assert inspect_run(tmp_path, "run-1")["status"] == "incomplete"


@pytest.mark.asyncio
async def test_cli_run_inspection_is_bounded_json(tmp_path):
    async with RunLogger(tmp_path).operation("echo", "read", "work"):
        async with steps.action("read"):
            pass
    run_id = only_run(tmp_path)
    result = CliRunner().invoke(app, ["--log-dir", str(tmp_path), "runs", "show", run_id])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["status"] == "completed"
    result = CliRunner().invoke(
        app, ["--log-dir", str(tmp_path), "runs", "events", run_id, "--limit", "1"]
    )
    assert result.exit_code == 0, result.output
    assert len(json.loads(result.stdout)["events"]) == 1


@pytest.mark.asyncio
async def test_disabled_child_and_broken_evidence_do_not_change_outcomes(tmp_path):
    async def broken():
        raise RuntimeError("capture unavailable")

    async with RunLogger(tmp_path).operation("echo", "read", "work"):
        async with RunLogger().operation("other", "read", "private"):
            async with steps.action("invisible"):
                pass
        with pytest.raises(ValueError, match="original"):
            async with steps.action("bad", evidence=broken):
                raise ValueError("original")
    rows = read_events(tmp_path, only_run(tmp_path))["events"]
    assert not any("invisible" in row["step_path"] for row in rows)
    assert any(row["event"] == "evidence.failed" for row in rows)
    assert inspect_run(tmp_path, only_run(tmp_path))["status"] == "completed"


@pytest.mark.asyncio
async def test_stream_early_close_is_completed_and_does_not_capture_extra_state(tmp_path):
    runtime = ExecutionRuntime(
        root=tmp_path / "state",
        coordination_root=tmp_path / "locks",
        run_logger=RunLogger(tmp_path / "logs"),
    )

    async def producer(context):
        yield 1
        yield 2

    iterator = runtime.invoke_stream(
        OperationSpec("echo", "listing"),
        {},
        session=SessionKey("echo"),
        local_call=producer,
    )
    assert await anext(iterator) == 1
    await iterator.aclose()
    summary = inspect_run(tmp_path / "logs", only_run(tmp_path / "logs"))
    assert summary["status"] == "completed"
    assert summary["active_steps"] == []


@pytest.mark.asyncio
async def test_evidence_precedes_detach_and_original_error_survives_adaptation(tmp_path):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from website_cli.operations import OperationBinding

    closed = False

    async def snapshot():
        assert not closed
        return "composer visible"

    class Manager:
        @asynccontextmanager
        async def connect(self, context):
            nonlocal closed
            try:
                yield SimpleNamespace(snapshot=snapshot)
            finally:
                closed = True

    async def call(context, arguments):
        async with steps.action("fill"):
            raise RuntimeError("original selector failure")

    runtime = ExecutionRuntime(
        root=tmp_path / "state",
        coordination_root=tmp_path / "locks",
        environment={},
        run_logger=RunLogger(tmp_path / "logs"),
        browser_manager=Manager(),
    )
    binding = OperationBinding(
        OperationSpec(
            "echo", "write", requires_browser=True, resource_needs=frozenset({"browser"})
        ),
        call,
        error_adapter=lambda error: OperationError("UI_CHANGED", "simplified"),
    )
    with pytest.raises(OperationError, match="simplified"):
        await runtime.execute(binding, {}, session=SessionKey("echo"))
    summary = inspect_run(tmp_path / "logs", only_run(tmp_path / "logs"))
    assert summary["failure"]["error"]["message"] == "original selector failure"
    assert summary["failure"]["artifacts"]
    assert closed
