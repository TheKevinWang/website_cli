import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from website_cli import (
    BrowserDebugPolicy,
    ExecutionRuntime,
    OperationError,
    OperationSpec,
    SessionKey,
)
from website_cli.browser.engine import DefaultBrowserPolicyProvider, DefaultBrowserSessionEngine
from website_cli.operations import OperationBinding
from website_cli.sessions.browser_repository import StoreBrowserSessionRepository
from website_cli.sessions.models import BrowserInstance

KEY = SessionKey("fixture")
SPEC = OperationSpec("fixture", "run", requires_browser=True, resource_needs=frozenset({"browser"}))


def assemble(tmp_path, debug, *, lifetime="operation", trace=None):
    from website_cli import ArtifactPolicy

    events, diagnostics = [], []
    runtime = ExecutionRuntime(
        root=tmp_path, coordination_root=tmp_path / "locks", environment={},
        browser_debug=debug, diagnostics=diagnostics.append,
        artifact_policy=ArtifactPolicy(trace=trace),
    )

    class Policy(DefaultBrowserPolicyProvider):
        async def for_operation(self, context, record):
            return replace(await super().for_operation(context, record), lifetime=lifetime)

    class Handle:
        capabilities = frozenset({"trace"})

        def __init__(self, instance):
            self.instance = instance

        async def probe(self):
            return True

        async def detach(self):
            events.append("detach")

        async def stop_owned(self):
            assert self.instance.ownership == "managed"
            events.append("stop")
            return True

        @asynccontextmanager
        async def with_trace(self, requested_path, *, output_dir):
            events.append("trace.start")
            try:
                yield
            finally:
                events.append("trace.stop")

    class Backend:
        debug_capabilities = frozenset({"cdp", "keep_open"})
        kinds = frozenset({"chrome"})

        async def open(self, options):
            events.append("open")
            return Handle(BrowserInstance(
                "owned", "chrome", endpoint="http://127.0.0.1:9222", profile=options.profile,
            ))

        async def attach(self, instance):
            events.append(("attach", instance))
            return Handle(instance)

    backend = Backend()
    repo = StoreBrowserSessionRepository(runtime.sessions, runtime.root)
    runtime.browser_engine = DefaultBrowserSessionEngine(
        repo, Policy(runtime), lambda name: backend, runtime.coordinator, runtime.session_scope,
    )
    return runtime, backend, events, diagnostics


@pytest.mark.parametrize("keep", [False, True])
@pytest.mark.parametrize("failure", [None, "error", "cancel"])
async def test_keep_open_preserves_locator_and_original_outcome(tmp_path, keep, failure):
    runtime, _, events, diagnostics = assemble(tmp_path, BrowserDebugPolicy(keep_open=keep))

    async def handler(ctx, args):
        events.append("handler")
        assert ctx.browser_debug.keep_open == keep
        if failure == "error":
            raise ValueError("site failure")
        if failure == "cancel":
            raise asyncio.CancelledError
        return "result"

    binding = OperationBinding(SPEC, handler)
    if failure:
        with pytest.raises(ValueError if failure == "error" else asyncio.CancelledError):
            await runtime.execute(binding, {}, session=KEY)
    else:
        assert await runtime.execute(binding, {}, session=KEY) == "result"
    if keep:
        assert events == ["open", "handler", "detach"]
        saved = runtime.sessions.load(KEY).instance
        assert saved.ownership == "managed" and saved.endpoint in diagnostics[0]
        # Explicit cleanup is available even from the retained run's runtime.
        await runtime.session_control("close", KEY)
        assert events[-2:] == ["stop", "detach"]
        assert runtime.sessions.load(KEY).instance is None
    else:
        assert events == ["open", "handler", "stop", "detach"]
        assert runtime.sessions.load(KEY).instance is None
        assert diagnostics == []


async def test_kept_trace_finalizes_before_detach(tmp_path):
    runtime, _, events, _ = assemble(
        tmp_path, BrowserDebugPolicy(keep_open=True), trace=tmp_path / "trace.zip",
    )

    async def handler(ctx, args):
        events.append("handler")
        raise ValueError("original")

    with pytest.raises(ValueError, match="original"):
        await runtime.execute(OperationBinding(SPEC, handler), {}, session=KEY)
    assert events == ["open", "trace.start", "handler", "trace.stop", "detach"]


async def test_task_cancellation_retains_browser_after_settled_detach(tmp_path):
    runtime, _, events, diagnostics = assemble(tmp_path, BrowserDebugPolicy(keep_open=True))
    started = asyncio.Event()

    async def handler(ctx, args):
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(runtime.execute(OperationBinding(SPEC, handler), {}, session=KEY))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["open", "detach"]
    assert runtime.sessions.load(KEY).instance is not None and diagnostics
    await runtime.session_control("close", KEY)


