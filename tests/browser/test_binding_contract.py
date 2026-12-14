from dataclasses import replace

import pytest

from tests.browser.test_session_engine import KEY, SPEC, assemble
from website_cli import OperationError


async def test_custom_policy_cannot_relabel_saved_browser_kind(tmp_path):
    runtime, repository, events = assemble(tmp_path)
    async with runtime.operation(SPEC, KEY):
        pass
    engine = runtime.browser_engine
    original = engine.policy_provider.for_operation

    async def changed(context, record):
        policy = await original(context, record)
        return replace(policy, options=replace(policy.options, kind="camoufox"))

    engine.policy_provider.for_operation = changed
    backend = engine.backend_resolver("zendriver")
    backend.kinds = {"chrome", "camoufox"}
    engine.backend_resolver = lambda name: backend
    with pytest.raises(OperationError) as error:
        async with runtime.operation(SPEC, KEY):
            pytest.fail("Mismatched browser was reused")
    assert error.value.code == "REBIND_REQUIRED"
    assert (await repository.load(KEY)).instance.kind == "chrome"


async def test_explicit_direct_route_cannot_reuse_proxied_browser(tmp_path):
    runtime, repository, events = assemble(tmp_path)
    engine = runtime.browser_engine
    original = engine.policy_provider.for_operation
    direct = False

    async def policy(context, record):
        selected = await original(context, record)
        return replace(
            selected,
            options=replace(
                selected.options,
                proxy=None if direct else "http://old-proxy:8080",
                route_intent="direct" if direct else "proxy",
            ),
        )

    engine.policy_provider.for_operation = policy
    async with runtime.operation(SPEC, KEY):
        pass
    direct = True
    with pytest.raises(OperationError) as error:
        async with runtime.operation(SPEC, KEY):
            pytest.fail("Direct request inherited old proxy")
    assert error.value.code == "REBIND_REQUIRED"


async def test_binding_uses_actual_instance_and_inherit_preserves_route(tmp_path):
    runtime, repository, events = assemble(tmp_path)
    async with runtime.operation(SPEC, KEY):
        pass
    record = await repository.load(KEY)
    assert record.settings["browser_binding"]["kind"] == record.instance.kind
    assert record.settings["browser_binding"]["profile"]


async def test_inherited_system_route_does_not_claim_verified_direct_routing(tmp_path):
    runtime, repository, events = assemble(tmp_path)
    engine = runtime.browser_engine
    original = engine.policy_provider.for_operation
    direct = False

    async def policy(context, record):
        selected = await original(context, record)
        return replace(
            selected,
            options=replace(
                selected.options, proxy=None, route_intent="direct" if direct else "inherit"
            ),
        )

    engine.policy_provider.for_operation = policy
    for _ in range(2):
        async with runtime.operation(SPEC, KEY):
            binding = (await repository.load(KEY)).settings["browser_binding"]
            assert binding["inherits_host_route"] is True
            assert binding["route_verified"] is False
    direct = True
    with pytest.raises(OperationError) as error:
        async with runtime.operation(SPEC, KEY):
            pytest.fail("Inherited OS proxy settings cannot prove direct routing")
    assert error.value.code == "REBIND_REQUIRED"


async def test_explicit_direct_binding_can_be_reused(tmp_path):
    runtime, repository, events = assemble(tmp_path)
    engine = runtime.browser_engine
    original = engine.policy_provider.for_operation

    async def policy(context, record):
        selected = await original(context, record)
        return replace(
            selected, options=replace(selected.options, proxy=None, route_intent="direct")
        )

    engine.policy_provider.for_operation = policy
    for _ in range(2):
        async with runtime.operation(SPEC, KEY):
            pass
    assert (await repository.load(KEY)).settings["browser_binding"]["route_verified"] is True


