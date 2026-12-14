import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from typer.testing import CliRunner

from website_cli import ArtifactPolicy, ExecutionRuntime, OperationError, OperationSpec, SessionKey
from website_cli.artifacts import ArtifactWriter
from website_cli.cli import app
from website_cli.operations import OperationBinding
from website_cli.secrets import SecretValue


def runtime_at(tmp_path, **kwargs):
    return ExecutionRuntime(root=tmp_path / "state", coordination_root=tmp_path / "locks", **kwargs)


async def test_disabled_artifacts_do_not_serialize_or_create_output(tmp_path):
    runtime = runtime_at(tmp_path)
    opaque = object()

    async def call(ctx, args):
        return opaque

    assert (
        await runtime.execute(
            OperationBinding(OperationSpec("echo", "read"), call), {}, session=SessionKey("echo")
        )
        is opaque
    )
    assert not (tmp_path / "state").exists()


async def test_nested_summary_contains_outer_result_and_redacts_secrets(tmp_path):
    path = tmp_path / "reports" / "run.json"
    runtime = runtime_at(tmp_path, artifact_policy=ArtifactPolicy(summary=path))

    async def inner(ctx, args):
        return "inner"

    async def outer(ctx, args):
        assert ctx.artifacts is runtime.artifacts
        await runtime.execute(
            OperationBinding(OperationSpec("echo", "inner"), inner),
            {},
            session=SessionKey("echo"),
        )
        assert not path.exists()
        return {"answer": 42, "secret": SecretValue("hidden")}

    result = await runtime.execute(
        OperationBinding(OperationSpec("echo", "outer"), outer),
        {"password": "never-record-arguments"},
        session=SessionKey("echo"),
    )
    payload = json.loads(path.read_text())
    assert result["answer"] == payload["data"]["answer"] == 42
    assert payload["operation"] == "outer"
    assert payload["outcome"] == "completed"
    assert payload["data"]["secret"] == "<redacted>"
    assert "hidden" not in path.read_text()
    assert "never-record-arguments" not in path.read_text()


async def test_failure_summary_keeps_original_exception_and_omits_private_message(tmp_path):
    path = tmp_path / "summary.json"
    runtime = runtime_at(tmp_path, artifact_policy=ArtifactPolicy(summary=path))
    error = OperationError("SITE_FAILED", "private message", outcome="unknown")

    async def call(ctx, args):
        raise error

    with pytest.raises(OperationError) as caught:
        await runtime.execute(
            OperationBinding(OperationSpec("echo", "write"), call),
            {},
            session=SessionKey("echo"),
        )
    assert caught.value is error
    payload = json.loads(path.read_text())
    assert payload["outcome"] == "unknown"
    assert payload["error"]["code"] == "SITE_FAILED"
    assert "private message" not in path.read_text()


async def test_report_write_failure_does_not_change_completed_mutation(tmp_path, monkeypatch):
    warnings = []
    runtime = runtime_at(
        tmp_path,
        artifact_policy=ArtifactPolicy(summary=tmp_path / "summary.json"),
        diagnostics=warnings.append,
    )

    def fail(*args):
        raise OSError("private path detail")

    monkeypatch.setattr("website_cli.artifacts.atomic_json", fail)

    async def call(ctx, args):
        return "committed"

    assert (
        await runtime.execute(
            OperationBinding(OperationSpec("echo", "write", "changes_state"), call),
            {},
            session=SessionKey("echo"),
        )
        == "committed"
    )
    assert len(warnings) == 1 and "summary" in warnings[0].lower()
    assert "private path detail" not in warnings[0]


@pytest.mark.parametrize("hosted", [False, True])
async def test_unsupported_trace_rejected_before_acquisition_or_dispatch(tmp_path, hosted):
    events = []

    class Dispatcher:
        def routes(self, request):
            return hosted

        async def invoke(self, *args):
            events.append("dispatch")

    class Provider:
        async def acquire(self, request):
            events.append("acquire")

    runtime = runtime_at(
        tmp_path,
        artifact_policy=ArtifactPolicy(trace=tmp_path / "trace.zip"),
        dispatcher=Dispatcher(),
        provider=Provider(),
    )

    async def call(ctx, args):
        events.append("handler")

    spec = OperationSpec(
        "echo",
        "read",
        requires_browser=hosted,
        resource_needs=frozenset({"browser"}) if hosted else frozenset(),
    )
    with pytest.raises(OperationError) as error:
        await runtime.execute(OperationBinding(spec, call), {}, session=SessionKey("echo"))
    assert error.value.code == "CAPABILITY_UNSUPPORTED"
    assert events == []


