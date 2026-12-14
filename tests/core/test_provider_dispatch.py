import asyncio

import pytest

from website_cli import ExecutionRuntime, OperationError, OperationSpec
from website_cli.operations import OperationBinding
from website_cli.resources import ProvidedResources, ResourceAssignment, providers
from website_cli.sessions.models import SessionKey

KEY = SessionKey("echo", "dispatch")
BROWSER = OperationSpec(
    "echo", "read", requires_browser=True, resource_needs=frozenset({"browser"})
)
READ = OperationSpec("echo", "read")


class HostDispatcher:
    def __init__(self, events):
        self.events = events

    def routes(self, request):
        return True

    async def invoke(self, spec, arguments, request):
        self.events.append("host")
        return 7

    async def invoke_stream(self, spec, arguments, request):
        self.events.append("stream")
        try:
            yield 8
        finally:
            self.events.append("stream-closed")


class HostProvider(ProvidedResources):
    def __init__(self, events):
        super().__init__({})
        self.dispatcher = HostDispatcher(events)

    async def acquire(self, request):
        raise AssertionError("Foreground must dispatch before acquiring a managed browser")


async def test_first_managed_call_loads_provider_before_browser_acquisition(tmp_path, monkeypatch):
    events = []

    def load(name):
        assert name == "managed-fixture"
        events.append("load")
        return lambda runtime: HostProvider(events)

    monkeypatch.setattr(providers, "load", load)
    runtime = ExecutionRuntime(
        environment={},
        settings={"proxy_source": "managed-fixture"},
        root=tmp_path,
        coordination_root=tmp_path / "locks",
    )

    async def local(ctx):
        raise AssertionError("No local browser or workflow should start")

    async def local_stream(ctx):
        raise AssertionError("No local browser or workflow should start")
        yield 0

    assert await runtime.invoke(BROWSER, {}, session=KEY, local_call=local) == 7
    assert [
        item
        async for item in runtime.invoke_stream(BROWSER, {}, session=KEY, local_call=local_stream)
    ] == [8]
    assert events == ["load", "host", "stream", "stream-closed"]
    assert runtime.browser_manager is None
    assert runtime.observations == []


async def test_provider_owned_dispatcher_survives_runtime_adoption(tmp_path):
    events = []
    original = ExecutionRuntime(environment={}, provider=HostProvider(events), root=tmp_path)
    adopted = ExecutionRuntime(environment={}, provider=original.provider, root=tmp_path)

    async def local(ctx):
        raise AssertionError("Adoption must preserve dispatch")

    assert await adopted.invoke(BROWSER, {}, session=KEY, local_call=local) == 7
    assert events == ["host"]


async def test_orchestrator_and_supplied_calls_do_not_load_optional_provider(tmp_path, monkeypatch):
    def load(name):
        raise AssertionError("Optional provider must stay lazy")

    monkeypatch.setattr(providers, "load", load)
    runtime = ExecutionRuntime(environment={}, root=tmp_path, coordination_root=tmp_path / "locks")

    async def local(ctx):
        assert ctx.assignment == ResourceAssignment()
        return 3

    assert await runtime.invoke(READ, {}, session=KEY, local_call=local) == 3
    runtime.explicit_settings["proxy_source"] = "managed-fixture"
    orchestrator = OperationSpec("echo", "batch", orchestrates=True)
    assert await runtime.invoke(orchestrator, {}, session=KEY, local_call=local) == 3


async def test_nested_task_cannot_bypass_context_ownership_through_dispatch(tmp_path):
    events = []
    runtime = ExecutionRuntime(environment={}, root=tmp_path, coordination_root=tmp_path / "locks")

    async def local(ctx):
        return 3

    async with runtime.operation(READ, KEY):
        runtime.dispatcher = HostDispatcher(events)
        assert await runtime.invoke(READ, {}, session=KEY, local_call=local) == 3
        with pytest.raises(OperationError) as caught:
            await asyncio.create_task(runtime.invoke(READ, {}, session=KEY, local_call=local))
        assert caught.value.code == "NESTED_TASK_OWNERSHIP"
    assert events == []


@pytest.mark.parametrize("stream", [False, True])
async def test_host_dispatch_uses_decoded_named_arguments(tmp_path, stream):
    class NormalizingCodec:
        def decode(self, value):
            return {"subject": value["subject"].strip(), "limit": 20}

        def encode(self, value):
            raise AssertionError("Presentation encoding must not be used for IPC arguments")

    class InspectDispatcher(HostDispatcher):
        async def invoke(self, spec, arguments, request):
            assert arguments == {"subject": "normalized", "limit": 20}
            assert request.operation_timeout == 17.25
            assert request.lifetime == "browser"
            return 7

        async def invoke_stream(self, spec, arguments, request):
            assert arguments == {"subject": "normalized", "limit": 20}
            assert request.operation_timeout == 17.25
            assert request.lifetime == "browser"
            yield 7

    async def forbidden(ctx, args):
        raise AssertionError("Hosted operation cannot execute locally")

    runtime = ExecutionRuntime(
        environment={},
        root=tmp_path,
        dispatcher=InspectDispatcher([]),
        settings={"timeout": 17.25, "resource_lifetime": "browser"},
    )
    binding = OperationBinding(READ, forbidden, argument_codec=NormalizingCodec())
    original = {"subject": " normalized "}
    if stream:
        assert [
            value
            async for value in runtime.invoke_stream(
                READ, original, session=KEY, local_call=forbidden, binding=binding
            )
        ] == [7]
    else:
        assert (
            await runtime.invoke(READ, original, session=KEY, local_call=forbidden, binding=binding)
            == 7
        )
    assert original == {"subject": " normalized "}


@pytest.mark.parametrize("timeout", [float("inf"), float("nan"), 0, 0.0001, 86400.001])
async def test_invalid_operation_budget_fails_before_host_dispatch(tmp_path, timeout):
    events = []
    runtime = ExecutionRuntime(
        environment={},
        root=tmp_path,
        dispatcher=HostDispatcher(events),
        settings={"timeout": timeout},
    )

    async def local(ctx):
        raise AssertionError("Invalid settings must precede local execution")

    with pytest.raises(OperationError) as caught:
        await runtime.invoke(READ, {}, session=KEY, local_call=local)
    assert caught.value.code == "INVALID_INPUT"
    assert events == []
