import asyncio
from dataclasses import replace

import pytest

from website_cli import ExecutionRuntime, OperationError, OperationSpec, SessionKey
from website_cli.operations import IdentityCodec, OperationBinding

KEY = SessionKey("contract")
SPEC = OperationSpec("contract", "value")


class Arguments(IdentityCodec):
    def decode(self, value):
        return {"text": value["text"].strip()}


class Results(IdentityCodec):
    def decode(self, value):
        if value != "normalized":
            raise OperationError("INVALID_RESULT", "Unexpected result")
        return value


@pytest.mark.parametrize("remote", [False, True])
async def test_canonical_handler_receives_normalized_arguments_and_validates_result(
    tmp_path, remote
):
    async def handler(context, arguments):
        assert context.arguments == arguments
        return arguments["text"]

    binding = OperationBinding(SPEC, handler, Arguments(), Results())

    class Dispatcher:
        def routes(self, request):
            return True

        async def invoke(self, spec, arguments, request):
            assert arguments["text"] == arguments["text"].strip()
            return arguments["text"]

    runtime = ExecutionRuntime(
        root=tmp_path,
        coordination_root=tmp_path / "locks",
        dispatcher=Dispatcher() if remote else None,
    )
    assert await runtime.execute(binding, {"text": " normalized "}, session=KEY) == "normalized"
    with pytest.raises(OperationError) as error:
        await runtime.execute(binding, {"text": " invalid "}, session=KEY)
    assert error.value.code == "INVALID_RESULT"


async def test_adapted_error_agrees_with_provider_after_effect(tmp_path):
    async def handler(context, arguments):
        raise ValueError("after effect")

    binding = OperationBinding(
        SPEC, handler, error_adapter=lambda error: OperationError("SITE_FAILURE", "Failed")
    )
    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")
    with pytest.raises(OperationError) as error:
        await runtime.execute(binding, {}, session=KEY)
    observed = runtime.observations[-1]
    assert (error.value.code, error.value.outcome) == (observed.error_code, observed.outcome)
    assert error.value.outcome == "unknown"


async def test_binding_cannot_change_effects_under_same_id(tmp_path):
    async def handler(context, arguments):
        pytest.fail("Metadata mismatch reached handler")

    runtime = ExecutionRuntime(root=tmp_path)
    with pytest.raises(OperationError) as error:
        await runtime.invoke(
            replace(SPEC, effects="changes_state"),
            {},
            session=KEY,
            binding=OperationBinding(SPEC, handler),
        )
    assert error.value.code == "INVALID_INPUT"


async def test_expired_stream_does_not_cancel_consumer_work(tmp_path):
    closed = []

    async def stream(context):
        try:
            yield "first"
            yield "second"
        finally:
            closed.append(True)

    runtime = ExecutionRuntime(
        root=tmp_path, coordination_root=tmp_path / "locks", settings={"timeout": 0.01}
    )
    iterator = runtime.invoke_stream(SPEC, {}, session=KEY, local_call=stream)
    try:
        assert await anext(iterator) == "first"
        await asyncio.sleep(0.03)
        with pytest.raises(OperationError) as error:
            await anext(iterator)
        assert error.value.code == "DEADLINE_EXCEEDED"
        assert closed == [True]
    finally:
        await iterator.aclose()


async def test_stream_context_settles_early_break(tmp_path):
    closed = []

    async def handler(context, arguments):
        return "unused"

    async def values(context, arguments):
        try:
            yield "one"
            yield "two"
        finally:
            closed.append(True)

    binding = OperationBinding(SPEC, handler, stream_call=values)
    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")
    async with runtime.stream(binding, {}, session=KEY) as stream:
        async for value in stream:
            assert value == "one"
            break
    assert closed == [True]


async def test_concrete_errors_keep_the_same_observation_outcome(tmp_path):
    class SiteError(Exception):
        outcome = None

    original = SiteError("site failure")

    async def handler(context, arguments):
        raise original

    binding = OperationBinding(
        SPEC,
        handler,
        error_adapter=lambda error: OperationError("SITE_ERROR", "Failed"),
        preserve_local_errors=True,
    )
    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")
    with pytest.raises(SiteError) as error:
        await runtime.execute(binding, {}, session=KEY)
    assert error.value is original and error.value.outcome == "unknown"
    assert runtime.observations[-1].error_code == "SITE_ERROR"


async def test_remote_stream_children_do_not_reuse_default_request_key(tmp_path):
    from contextlib import aclosing

    seen = []

    class Dispatcher:
        def routes(self, request):
            return True

        async def invoke_stream(self, spec, arguments, request):
            seen.append(request.operation_id)
            yield "first"

        async def invoke(self, spec, arguments, request):
            seen.append(request.operation_id)
            return "child"

    runtime = ExecutionRuntime(root=tmp_path, dispatcher=Dispatcher(), operation_id="outer-request")
    async with aclosing(runtime.invoke_stream(SPEC, {}, session=KEY)) as stream:
        await anext(stream)
        assert await runtime.invoke(SPEC, {}, session=KEY) == "child"
    assert seen[0] == "outer-request" and seen[1] != seen[0]
