import asyncio
import contextvars
import json
from dataclasses import dataclass

import pytest

from website_cli import EnvSecret, ExecutionRuntime, OperationError, OperationSpec, SecretValue
from website_cli.accounts import SuppliedAccount, load_accounts, validate_accounts
from website_cli.batch import run_many
from website_cli.config import Configuration, load_config, resolve_settings
from website_cli.operations import ExecutionHooks, OperationBinding
from website_cli.output import dumps
from website_cli.resources import ProvidedResources
from website_cli.sessions.models import SessionKey

SPEC = OperationSpec("echo", "read")
KEY = SessionKey("echo", "test")


@pytest.fixture
def runtime(tmp_path):
    return ExecutionRuntime(root=tmp_path, coordination_root=tmp_path / "locks", environment={})


def test_secret_redaction_nested():
    @dataclass
    class Row:
        secret: object

    data = {"a": [Row(SecretValue("never-print")), EnvSecret("SECRET_NAME")]}
    text = dumps(data)
    assert "never-print" not in text and "SECRET_NAME" not in text
    assert "never-print" not in repr(SecretValue("never-print"))


def test_accounts_input_and_duplicate_validation(tmp_path):
    path = tmp_path / "accounts.json"
    path.write_text(json.dumps({"site": "echo", "key": "a", "secrets": {"password": {"env": "P"}}}))
    account = load_accounts(path)[0]
    with pytest.raises(OperationError, match="unavailable"):
        account.resolve({})
    assert account.resolve({"P": "x"}).secrets["password"] == SecretValue("x")
    normalized = validate_accounts([account, SuppliedAccount("echo", "b")], "echo")
    assert normalized[0].session != normalized[1].session
    with pytest.raises(OperationError):
        validate_accounts([account, account], "echo")
    with pytest.raises(OperationError):
        validate_accounts(
            [
                SuppliedAccount("echo", "a", session="one"),
                SuppliedAccount("echo", "b", session="one"),
            ],
            "echo",
        )
    path.write_text('{"site":"echo","key":"a","secrets":{"password":"plaintext"}}')
    with pytest.raises(OperationError) as error:
        load_accounts(path)
    assert "plaintext" not in str(error.value)


def test_config_precedence_and_bound_conflict(tmp_path):
    config = Configuration(sites={"echo": {"timeout": 50}})
    assert resolve_settings(config, "echo").timeout == 50
    assert resolve_settings(config, "echo", session={"timeout": 40}).timeout == 40
    assert (
        resolve_settings(
            config, "echo", session={"timeout": 40}, environment={"WEBSITE_CLI_TIMEOUT": "30"}
        ).timeout
        == 30
    )
    assert (
        resolve_settings(
            config, "echo", explicit={"timeout": 20}, environment={"WEBSITE_CLI_TIMEOUT": "30"}
        ).timeout
        == 20
    )
    with pytest.raises(OperationError) as error:
        resolve_settings(config, "echo", explicit={"proxy": "new"}, session={"proxy": "old"})
    assert error.value.code == "REBIND_REQUIRED"
    path = tmp_path / "config.toml"
    path.write_text("schema_version = 2")
    with pytest.raises(OperationError):
        load_config(path)


async def test_same_task_nested_read_stream_and_foreign_task_rejection(runtime):
    calls = []

    async def local(ctx):
        calls.append(ctx.observation_id)
        return "read"

    async def batches(ctx):
        yield ctx.assignment
        yield ctx.assignment

    iterator = runtime.invoke_stream(SPEC, {}, session=KEY, local_call=batches)
    await anext(iterator)
    assert await runtime.invoke(SPEC, {}, session=KEY, local_call=local) == "read"
    with pytest.raises(OperationError) as error:
        await asyncio.create_task(runtime.invoke(SPEC, {}, session=KEY, local_call=local))
    assert error.value.code == "NESTED_TASK_OWNERSHIP"
    entered = asyncio.Event()

    async def contender():
        async with runtime.operation(SPEC, KEY):
            entered.set()

    task = asyncio.create_task(contender(), context=contextvars.Context())
    await asyncio.sleep(0.05)
    assert not entered.is_set()
    await iterator.aclose()
    await asyncio.wait_for(task, 2)
    assert entered.is_set()