@pytest.mark.parametrize("failure", [None, "error", "cancel"])
async def test_trace_stops_before_browser_detach_and_preserves_errors(tmp_path, failure):
    events = []
    path = tmp_path / "trace.zip"

    class Handle:
        capabilities = frozenset({"trace"})

        @asynccontextmanager
        async def with_trace(self, requested_path, *, output_dir):
            events.append("start")
            try:
                yield
            finally:
                events.append("stop")
                path.write_bytes(b"trace")

    class Manager:
        @asynccontextmanager
        async def connect(self, ctx):
            events.append("connect")
            try:
                yield Handle()
            finally:
                events.append("detach")

    runtime = runtime_at(
        tmp_path,
        artifact_policy=ArtifactPolicy(trace=path),
        browser_manager=Manager(),
    )

    async def call(ctx, args):
        events.append("handler")
        if failure == "error":
            raise ValueError("original")
        if failure == "cancel":
            raise asyncio.CancelledError
        return "done"

    binding = OperationBinding(
        OperationSpec("echo", "read", requires_browser=True, resource_needs=frozenset({"browser"})),
        call,
    )
    if failure:
        with pytest.raises(ValueError if failure == "error" else asyncio.CancelledError):
            await runtime.execute(binding, {}, session=SessionKey("echo"))
    else:
        assert await runtime.execute(binding, {}, session=SessionKey("echo")) == "done"
    assert events == ["connect", "start", "handler", "stop", "detach"]
    assert path.read_bytes() == b"trace"


async def test_stream_summary_counts_items_without_buffering_them(tmp_path):
    path = tmp_path / "stream.json"
    runtime = runtime_at(tmp_path, artifact_policy=ArtifactPolicy(summary=path))

    async def rows(ctx):
        yield object()
        yield object()

    iterator = runtime.invoke_stream(
        OperationSpec("echo", "rows"),
        {},
        session=SessionKey("echo"),
        local_call=rows,
    )
    await anext(iterator)

    async def nested_read(ctx, arguments):
        return "nested message body"

    await runtime.execute(
        OperationBinding(OperationSpec("echo", "read"), nested_read),
        {},
        session=SessionKey("echo"),
    )
    await iterator.aclose()
    payload = json.loads(path.read_text())
    assert payload["data"] == {"items": 1, "closed_early": True}
    assert "nested message body" not in path.read_text()


def test_policy_rejects_summary_trace_path_collision(tmp_path):
    with pytest.raises(OperationError, match="different"):
        ArtifactPolicy(summary=tmp_path / "same", trace=tmp_path / "same")


def artifact_fixture_site(monkeypatch, identity):
    import click

    from website_cli.cli import execute_site
    from website_cli.registry import SiteDefinition, sites

    class Client:
        def __init__(self, *, runtime, session="default", account=None):
            self.runtime, self.session, self.account = runtime, session, account

    @click.group()
    def command():
        pass

    @command.command("identity")
    @click.pass_context
    def invoke(ctx):
        execute_site(ctx, "artifact-fixture", "identity", identity)

    definition = SiteDefinition("artifact-fixture", Client, lambda: command)
    names = sites.names()
    monkeypatch.setattr(sites, "names", lambda: sorted(set(names) | {"artifact-fixture"}))
    monkeypatch.setitem(sites._loaded, "artifact-fixture", definition)


def test_cli_summary_uses_shared_result_without_changing_stdout(tmp_path, monkeypatch):
    async def identity(client):
        return {"login": "fixture", "id": 42}

    artifact_fixture_site(monkeypatch, identity)
    monkeypatch.setenv("WEBSITE_CLI_CONFIG", str(tmp_path / "missing.toml"))
    path = tmp_path / "summary.json"
    args = ["--json", "artifact-fixture", "identity"]
    baseline = CliRunner().invoke(app, args)
    result = CliRunner().invoke(app, ["--summary", str(path), *args])
    assert result.exit_code == 0, result.output
    assert result.stdout == baseline.stdout
    assert json.loads(path.read_text())["data"]["login"] == "fixture"


async def test_batch_summary_is_one_aggregate(tmp_path):
    from website_cli import SuppliedAccount

    path = tmp_path / "batch.json"
    runtime = runtime_at(tmp_path, artifact_policy=ArtifactPolicy(summary=path))

    async def call(account):
        async def work(ctx, args):
            return account.key

        return await runtime.execute(
            OperationBinding(OperationSpec("echo", "read"), work),
            {},
            session=SessionKey("echo", account.key),
            account=account,
        )

    result = await runtime.run_many(
        [SuppliedAccount("echo", "a"), SuppliedAccount("echo", "b")],
        "echo",
        call,
        concurrency=2,
    )
    assert len(result.accounts) == len(json.loads(path.read_text())["data"]["accounts"]) == 2


def test_explicit_module_writer_is_noop_without_destination(tmp_path):
    writer = ArtifactWriter()
    assert writer.write_summary(object()) is None
    assert not list(tmp_path.iterdir())


