from pathlib import Path

import click
import pytest
import typer
from typer.testing import CliRunner

from website_cli import BrowserDebugPolicy, ExecutionRuntime, OperationError
from website_cli.cli import app
from website_cli.registry import SiteDefinition, sites


@pytest.fixture
def registered(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBSITE_CLI_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setenv("WEBSITE_CLI_DATA_DIR", str(tmp_path / "data"))

    def register(command, *, shared=True):
        definition = SiteDefinition(
            "fixture", lambda **kwargs: None, lambda: command, cli_debug_options=shared,
        )
        monkeypatch.setattr(sites, "names", lambda: ["fixture"])
        monkeypatch.setattr(sites, "load", lambda name: definition)

    return register


@pytest.mark.parametrize("position", ["before", "after", "mixed"])
@pytest.mark.parametrize("native", [False, True])
def test_shared_debug_flags_reach_typer_and_native_runtimes(registered, tmp_path, position, native):
    seen = []

    def capture(ctx):
        source = ctx.find_root().obj.runtime
        # Native dispatchers constructing their own runtime inherit this CLI policy.
        seen.append((
            source.browser_debug, ExecutionRuntime().browser_debug, source.artifacts.policy,
        ))

    if native:
        @click.command()
        @click.argument("argv", nargs=-1, type=click.UNPROCESSED)
        @click.pass_context
        def command(ctx, argv):
            assert argv == ("run", "item")
            capture(ctx)
    else:
        command = typer.Typer()

        @command.command()
        def run(ctx: typer.Context, item: str):
            assert item == "item"
            capture(ctx)

        @command.callback()
        def root():
            pass

    registered(command)
    trace = str(tmp_path / "trace.zip")
    flags = ["--cdp", "http://127.0.0.1:9222", "--keep-open", "--trace", trace]
    args = {
        "before": [*flags, "fixture", "run", "item"],
        "after": ["fixture", "run", "item", *flags],
        "mixed": ["--keep-open", "fixture", "--cdp=http://127.0.0.1:9222",
                  "run", "item", "--trace=" + trace],
    }[position]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.exception
    source, inherited, artifacts = seen[0]
    assert source == inherited == BrowserDebugPolicy("http://127.0.0.1:9222", True)
    assert artifacts.trace == Path(trace).absolute()
    assert ExecutionRuntime().browser_debug == BrowserDebugPolicy()


@pytest.mark.parametrize("flag", ["--cdp", "--keep-open", "--trace"])
def test_declared_module_option_values_are_not_consumed_as_debug_flags(registered, flag):
    seen = []

    @click.command()
    @click.option("--title", "-t")
    @click.option("--pair", nargs=2)
    @click.pass_context
    def command(ctx, title, pair):
        seen.append((title, pair, ctx.find_root().obj.runtime.browser_debug))

    registered(command)
    result = CliRunner().invoke(app, ["fixture", "--title", flag, "--pair", flag, "x"])
    assert result.exit_code == 0, result.exception
    assert seen == [(flag, (flag, "x"), BrowserDebugPolicy())]
    result = CliRunner().invoke(app, ["fixture", "-t" + flag])
    assert result.exit_code == 0, result.exception
    assert seen[-1][0] == flag


def test_literal_separator_preserves_opaque_native_arguments(registered):
    seen = []

    class NativeCommand(click.Command):
        def parse_args(self, ctx, args):
            ctx.params["argv"] = args
            return []

    @click.command(cls=NativeCommand)
    @click.pass_context
    def command(ctx, argv):
        seen.append((argv, ctx.find_root().obj.runtime.browser_debug))

    registered(command)
    result = CliRunner().invoke(app, ["fixture", "run", "--", "--keep-open", "--trace", "value"])
    assert result.exit_code == 0, result.exception
    assert seen == [(["run", "--", "--keep-open", "--trace", "value"], BrowserDebugPolicy())]


def test_existing_opaque_cli_keeps_its_legacy_debug_flags(registered):
    seen = []

    class NativeCommand(click.Command):
        def parse_args(self, ctx, args):
            ctx.params["argv"] = args
            return []

    @click.command(cls=NativeCommand)
    @click.pass_context
    def command(ctx, argv):
        seen.append((argv, ctx.find_root().obj.runtime.browser_debug))

    registered(command, shared=False)
    original = ["run", "--cdp", "http://localhost:9222", "--trace", "x.zip", "--keep-open"]
    result = CliRunner().invoke(app, ["fixture", *original])
    assert result.exit_code == 0, result.exception
    assert seen == [(original, BrowserDebugPolicy())]


@pytest.mark.parametrize("args", [
    ["modules", "list", "--cdp", "http://127.0.0.1:9222"],
    ["modules", "list", "--keep-open"],
    ["modules", "list", "--trace", "trace.zip"],
])
def test_browserless_builtins_reject_debug_flags(args):
    result = CliRunner().invoke(app, args)
    assert isinstance(result.exception, OperationError)
    assert result.exception.code == "CAPABILITY_UNSUPPORTED"


@pytest.mark.parametrize("args", [
    ["modules", "list", "--cdp"],
    ["modules", "list", "--trace"],
    ["modules", "list", "--cdp", "--keep-open"],
])
def test_missing_debug_values_are_usage_errors(args):
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2


def test_repeated_debug_values_use_last_occurrence(registered):
    seen = []

    @click.command()
    @click.pass_context
    def command(ctx):
        seen.append(ctx.find_root().obj.runtime.browser_debug.cdp)

    registered(command)
    result = CliRunner().invoke(app, [
        "--cdp", "http://127.0.0.1:9222", "fixture", "--cdp=http://127.0.0.1:9333",
    ])
    assert result.exit_code == 0, result.exception
    assert seen == ["http://127.0.0.1:9333"]


@pytest.mark.parametrize("endpoint", ["", "localhost:9222", "file:///tmp/x", "http://x:99999",
                                      "http://user:password@localhost:9222", "http://x y:9222"])
def test_invalid_cdp_endpoints_fail_before_command(registered, endpoint):
    @click.command()
    def command():
        pytest.fail("Invalid endpoint reached command")

    registered(command)
    result = CliRunner().invoke(app, ["fixture", "--cdp", endpoint])
    assert isinstance(result.exception, OperationError)
    assert result.exception.code == "INVALID_INPUT"
