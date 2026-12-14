import asyncio
from contextlib import asynccontextmanager

import pytest

from website_cli import ExecutionRuntime, OperationError, OperationSpec, SessionKey, SuppliedAccount
from website_cli.browser.engine import BrowserSessionPolicy, DefaultBrowserSessionEngine
from website_cli.browser.lifecycle import close_session, delete_session
from website_cli.browser.models import BrowserOptions
from website_cli.resource_scopes import ResourceScope
from website_cli.resources import ProvidedResources, ResourceAssignment
from website_cli.sessions.browser_repository import StoreBrowserSessionRepository
from website_cli.sessions.models import BrowserInstance

KEY = SessionKey("echo")
SPEC = OperationSpec(
    "echo", "browser", requires_browser=True, resource_needs=frozenset({"browser"})
)


def assemble(tmp_path, *, lifetime="session", ownership="managed", open_if_missing=True):
    events = []
    runtime = ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks")
    repo = StoreBrowserSessionRepository(runtime.sessions, tmp_path)

    class Policy:
        async def for_session(self, key, record):
            return BrowserSessionPolicy(
                BrowserOptions(), lifetime=lifetime, open_if_missing=open_if_missing
            )

        async def for_operation(self, context, record):
            return await self.for_session(context.session, record)

    class Handle:
        instance = BrowserInstance(
            "one", "chrome", profile=str(repo.owned_profile_root(KEY)), ownership=ownership
        )

        async def detach(self):
            events.append("detach")

        async def stop_owned(self):
            events.append("stop")
            return self.instance.ownership == "managed"

        async def probe(self):
            return True

    class Backend:
        kinds = {"chrome"}

        async def open(self, options):
            events.append("open")
            return Handle()

        async def attach(self, instance):
            events.append("attach")
            return Handle()

    runtime.browser_engine = DefaultBrowserSessionEngine(
        repo, Policy(), lambda name: Backend(), runtime.coordinator, runtime.session_scope
    )
    return runtime, repo, events


async def test_default_wrappers_use_one_authoritative_engine_and_preserve_fields(tmp_path):
    runtime, repo, events = assemble(tmp_path)
    record = await repo.load(KEY)
    record.settings["module_field"] = {"mailbox": "retained"}
    await repo.save(record)
    for _ in range(2):
        async with runtime.operation(SPEC, KEY) as ctx:
            assert ctx.browser.instance.id == "one"
    assert events == ["open", "detach", "attach", "detach"]
    assert (await runtime.session_control("status", KEY)).settings["module_field"]
    assert (await close_session(runtime, KEY)).instance is None
    assert (await repo.load(KEY)).settings == {"module_field": {"mailbox": "retained"}}


async def test_operation_lifetime_stops_before_resource_release(tmp_path):
    runtime, repo, events = assemble(tmp_path, lifetime="operation")

    async def release(assignment):
        events.append("release")

    runtime.provider.release = release
    async with runtime.operation(SPEC, KEY):
        pass
    assert events == ["open", "stop", "detach", "release"]
    assert (await repo.load(KEY)).instance is None


async def test_closed_session_policy_does_not_launch(tmp_path):
    runtime, _, events = assemble(tmp_path, open_if_missing=False)
    with pytest.raises(OperationError) as caught:
        async with runtime.operation(SPEC, KEY):
            pass
    assert caught.value.code == "NO_BROWSER_SESSION" and events == []


async def test_profile_containment_rejects_purge_before_attach(tmp_path):
    runtime, repo, events = assemble(tmp_path)
    record = await repo.load(KEY)
    record.instance = BrowserInstance("one", "chrome", profile=str(tmp_path / "outside"))
    await repo.save(record)
    with pytest.raises(OperationError) as caught:
        await close_session(runtime, KEY, purge_owned_profile=True)
    assert caught.value.code == "OWNERSHIP_UNVERIFIED" and events == []


async def test_injected_manager_and_lifecycle_override_engine(tmp_path):
    events = []

    class Manager:
        @asynccontextmanager
        async def connect(self, context):
            events.append("manager")
            yield None

    class Lifecycle:
        async def control(self, action, key):
            events.append(action)
            return "custom"

    runtime = ExecutionRuntime(
        root=tmp_path,
        coordination_root=tmp_path / "locks",
        browser_manager=Manager(),
        session_lifecycle=Lifecycle(),
    )
    async with runtime.operation(SPEC, KEY):
        pass
    assert await runtime.session_control("close", KEY) == "custom"
    assert events == ["manager", "close"] and runtime.browser_engine is None