@pytest.mark.parametrize("next_intent", ["proxy", "direct"])
async def test_new_browser_does_not_reuse_an_earlier_route(tmp_path, next_intent):
    from website_cli import SuppliedAccount

    runtime, repo, events = assemble(tmp_path)
    engine = runtime.get_browser_engine()
    original = engine.policy_provider.for_operation
    phase = "proxy"

    async def policy(context, record):
        selected = await original(context, record)
        return replace(
            selected,
            lifetime="operation" if phase == "proxy" else "session",
            options=replace(
                selected.options, route_intent=phase,
                proxy="http://proxy.invalid:80" if phase == "proxy" else None,
            ),
        )

    engine.policy_provider.for_operation = policy
    record = await repo.load(KEY)
    record.settings["site_state"] = "keep"
    await repo.save(record)
    async with runtime.operation(SPEC, KEY, account=SuppliedAccount(KEY.site, "old")):
        live = await repo.load(KEY)
        assert live.settings["browser_binding"]["route_verified"]
        assert live.settings["account_fingerprint"]
    assert (await repo.load(KEY)).settings == {"site_state": "keep"}

    # Older releases persisted the binding even with no live instance.
    live.instance = None
    live.liveness = "stopped"
    await repo.save(live)
    phase = "inherit"
    async with runtime.operation(SPEC, KEY):
        saved = await repo.load(KEY)
        assert not saved.settings["browser_binding"]["route_verified"]
        assert saved.settings["browser_binding"]["account_fingerprint"] is None
        assert "route_fingerprint" not in saved.settings
    phase = next_intent
    with pytest.raises(OperationError) as error:
        async with runtime.operation(SPEC, KEY):
            pytest.fail("Inherited route accepted an explicit route")
    assert error.value.code == "REBIND_REQUIRED"
    assert "attach" not in events


async def test_stopped_legacy_binding_does_not_pin_backend(tmp_path):
    from website_cli.browser.engine import DefaultBrowserPolicyProvider

    runtime, repo, _ = assemble(tmp_path)
    runtime.environment = {}
    engine = runtime.get_browser_engine()
    engine.policy_provider = DefaultBrowserPolicyProvider(runtime)
    record = await repo.load(KEY)
    record.settings.update(browser_backend="old", browser_kind="camoufox", browser_binding={})
    record.liveness = "stopped"
    await repo.save(record)
    async with runtime.operation(SPEC, KEY):
        assert (await repo.load(KEY)).instance.kind == "chrome"


async def test_exited_browser_can_close_without_reattachment(tmp_path, monkeypatch):
    from website_cli.sessions.models import BrowserInstance

    runtime, repo, events = assemble(tmp_path)
    record = await repo.load(KEY)
    record.instance = BrowserInstance("gone", "chrome", 98765, "win32-filetime:123456")
    record.liveness = "reachable"
    record.settings.update(browser_binding={}, route_fingerprint="old", custom=42)
    await repo.save(record)
    monkeypatch.setattr("website_cli.browser.engine.is_process_absent", lambda pid: pid == 98765)
    assert (await runtime.session_control("status", KEY)).liveness == "stopped"
    assert (await repo.load(KEY)).instance is not None
    closed = await runtime.session_control("close", KEY)
    assert closed.instance is None and closed.settings == {"custom": 42}
    assert not events


async def test_failed_stop_retains_binding_and_blocks_release(tmp_path):
    runtime, repo, events = assemble(tmp_path, lifetime="operation")
    engine = runtime.get_browser_engine()
    backend = engine.backend_resolver("fixture")
    real_open = backend.open

    async def unverified():
        return False

    async def open_browser(options):
        handle = await real_open(options)
        handle.stop_owned = unverified
        return handle

    async def release(assignment):
        events.append("release")

    runtime.provider.release = release
    backend.open = open_browser
    engine.backend_resolver = lambda name: backend
    with pytest.raises(OperationError) as error:
        async with runtime.operation(SPEC, KEY):
            pass
    assert error.value.code == "BROWSER_STOP_UNVERIFIED"
    record = await repo.load(KEY)
    assert record.instance and record.liveness == "unknown"
    assert "browser_binding" in record.settings and "release" not in events