async def test_batch_preserves_order_bounds_and_stop_does_not_replay():
    active = 0
    peak = 0
    calls = []

    async def method(account):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        calls.append(account.key)
        await asyncio.sleep(0.01)
        active -= 1
        if account.key == "1":
            raise OperationError("UNCERTAIN", "Write reply lost", outcome="unknown")
        return account.key

    accounts = [SuppliedAccount("echo", str(i)) for i in range(5)]
    result = await run_many(accounts, "echo", method, concurrency=2)
    assert [row.key for row in result.accounts] == [str(i) for i in range(5)]
    assert peak == 2 and calls.count("1") == 1 and not result.ok
    calls.clear()
    result = await run_many(accounts, "echo", method, stop_on_error=True)
    assert calls == ["0", "1"]
    assert [r.status for r in result.accounts] == [
        "completed",
        "failed",
        "skipped",
        "skipped",
        "skipped",
    ]


async def test_batch_validates_all_secrets_before_work(runtime):
    calls = []

    async def method(account):
        calls.append(account)

    with pytest.raises(OperationError):
        await runtime.run_many(
            [
                SuppliedAccount("echo", "a"),
                SuppliedAccount("echo", "b", secrets={"p": EnvSecret("MISSING")}),
            ],
            "echo",
            method,
        )
    assert calls == []


async def test_host_dispatch_precedes_acquisition_and_host_local_avoids_recursion(tmp_path):
    events = []

    class Provider(ProvidedResources):
        async def acquire(self, request):
            events.append("acquire")
            return await super().acquire(request)

    class Dispatcher:
        def routes(self, request):
            return True

        async def invoke(self, spec, arguments, request):
            events.append("dispatch")
            return 7

    runtime = ExecutionRuntime(
        provider=Provider({}),
        dispatcher=Dispatcher(),
        root=tmp_path,
        coordination_root=tmp_path / "locks",
    )

    async def local(ctx):
        events.append("local")
        return 3

    assert await runtime.invoke(SPEC, {}, session=KEY, local_call=local) == 7
    assert events == ["dispatch"]
    runtime.host_local = True
    assert await runtime.invoke(SPEC, {}, session=KEY, local_call=local) == 3
    assert events == ["dispatch", "acquire", "local"]


async def test_hooks_resources_release_and_error_adaptation(runtime):
    events = []

    class Provider(ProvidedResources):
        async def report(self, assignment, observation):
            events.append("report")
            raise OSError("offline")

        async def release(self, assignment):
            events.append("release")

    runtime.provider = Provider({})

    async def before(ctx):
        events.append("before")

    async def after(ctx):
        events.append("after")

    async def local(ctx):
        events.append("local")
        return "done"

    async def bound(ctx, arguments):
        return await local(ctx)

    binding = OperationBinding(SPEC, bound, execution_hooks=ExecutionHooks(before, after))
    assert await runtime.invoke(SPEC, {}, session=KEY, local_call=local, binding=binding) == "done"
    assert events == ["before", "local", "after", "report", "release"]
    assert runtime.observations[-1].outcome == "completed"


async def test_cancel_releases_and_does_not_retry(runtime):
    started = asyncio.Event()
    count = 0

    async def write(ctx):
        nonlocal count
        count += 1
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        runtime.invoke(
            OperationSpec("echo", "write", effects="changes_state"),
            {},
            session=KEY,
            local_call=write,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert count == 1 and runtime.observations[-1].outcome == "unknown"
    async with runtime.operation(SPEC, KEY):
        pass


async def test_nested_runtime_cannot_adopt_a_different_store(runtime, tmp_path):
    other = ExecutionRuntime(
        root=tmp_path / "other", coordination_root=tmp_path / "locks", environment={}
    )
    async with runtime.operation(SPEC, KEY):
        with pytest.raises(OperationError) as error:
            async with other.operation(SPEC, KEY):
                pass
        assert error.value.code == "NESTED_CONTEXT_CONFLICT"


async def test_provider_selection_is_lazy_and_combined(runtime, monkeypatch):
    from website_cli.resources import ResourceAssignment, providers

    calls = []

    class Provider:
        async def acquire(self, request):
            calls.append((request.account_source, request.proxy_source))
            return ResourceAssignment()

        async def report(self, assignment, observation):
            calls.append("report")

        async def release(self, assignment):
            calls.append("release")

    def load(name):
        calls.append(name)
        return lambda runtime: Provider()

    monkeypatch.setattr(providers, "load", load)
    async with runtime.operation(SPEC, KEY):
        assert calls == []
    runtime.explicit_settings.update(account_source="fixture", proxy_source="fixture")
    async with runtime.operation(SPEC, KEY) as context:
        assert context.assignment.provider == "fixture"
    assert calls == ["fixture", ("fixture", "fixture"), "report", "release"]


def test_empty_explicit_selection_is_rejected(tmp_path):
    path = tmp_path / "empty.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(OperationError, match="no accounts"):
        load_accounts(path)
