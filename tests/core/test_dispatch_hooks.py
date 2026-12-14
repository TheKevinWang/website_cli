import pytest

from website_cli import ExecutionRuntime, OperationError, OperationSpec, SessionKey
from website_cli.operations import ExecutionHooks, OperationBinding


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reject", [False, True])
async def test_dispatch_hook_precedes_hosted_effects_without_local_hooks(tmp_path, stream, reject):
    events = []

    class Dispatcher:
        def routes(self, request):
            return True

        async def invoke(self, spec, arguments, request):
            events.append("dispatch")
            return "remote"

        async def invoke_stream(self, spec, arguments, request):
            events.append("dispatch")
            yield "remote"

    async def guard():
        events.append("guard")
        if reject:
            raise OperationError("UNSUPPORTED_FIXTURE", "Reject before hosted effects")

    async def unexpected(*args):
        raise AssertionError("Hosted call entered local execution")

    spec = OperationSpec("echo", "read")
    binding = OperationBinding(
        spec, unexpected,
        execution_hooks=ExecutionHooks(before=unexpected, before_dispatch=guard),
    )
    runtime = ExecutionRuntime(root=tmp_path, dispatcher=Dispatcher())

    async def invoke():
        if stream:
            return [value async for value in runtime.invoke_stream(
                spec, {}, session=SessionKey("echo"), local_call=unexpected, binding=binding,
            )]
        return await runtime.invoke(
            spec, {}, session=SessionKey("echo"), local_call=unexpected, binding=binding,
        )

    if reject:
        with pytest.raises(OperationError, match="Reject before hosted effects"):
            await invoke()
        assert events == ["guard"]
    else:
        assert await invoke() == (["remote"] if stream else "remote")
        assert events == ["guard", "dispatch"]


async def test_dispatch_hook_is_unused_for_local_execution(tmp_path):
    events = []

    async def local(ctx, arguments):
        events.append("local")
        return "local result"

    async def before(ctx):
        events.append("before")

    async def after(ctx):
        events.append("after")

    async def reject():
        raise AssertionError("Local execution ran the hosted-only guard")

    spec = OperationSpec("echo", "read")
    binding = OperationBinding(
        spec, local, execution_hooks=ExecutionHooks(before, after, reject),
    )
    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")
    assert await runtime.invoke(
        spec, {}, session=SessionKey("echo"),
        local_call=lambda ctx: local(ctx, {}), binding=binding,
    ) == "local result"
    assert events == ["before", "local", "after"]