async def test_worker_owner_closes_browser_before_releasing_its_route(tmp_path):
    runtime, repo, events = assemble(tmp_path, lifetime="worker")

    class Owner:
        id = "worker"

        async def adopt(self, scope):
            pass

        async def close(self, scope):
            await runtime.get_browser_engine().close(KEY)

    class Provider(ProvidedResources):
        async def release(self, assignment):
            events.append("release")

    scope = ResourceScope(
        ResourceAssignment(lease_groups=("held",)), Provider({}), "echo", KEY, "worker", Owner()
    )
    for _ in range(2):
        async with runtime.operation(SPEC, KEY, resource_scope=scope):
            pass
    assert "release" not in events and "stop" not in events
    await scope.aclose()
    assert events[-3:] == ["stop", "detach", "release"]
    assert scope.closed and not scope.consumers and (await repo.load(KEY)).instance is None


async def test_account_binding_cannot_be_changed_by_later_job(tmp_path):
    runtime, _, events = assemble(tmp_path)
    async with runtime.operation(SPEC, KEY, SuppliedAccount("echo", "one")):
        pass
    with pytest.raises(OperationError) as caught:
        async with runtime.operation(SPEC, KEY, SuppliedAccount("echo", "two")):
            pass
    assert caught.value.code == "REBIND_REQUIRED" and events == ["open", "detach"]


async def test_borrowed_browser_is_never_stopped_by_engine(tmp_path):
    runtime, _, events = assemble(tmp_path, lifetime="operation", ownership="borrowed")
    async with runtime.operation(SPEC, KEY):
        pass
    assert "stop" not in events


async def test_custom_async_repository_preserves_module_fields(tmp_path):
    runtime, _, events = assemble(tmp_path)
    original = runtime.browser_engine
    raw = {"mailbox": ["module-owned"], "locator": None}

    class Repository:
        async def load(self, key):
            from website_cli.sessions.store import SessionRecord

            return SessionRecord(key, instance=raw["locator"])

        async def save(self, record):
            # Module adapter writes only browser fields into its current state.
            raw["locator"] = record.instance

        def owned_profile_root(self, key):
            return tmp_path / "custom-profile"

    runtime.browser_engine = DefaultBrowserSessionEngine(
        Repository(),
        original.policy_provider,
        original.backend_resolver,
        runtime.coordinator,
        runtime.session_scope,
    )
    async with runtime.operation(SPEC, KEY):
        raw["mailbox"].append("concurrent-module-update")
    assert runtime.sessions.load(KEY).instance is None
    await runtime.session_control("close", KEY)
    assert raw == {"mailbox": ["module-owned", "concurrent-module-update"], "locator": None}
    assert events == ["open", "detach", "attach", "stop", "detach"]


async def test_failed_publication_rolls_back_new_browser_before_release(tmp_path):
    runtime, repo, events = assemble(tmp_path)

    async def fail(record):
        events.append("save-failed")
        raise OSError("disk failed")

    repo.save = fail
    with pytest.raises(OSError, match="disk failed"):
        async with runtime.operation(SPEC, KEY):
            raise AssertionError("Unpublished browser was used")
    assert events == ["open", "save-failed", "stop", "save-failed", "detach"]


async def test_unverified_native_startup_keeps_provider_assignment_held(tmp_path):
    runtime, _, events = assemble(tmp_path)

    class Backend:
        kinds = {"chrome"}

        async def open(self, options):
            raise OperationError(
                "BROWSER_STARTUP_TIMEOUT",
                "Synthetic native startup failure",
                details={"cleanup_unverified": True},
                outcome="unknown",
            )

    runtime.get_browser_engine().backend_resolver = lambda name: Backend()

    async def release(assignment):
        events.append("release")

    runtime.provider.release = release
    with pytest.raises(OperationError) as caught:
        async with runtime.operation(SPEC, KEY):
            pass
    assert caught.value.code == "BROWSER_STARTUP_TIMEOUT" and "release" not in events