def test_module_writer_redacts_dataclass_secrets_and_job_errors(tmp_path):
    from website_cli import EnvSecret

    path = tmp_path / "report.json"
    writer = ArtifactWriter(ArtifactPolicy(summary=path))
    writer.write_summary(
        {
            "secret": SecretValue("hidden"),
            "reference": EnvSecret("PRIVATE_ENV"),
            "error": OperationError("FAILED", "private message", details="private details"),
        }
    )
    payload = json.loads(path.read_text())
    assert payload["secret"] == payload["reference"] == "<redacted>"
    assert payload["error"]["code"] == "FAILED"
    assert "private" not in path.read_text() and "hidden" not in path.read_text()


async def test_job_summary_keeps_partial_results_and_omits_error_details(tmp_path):
    path = tmp_path / "jobs.json"
    runtime = runtime_at(tmp_path, artifact_policy=ArtifactPolicy(summary=path))

    async def job(item, worker):
        if item == 1:
            raise OperationError("FAILED", "private message")
        return SecretValue("private value")

    result = await runtime.run_jobs([0, 1], job, concurrency=2)
    assert len(result.results) == 2
    rows = json.loads(path.read_text())["data"]["results"]
    assert rows[0]["data"] == "<redacted>"
    assert rows[1]["error"]["code"] == "FAILED"
    assert "private" not in path.read_text()


async def test_empty_result_honors_summary_without_acquisition(tmp_path):
    path = tmp_path / "empty.json"
    runtime = runtime_at(tmp_path, artifact_policy=ArtifactPolicy(summary=path))

    async def empty():
        return []

    assert (
        await runtime.artifacts.run(
            empty, site="artifact-fixture", operation="empty", session="default"
        )
        == []
    )
    assert json.loads(path.read_text())["data"] == []
    assert runtime.observations == []


async def test_unsupported_handle_and_trace_cleanup_failure_preserve_work(tmp_path):
    events = []
    diagnostics = []

    class Handle:
        capabilities = frozenset({"trace"})

        @asynccontextmanager
        async def with_trace(self, *args, **kwargs):
            try:
                yield
            finally:
                raise OSError("private failure")

    class Manager:
        @asynccontextmanager
        async def connect(self, ctx):
            yield Handle()

    runtime = runtime_at(
        tmp_path,
        artifact_policy=ArtifactPolicy(trace=tmp_path / "trace.zip"),
        browser_manager=Manager(),
        diagnostics=diagnostics.append,
    )

    async def call(ctx, args):
        events.append("write")
        return "committed"

    binding = OperationBinding(
        OperationSpec("echo", "write", "changes_state", True, frozenset({"browser"})),
        call,
    )
    assert await runtime.execute(binding, {}, session=SessionKey("echo")) == "committed"
    assert events == ["write"] and len(diagnostics) == 1
    assert "private failure" not in diagnostics[0]


def test_cli_partial_account_batch_saves_one_report(tmp_path, monkeypatch):
    async def identity(client):
        if client.account.key == "bad":
            raise OperationError("FAILED", "private message")
        return {"login": client.account.key, "id": 42}

    artifact_fixture_site(monkeypatch, identity)
    monkeypatch.setenv("WEBSITE_CLI_CONFIG", str(tmp_path / "missing.toml"))
    accounts = tmp_path / "accounts.json"
    accounts.write_text(
        json.dumps(
            [
                {"site": "artifact-fixture", "key": "good"},
                {"site": "artifact-fixture", "key": "bad"},
            ]
        )
    )
    path = tmp_path / "batch.json"
    result = CliRunner().invoke(
        app,
        [
            "--summary",
            str(path),
            "--accounts-file",
            str(accounts),
            "--concurrency",
            "2",
            "artifact-fixture",
            "identity",
        ],
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(path.read_text())
    assert payload["ok"] is False
    assert len(payload["data"]["accounts"]) == 2
    assert "private message" not in path.read_text()


def test_builtin_cli_commands_honor_artifact_controls(tmp_path, monkeypatch):
    from website_cli.registry import sites

    monkeypatch.setattr(sites, "names", lambda: ["artifact-fixture"])
    monkeypatch.setenv("WEBSITE_CLI_CONFIG", str(tmp_path / "missing.toml"))
    path = tmp_path / "modules.json"
    result = CliRunner().invoke(app, ["--summary", str(path), "modules", "list"])
    assert result.exit_code == 0, result.output
    assert "artifact-fixture" in json.loads(path.read_text())["data"]
    rejected = CliRunner().invoke(app, ["--trace", str(tmp_path / "trace.zip"), "modules", "list"])
    assert rejected.exit_code != 0
    assert not (tmp_path / "trace.zip").exists()
