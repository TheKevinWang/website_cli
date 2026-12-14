"""Exercise public dependency contracts with loopback infrastructure."""

import json
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from website_cli import ExecutionRuntime, OperationError
from website_cli.browser.models import BrowserOptions
from website_cli.resources import Observation, ResourceRequest
from website_cli.sessions.models import SessionKey


class FixturePage(BaseHTTPRequestHandler):
    def do_GET(self):
        payload = (
            b"<title>Public browser fixture</title>"
            b"<label for='query'>Search</label><input id='query'>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@contextmanager
def loopback_page():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FixturePage)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


browser_required = pytest.mark.skipif(
    os.environ.get("WEBSITE_CLI_TEST_BROWSERS") != "1",
    reason="opt in to installed loopback browsers",
)


@browser_required
async def test_chrome_reattaches_before_owned_shutdown(tmp_path):
    plugin = pytest.importorskip("website_cli_zendriver")
    backend = plugin.ZendriverBackend()
    handle = await backend.open(
        BrowserOptions(
            profile=str(tmp_path / "profile"),
            route_intent="direct",
            launch_arguments=("--disable-background-networking",),
            executable_path=os.environ.get("WEBSITE_CLI_TEST_CHROME_EXECUTABLE"),
        )
    )
    try:
        with loopback_page() as url:
            await handle.navigate(url)
            snapshot = await handle.snapshot()
            assert 'textbox "Search"' in snapshot.text
            await handle.fill(snapshot.references[0], "framework")
            assert (
                await handle.evaluate_json("document.querySelector('#query').value")
                == "framework"
            )
            with pytest.raises(OperationError, match="fresh snapshot"):
                await handle.click(snapshot.references[0])
            async with handle.work_tab(url) as work:
                assert (
                    await work.evaluate_json("document.title")
                    == "Public browser fixture"
                )
            await handle.detach()
            external = await backend.attach(
                replace(handle.instance, ownership="external")
            )
            try:
                assert await external.probe()
                assert await external.stop_owned() is False
            finally:
                await external.detach()
            handle = await backend.attach(handle.instance)
            assert (
                await handle.evaluate_json("document.querySelector('#query').value")
                == "framework"
            )
    finally:
        primary = sys.exception()
        try:
            if not handle.owns_transport:
                handle = await backend.attach(handle.instance)
            try:
                assert await handle.stop_owned()
            finally:
                await handle.detach()
        except Exception as error:
            if primary is None:
                raise
            primary.add_note(f"Chrome fixture cleanup failed: {type(error).__name__}")


@browser_required
async def test_camoufox_reuses_profile_with_a_new_browser(tmp_path):
    plugin = pytest.importorskip("website_cli_camoufox")
    backend = plugin.CamoufoxBackend()
    options = BrowserOptions(
        kind="camoufox",
        profile=str(tmp_path / "profile"),
        route_intent="direct",
        executable_path=os.environ.get("WEBSITE_CLI_TEST_CAMOUFOX_EXECUTABLE"),
    )
    with loopback_page() as url:
        first = await backend.open(options)
        try:
            await first.navigate(url)
            assert 'textbox "Search"' in (await first.snapshot()).text
            await first.evaluate_json(
                "localStorage.setItem('fixture', 'saved')", world="main"
            )
        finally:
            assert await first.stop_owned()
        second = await backend.open(options)
        try:
            assert second.instance.id != first.instance.id
            await second.navigate(url)
            assert (
                await second.evaluate_json(
                    "localStorage.getItem('fixture')", world="main"
                )
                == "saved"
            )
        finally:
            assert await second.stop_owned()


async def test_released_spinneret_acquire_report_release_and_short_grant(
    monkeypatch, tmp_path
):
    plugin = pytest.importorskip("website_cli_spinneret")
    httpx = pytest.importorskip("httpx")
    spinneret = pytest.importorskip("spinneret")
    calls = []
    ttl = timedelta(minutes=10)

    def reply(request):
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content)
        calls.append((method, payload))
        if method == "Acquire":
            expires = (datetime.now(UTC) + ttl).isoformat()
            return httpx.Response(
                200,
                json={
                    "lease": {
                        "lease_id": "fixture-lease",
                        "identity_id": "fixture-identity",
                        "expires_at": expires,
                    },
                    "proxy": {"url": "http://127.0.0.1:8999"},
                },
            )
        if method == "Report":
            return httpx.Response(200, json={"accepted": 1})
        return httpx.Response(200, json={})

    runtime = ExecutionRuntime(
        root=tmp_path,
        coordination_root=tmp_path / "locks",
        environment={
            "SPINNERET_URL": "http://127.0.0.1:8080",
            "SPINNERET_TOKEN": "spn_fixture",
        },
    )
    provider = plugin.create(runtime)
    request = ResourceRequest("hn", SessionKey("hn"), proxy_source="spinneret")
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        monkeypatch.setattr(
            provider,
            "_client",
            lambda: spinneret.AsyncClient(
                provider.url,
                provider.token.value,
                http_client=http,
            ),
        )
        assigned = await provider.acquire(request)
        assert assigned.proxy.value == "http://127.0.0.1:8999"
        await provider.report(assigned, Observation("fixture-1", "hn.top", "completed"))
        await provider.release(assigned)
        assert [method for method, _ in calls] == ["Acquire", "Report", "Release"]
        assert calls[1][1]["reports"][0]["outcome_hint"] == "success"
        assert calls[1][1]["reports"][0].get("release", False) is False
        ttl = timedelta(seconds=10)
        with pytest.raises(OperationError) as error:
            await provider.acquire(request)
        assert error.value.code == "LEASE_TOO_SHORT"
        assert [method for method, _ in calls[-2:]] == ["Acquire", "Release"]