async def test_lifecycle_close_reuses_its_same_task_physical_reservation(tmp_path):
    runtime, _, events = assemble(tmp_path)
    async with runtime.operation(SPEC, KEY):
        pass
    engine = runtime.get_browser_engine()
    control = OperationSpec("echo", "close", lifecycle="close")
    async with asyncio.timeout(1), runtime.operation(control, KEY) as context:
        async with engine.reserve(context):
            await engine.close(KEY)
    assert events[-3:] == ["attach", "stop", "detach"]


async def test_deferred_module_launch_marks_unknown_cleanup_in_shared_reservation(tmp_path):
    runtime, _, events = assemble(tmp_path, lifetime="worker")

    class ModuleError(Exception):
        details = {"cleanup_unverified": True}

    class Owner:
        id = "deferred"

        async def adopt(self, scope):
            pass

        async def close(self, scope):
            events.append("owner-close")

    class Provider(ProvidedResources):
        async def release(self, assignment):
            events.append("release")

    scope = ResourceScope(ResourceAssignment(), Provider({}), "echo", KEY, "worker", Owner())
    spec = OperationSpec("echo", "deferred")
    with pytest.raises(ModuleError):
        async with runtime.operation(spec, KEY, resource_scope=scope) as context:
            async with runtime.get_browser_engine().reserve(context):
                raise ModuleError("Module translated an unverified native launch")
    assert context.resource_cleanup_failed and scope.unresolved
    with pytest.raises(OperationError, match="unavailable"):
        await scope.aclose()
    assert events == []


@pytest.mark.parametrize("ownership", ["managed", "external", "borrowed"])
async def test_delete_closes_or_detaches_before_forgetting_and_preserves_profile(
    tmp_path, ownership,
):
    runtime, repo, events = assemble(tmp_path, ownership=ownership)
    profile = repo.owned_profile_root(KEY)
    profile.mkdir(parents=True)
    (profile / "cookie-fixture").write_text("retained")
    async with runtime.operation(SPEC, KEY):
        pass
    original_delete = repo.delete

    async def remove(key):
        assert events[-1] == "detach"
        assert runtime.sessions.load(key).instance is None
        events.append("delete")
        await original_delete(key)

    repo.delete = remove
    await delete_session(runtime, KEY)
    expected = ["attach", "stop", "detach", "delete"] if ownership == "managed" else [
        "attach", "detach", "delete",
    ]
    assert events[2:] == expected
    assert not runtime.sessions.path(KEY).exists()
    assert (profile / "cookie-fixture").read_text() == "retained"


async def test_delete_closed_or_missing_session_is_lazy_and_idempotent(tmp_path):
    runtime, repo, events = assemble(tmp_path)
    record = await repo.load(KEY)
    record.settings["module_field"] = "forgotten"
    await repo.save(record)

    def forbidden(*args):
        raise AssertionError("Deleting a closed session must not load a browser backend")

    runtime.get_browser_engine().backend_resolver = forbidden
    for _ in range(2):
        assert await runtime.session_control("delete", KEY) is None
        assert not runtime.sessions.path(KEY).exists()
    assert (await repo.load(KEY)).settings == {}
    assert events == []


@pytest.mark.parametrize("failure", ["attach", "stop", "unverified", "cancel", "detach"])
async def test_delete_retains_locator_when_cleanup_is_unsuccessful(tmp_path, failure):
    runtime, repo, events = assemble(tmp_path)
    async with runtime.operation(SPEC, KEY):
        pass
    engine = runtime.get_browser_engine()
    backend = engine.backend_resolver("fixture")

    async def attach(instance):
        if failure == "attach":
            raise OSError("attach failed")
        handle = await backend.attach(instance)

        async def stop():
            if failure == "cancel":
                raise asyncio.CancelledError
            if failure == "unverified":
                return False
            raise OSError("stop failed")

        async def detach():
            raise OSError("detach failed")

        if failure == "detach":
            handle.detach = detach
        else:
            handle.stop_owned = stop
        return handle

    engine.backend_resolver = lambda name: type("Backend", (), {"attach": staticmethod(attach)})()
    expected = (
        asyncio.CancelledError if failure == "cancel"
        else OperationError if failure == "unverified" else OSError
    )
    with pytest.raises(expected):
        await runtime.session_control("delete", KEY)
    assert runtime.sessions.path(KEY).exists()
    assert (await repo.load(KEY)).instance is not None
    if failure in {"stop", "unverified", "cancel"}:
        assert (await repo.load(KEY)).liveness == "unknown"


