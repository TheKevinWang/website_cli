import asyncio

import pytest

from website_cli import ExecutionRuntime, OperationError, OperationSpec, SessionKey


@pytest.mark.parametrize("suppress", [False, True])
async def test_stream_deadline_has_structured_error_and_settled_finalizer(tmp_path, suppress):
    closed = []

    async def stream(context):
        try:
            yield "first"
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if not suppress:
                    raise
        finally:
            closed.append(True)

    runtime = ExecutionRuntime(
        root=tmp_path, coordination_root=tmp_path / "locks", settings={"timeout": 0.01},
    )
    iterator = runtime.invoke_stream(
        OperationSpec("echo", "stream"), {}, session=SessionKey("echo"), local_call=stream,
    )
    try:
        assert await anext(iterator) == "first"
        with pytest.raises(OperationError) as error:
            await anext(iterator)
        assert error.value.code == "DEADLINE_EXCEEDED"
        assert error.value.outcome == "unknown"
        assert closed == [True]
    finally:
        await iterator.aclose()


async def test_operation_cannot_swallow_an_enforced_deadline(tmp_path):
    closed = []

    async def local(context):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "interrupted summary"
        finally:
            closed.append(True)

    runtime = ExecutionRuntime(
        root=tmp_path, coordination_root=tmp_path / "locks", settings={"timeout": 0.01},
    )
    with pytest.raises(OperationError) as error:
        await runtime.invoke(
            OperationSpec("echo", "batch", orchestrates=True), {},
            session=SessionKey("echo"), local_call=local,
        )
    assert error.value.code == "DEADLINE_EXCEEDED"
    assert closed == [True]