async def test_cdp_attaches_external_without_launch_or_stop(tmp_path):
    endpoint = "http://127.0.0.1:9444"
    runtime, _, events, _ = assemble(tmp_path, BrowserDebugPolicy(cdp=endpoint), lifetime="session")
    async with runtime.operation(SPEC, KEY) as ctx:
        assert ctx.browser.instance.endpoint == endpoint
        assert ctx.browser.instance.ownership == "external"
    assert [row if isinstance(row, str) else row[0] for row in events] == ["attach", "detach"]
    await runtime.session_control("close", KEY)
    assert "stop" not in events and "open" not in events


async def test_cdp_does_not_replace_an_owned_saved_browser(tmp_path):
    runtime, _, events, _ = assemble(tmp_path, BrowserDebugPolicy(cdp="http://127.0.0.1:9444"))
    record = runtime.sessions.load(KEY)
    record.instance = BrowserInstance("original", "chrome", endpoint="http://127.0.0.1:9222")
    runtime.sessions.save(record)
    with pytest.raises(OperationError) as error:
        async with runtime.operation(SPEC, KEY):
            pytest.fail("Conflicting saved session reached handler")
    assert error.value.code == "REBIND_REQUIRED" and events == []
    assert runtime.sessions.load(KEY).instance.id == "original"


async def test_cdp_can_reconnect_same_owned_session_without_losing_stop_authority(tmp_path):
    runtime, _, events, _ = assemble(tmp_path, BrowserDebugPolicy(keep_open=True))
    async with runtime.operation(SPEC, KEY):
        pass
    original = runtime.sessions.load(KEY).instance
    runtime.browser_debug = BrowserDebugPolicy(cdp=original.endpoint)
    async with runtime.operation(SPEC, KEY) as ctx:
        assert ctx.browser.instance == original
    assert "stop" not in events
    assert runtime.sessions.load(KEY).instance == original
    await runtime.session_control("close", KEY)
    assert "stop" in events


async def test_unsupported_backend_fails_before_open_or_handler(tmp_path):
    runtime, backend, events, _ = assemble(tmp_path, BrowserDebugPolicy(keep_open=True))
    backend.debug_capabilities = frozenset()
    with pytest.raises(OperationError) as error:
        async with runtime.operation(SPEC, KEY):
            pytest.fail("Unsupported backend reached handler")
    assert error.value.code == "CAPABILITY_UNSUPPORTED" and events == []


async def test_debug_checks_use_the_backend_selected_for_connection_once(tmp_path):
    runtime, backend, _, _ = assemble(tmp_path, BrowserDebugPolicy(keep_open=True))
    calls = []

    def select(name):
        calls.append(name)
        return backend

    runtime.browser_engine.backend_resolver = select
    async with runtime.operation(SPEC, KEY):
        pass
    assert calls == ["zendriver"]


@pytest.mark.parametrize("case", ["hosted", "browserless", "custom_manager", "managed_resources"])
@pytest.mark.parametrize("stream", [False, True])
async def test_unsupported_requests_fail_before_effects(tmp_path, case, stream):
    events = []

    class Provider:
        async def acquire(self, request):
            events.append("acquire")

    class Dispatcher:
        def routes(self, request):
            return case == "hosted"

        async def invoke(self, *args):
            events.append("dispatch")

        async def invoke_stream(self, *args):
            events.append("dispatch")
            yield "bad"

    runtime = ExecutionRuntime(
        root=tmp_path, environment={}, browser_debug=BrowserDebugPolicy(keep_open=True),
        provider=Provider(), dispatcher=Dispatcher(),
        browser_manager=object() if case == "custom_manager" else None,
        settings={"account_source": "managed"} if case == "managed_resources" else {},
    )
    spec = OperationSpec("fixture", "read") if case == "browserless" else SPEC

    async def handler(ctx, args):
        events.append("handler")

    async def producer(ctx, args):
        events.append("handler")
        yield "bad"

    binding = OperationBinding(spec, handler, stream_call=producer)
    with pytest.raises(OperationError) as error:
        if stream:
            async with runtime.stream(binding, {}, session=KEY) as rows:
                async for _ in rows:
                    pytest.fail("Unsupported stream yielded")
        else:
            await runtime.execute(binding, {}, session=KEY)
    assert error.value.code == "CAPABILITY_UNSUPPORTED" and events == []


@pytest.mark.parametrize("accounts", [False, True])
@pytest.mark.parametrize("debug", [
    BrowserDebugPolicy(keep_open=True), BrowserDebugPolicy(cdp="http://127.0.0.1:9222"),
])
async def test_batches_reject_browser_debug_before_scheduling(tmp_path, accounts, debug):
    from website_cli import SuppliedAccount

    class Runner:
        async def run(self, *args, **kwargs):
            pytest.fail("Unsupported browser debugging reached the scheduler")

    runtime = ExecutionRuntime(root=tmp_path, browser_debug=debug, job_runner=Runner())

    async def process(*args):
        pytest.fail("Unsupported browser debugging reached a child")

    with pytest.raises(OperationError) as error:
        if accounts:
            await runtime.run_many([SuppliedAccount("fixture", "one")], "fixture", process)
        else:
            await runtime.run_jobs([1], process)
    assert error.value.code == "CAPABILITY_UNSUPPORTED"