async def test_delete_can_retry_removal_failure_without_reattaching(tmp_path):
    runtime, repo, events = assemble(tmp_path)
    async with runtime.operation(SPEC, KEY):
        pass
    original_delete = repo.delete

    async def fail(key):
        raise OSError("unlink failed")

    repo.delete = fail
    with pytest.raises(OSError, match="unlink failed"):
        await runtime.session_control("delete", KEY)
    assert runtime.sessions.path(KEY).exists()
    assert (await repo.load(KEY)).instance is None
    assert (await repo.load(KEY)).liveness == "stopped"
    events_after_close = events[:]
    repo.delete = original_delete
    await runtime.session_control("delete", KEY)
    assert events == events_after_close
    assert not runtime.sessions.path(KEY).exists()


@pytest.mark.parametrize("legacy_component", ["repository", "store"])
async def test_delete_requires_authoritative_component_support_before_cleanup(
    tmp_path, legacy_component,
):
    runtime, repo, events = assemble(tmp_path)
    async with runtime.operation(SPEC, KEY):
        pass
    existing = repo if legacy_component == "repository" else repo.store

    class Legacy:
        load = existing.load
        save = existing.save
        owned_profile_root = repo.owned_profile_root

    if legacy_component == "repository":
        runtime.get_browser_engine().repository = Legacy()
    else:
        repo.store = Legacy()
    with pytest.raises(OperationError) as caught:
        await runtime.session_control("delete", KEY)
    assert caught.value.code == "SESSION_DELETE_UNSUPPORTED"
    assert events == ["open", "detach"]
    assert runtime.sessions.load(KEY).instance is not None


async def test_delete_holds_session_lock_through_record_removal(tmp_path):
    runtime, repo, events = assemble(tmp_path)
    record = await repo.load(KEY)
    await repo.save(record)
    removing, release, acquired = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_delete = repo.delete

    async def remove(key):
        removing.set()
        await release.wait()
        await original_delete(key)

    async def contender():
        async with runtime.session_scope(KEY):
            acquired.set()

    repo.delete = remove
    task = asyncio.create_task(runtime.session_control("delete", KEY))
    await removing.wait()
    waiting = asyncio.create_task(contender())
    try:
        await asyncio.sleep(0)
        assert not acquired.is_set()
    finally:
        release.set()
        await asyncio.gather(task, waiting)
    assert acquired.is_set() and not runtime.sessions.path(KEY).exists()


async def test_delete_rejects_an_active_browser_operation(tmp_path):
    runtime, repo, events = assemble(tmp_path)
    async with runtime.operation(SPEC, KEY):
        with pytest.raises(OperationError) as caught:
            await delete_session(runtime, KEY)
        assert caught.value.code == "NESTED_CONTEXT_CONFLICT"
        assert runtime.sessions.path(KEY).exists()
        assert "stop" not in events


async def test_delete_uses_module_repository_and_preserves_unrelated_domain_state(tmp_path):
    from website_cli.sessions.store import SessionRecord

    runtime, repo, events = assemble(tmp_path)
    generic_record = SessionRecord(KEY, settings={"parallel": "untouched"})
    runtime.sessions.save(generic_record)
    state = {"session": SessionRecord(KEY), "domain": {"account-preferences": "retained"}}

    class Repository:
        async def load(self, key):
            return state.get("session", SessionRecord(key))

        async def save(self, record):
            state["session"] = record

        async def delete(self, key):
            assert state["session"].instance is None
            state.pop("session", None)

        def owned_profile_root(self, key):
            return repo.owned_profile_root(key)

    runtime.get_browser_engine().repository = Repository()
    async with runtime.operation(SPEC, KEY):
        pass
    await runtime.session_control("delete", KEY)

    assert state == {"domain": {"account-preferences": "retained"}}
    assert runtime.sessions.load(KEY) == generic_record
    assert events == ["open", "detach", "attach", "stop", "detach"]
