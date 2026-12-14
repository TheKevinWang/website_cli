"""Run installed example entry points with offline site responses."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from typer.main import get_command

from website_cli.cli import app

pytest.importorskip("website_cli_examples")


@pytest.fixture
def invoke(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBSITE_CLI_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WEBSITE_CLI_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(
        "website_cli.sessions.coordination.user_data_dir", lambda *a, **k: str(tmp_path)
    )

    def run(*args):
        result = CliRunner().invoke(get_command(app), list(args), catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    return run


def test_installed_hn_command(invoke, monkeypatch):
    import httpx

    async def send(client, request, **kwargs):
        value = [1] if request.url.path.endswith("topstories.json") else {"title": "Fixture"}
        return httpx.Response(200, json=value, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    result = invoke("--json", "hn", "top", "--limit", "5")
    assert result["data"][0]["title"] == "Fixture"


def test_installed_quotes_command_and_selected_account(invoke, monkeypatch):
    seen = []

    async def navigate(url):
        assert url.startswith("https://quotes.toscrape.com/")

    async def evaluate(expression, *, world):
        return [{"text": "Quote", "author": "Writer", "tags": ["test"]}] * 30

    @asynccontextmanager
    async def connect(self, context):
        account = context.assignment.account
        seen.append((context.session.name, account.key if account else None))
        yield SimpleNamespace(navigate=navigate, evaluate_json=evaluate)

    monkeypatch.setattr("website_cli.browser.registry.DefaultBrowserManager.connect", connect)
    result = invoke("--session", "demo", "--json", "quotes", "list", "--limit", "25")
    assert len(result["data"]) == 25
    result = invoke("--account", "alice", "--json", "quotes", "list", "--limit", "1")
    assert len(result["data"]) == 1
    assert seen == [("demo", None), ("default", "alice")]
