import json

import pytest
from typer.testing import CliRunner

from website_cli import ExecutionRuntime, OperationError
from website_cli.cli import app
from website_cli.resources import ProvidedResources, providers
from website_cli.sessions.models import SessionKey


@pytest.mark.parametrize("action", ["recover", "delete"])
async def test_control_routes_without_allocating_or_importing_site(tmp_path, monkeypatch, action):
    calls = []

    class Provider(ProvidedResources):
        async def acquire(self, request):
            raise AssertionError("Control must never acquire")

        async def session_control(self, action, request):
            calls.append((action, request.session, request.needs))
            return {"recovered": True}

    monkeypatch.setattr(providers, "load", lambda name: lambda runtime: Provider({}))
    runtime = ExecutionRuntime(root=tmp_path, environment={}, settings={"proxy_source": "fixture"})
    assert await runtime.session_control(action, SessionKey("echo", "work")) == {
        "recovered": True
    }
    assert calls == [(action, SessionKey("echo", "work"), frozenset())]


async def test_supplied_status_stays_lazy_and_recovery_is_explicitly_unsupported(
    tmp_path, monkeypatch
):
    def forbidden(name):
        raise AssertionError("Supplied control must remain independent")

    monkeypatch.setattr(providers, "load", forbidden)
    runtime = ExecutionRuntime(root=tmp_path, environment={}, coordination_root=tmp_path / "locks")
    key = SessionKey("echo", "work")
    assert (await runtime.session_control("status", key)).key == key
    with pytest.raises(OperationError) as error:
        await runtime.session_control("recover", key)
    assert error.value.code == "RECOVERY_UNSUPPORTED"


async def test_invalid_control_action_fails_before_loading_provider(tmp_path):
    runtime = ExecutionRuntime(root=tmp_path, environment={})
    with pytest.raises(OperationError, match="action"):
        await runtime.session_control("purge", SessionKey("echo", "work"))


async def test_delete_respects_custom_lifecycle_without_touching_default_store(tmp_path):
    class Lifecycle:
        async def control(self, action, key):
            assert action == "delete"
            return "custom deletion"

    runtime = ExecutionRuntime(root=tmp_path, environment={}, session_lifecycle=Lifecycle())
    key = SessionKey("echo", "work")
    runtime.sessions.save(runtime.sessions.load(key))
    assert await runtime.session_control("delete", key) == "custom deletion"
    assert runtime.sessions.path(key).exists()
    assert runtime.browser_engine is None


async def test_delete_reports_unsupported_older_selected_engine(tmp_path):
    runtime = ExecutionRuntime(root=tmp_path, environment={}, browser_engine=object())
    with pytest.raises(OperationError) as caught:
        await runtime.session_control("delete", SessionKey("echo", "work"))
    assert caught.value.code == "SESSION_DELETE_UNSUPPORTED"


def test_cli_delete_forgets_only_named_record_and_keeps_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBSITE_CLI_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("WEBSITE_CLI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        "website_cli.cli.ExecutionRuntime",
        lambda **kwargs: ExecutionRuntime(coordination_root=tmp_path / "locks", **kwargs),
    )
    runtime = ExecutionRuntime(root=tmp_path, environment={})
    key = SessionKey("echo", "work")
    runtime.sessions.save(runtime.sessions.load(key))
    profile = tmp_path / "profiles" / "retained"
    profile.mkdir(parents=True)

    for _ in range(2):
        result = CliRunner().invoke(app, ["--session", "work", "sessions", "delete", "echo"])
        assert result.exit_code == 0, result.exception
        assert json.loads(result.stdout) == {
            "ok": True, "site": "echo", "operation": "sessions.delete", "session": "work",
            "data": None,
        }
        assert not runtime.sessions.path(key).exists()
        assert profile.exists()
