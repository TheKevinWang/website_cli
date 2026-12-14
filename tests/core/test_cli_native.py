import click
import typer
from typer.testing import CliRunner

from website_cli.cli import app
from website_cli.registry import SiteDefinition, sites


def test_native_site_command_owns_arguments_help_output_and_exit(monkeypatch, tmp_path):
    observed = []

    @click.command(
        add_help_option=False,
        context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
    )
    @click.argument("argv", nargs=-1, type=click.UNPROCESSED)
    @click.pass_context
    def original(ctx, argv):
        observed.append((argv, ctx.find_root().obj.session))
        click.echo("original output")
        click.echo("original diagnostic", err=True)
        ctx.exit(17)

    definition = SiteDefinition("native", lambda **kwargs: None, lambda: original)
    monkeypatch.setattr(sites, "names", lambda: ["native"])
    monkeypatch.setattr(sites, "load", lambda name: definition)
    monkeypatch.setenv("WEBSITE_CLI_CONFIG", str(tmp_path / "missing.toml"))
    runner = CliRunner(mix_stderr=False)
    result = runner.invoke(
        app, ["--session", "work", "native", "--help", "browser", "--flag=value"]
    )
    assert result.exit_code == 17, result.output
    assert observed == [(("--help", "browser", "--flag=value"), "work")]
    assert result.stdout == "original output\n"
    assert result.stderr == "original diagnostic\n"


def test_root_help_lists_native_site_without_importing_it(monkeypatch):
    monkeypatch.setattr(sites, "names", lambda: ["native"])

    def load(name):
        raise AssertionError("Root help imported an integration")

    monkeypatch.setattr(sites, "load", load)
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    assert "native" in result.stdout


def test_typer_site_commands_still_work(monkeypatch, tmp_path):
    integration = typer.Typer()

    @integration.callback()
    def root():
        pass

    @integration.command()
    def status():
        typer.echo("typed output")

    definition = SiteDefinition("typed", lambda **kwargs: None, lambda: integration)
    monkeypatch.setattr(sites, "names", lambda: ["typed"])
    monkeypatch.setattr(sites, "load", lambda name: definition)
    monkeypatch.setenv("WEBSITE_CLI_CONFIG", str(tmp_path / "missing.toml"))
    result = CliRunner().invoke(app, ["typed", "status"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "typed output\n"
