"""Chrome lifecycle and browser handles using released Zendriver."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import zendriver as zd
from zendriver import cdp

from website_cli.browser.dom import DOMHandle, proxy_parts, require_profile
from website_cli.browser.models import BrowserOptions, SnapshotReference
from website_cli.errors import OperationError
from website_cli.processes import (
    ProcessIdentity,
    is_process_absent,
    launch_detached,
    stop_process,
    verify_process_receipt,
)
from website_cli.sessions.models import BrowserInstance


class ZendriverHandle(DOMHandle):
    capabilities = frozenset({"keyboard", "isolated_evaluation"})

    def __init__(
        self, instance: BrowserInstance, browser: Any, tab: Any, *, owns_transport: bool
    ) -> None:
        super().__init__()
        self.instance = instance
        self.browser = browser
        self.tab = tab
        self.owns_transport = owns_transport

    async def navigate(self, url: str) -> None:
        self.invalidate_snapshot()
        _, _, error, *_ = await self.tab.send(cdp.page.navigate(url))
        if error:
            raise OperationError(
                "BROWSER_NAVIGATION_FAILED", "Chrome could not navigate"
            )
        async with asyncio.timeout(20):
            # CDP exposes current document readiness via a page query.
            while await self.tab.evaluate("document.readyState") not in {  # noqa: ASYNC110
                "interactive",
                "complete",
            }:
                await asyncio.sleep(0.05)

    async def evaluate_json(self, expression: str, *, world: str = "isolated") -> Any:
        if world == "main":
            return await self.tab.evaluate(expression, await_promise=True)
        if world != "isolated":
            raise OperationError("INVALID_INPUT", "Unknown browser evaluation world")
        frame = await self.tab.send(cdp.page.get_frame_tree())
        context = await self.tab.send(
            cdp.page.create_isolated_world(frame.frame.id_, world_name="website-cli")
        )
        value, failure = await self.tab.send(
            cdp.runtime.evaluate(
                expression, context_id=context, await_promise=True, return_by_value=True
            )
        )
        if failure is not None:
            raise OperationError("BROWSER_EVALUATION_FAILED", "Page expression failed")
        return value.value

    async def _element(self, reference: SnapshotReference) -> Any:
        element = await self.tab.select(await self.selector(reference), timeout=1)
        if element is None:
            raise OperationError("STALE_REFERENCE", "The referenced control changed")
        return element

    async def click(self, reference: SnapshotReference) -> None:
        await (await self._element(reference)).click()

    async def fill(self, reference: SnapshotReference, value: str) -> None:
        element = await self._element(reference)
        await element.click()
        await element.clear_input_by_deleting()
        await element.send_keys(value)

    async def upload(self, reference: SnapshotReference, paths: list[Path]) -> None:
        await (await self._element(reference)).send_file(*(str(path) for path in paths))

    async def press_key(self, key: str) -> None:
        code, number = {
            "Enter": ("Enter", 13),
            "Tab": ("Tab", 9),
            "Escape": ("Escape", 27),
            "Space": ("Space", 32),
            "Backspace": ("Backspace", 8),
            "ArrowDown": ("ArrowDown", 40),
            "ArrowUp": ("ArrowUp", 38),
        }.get(key, ("", 0))
        if not number:
            raise OperationError("INVALID_INPUT", "Unsupported Chrome key")
        self.invalidate_snapshot()
        for event in ("keyDown", "keyUp"):
            await self.tab.send(
                cdp.input_.dispatch_key_event(
                    event,
                    key=" " if key == "Space" else key,
                    code=code,
                    windows_virtual_key_code=number,
                    text=("\r" if key == "Enter" else " ")
                    if event == "keyDown" and key in {"Enter", "Space"}
                    else None,
                )
            )

    @asynccontextmanager
    async def work_tab(
        self, url: str = "about:blank"
    ) -> AsyncIterator[ZendriverHandle]:
        target = await self.browser.connection.send(
            cdp.target.create_target("about:blank")
        )
        try:
            async with asyncio.timeout(5):
                # The driver populates its target list asynchronously.
                while (  # noqa: ASYNC110
                    tab := next(
                        (
                            item
                            for item in self.browser.tabs
                            if item.target_id == target
                        ),
                        None,
                    )
                ) is None:
                    await asyncio.sleep(0.05)
            handle = ZendriverHandle(
                replace(self.instance, ownership="temporary_work_tab"),
                self.browser,
                tab,
                owns_transport=False,
            )
            if url != "about:blank":
                await handle.navigate(url)
            yield handle
        finally:
            await self.browser.connection.send(cdp.target.close_target(target))

    async def detach(self) -> None:
        self.invalidate_snapshot()
        if not self.owns_transport:
            return
        self.owns_transport = False
        browser_connection = self.browser.connection
        try:
            for tab in list(self.browser.tabs):
                if not tab.closed:
                    await tab.aclose()
        finally:
            if browser_connection is not None:
                await browser_connection.aclose()
            self.browser.connection = None

    async def probe(self) -> bool:
        try:
            if self.instance.ownership == "managed":
                await asyncio.to_thread(verify_process_receipt, _receipt(self.instance))
            async with asyncio.timeout(3):
                await self.browser.connection.send(cdp.browser.get_version())
            return True
        except Exception:
            return False

    async def stop_owned(self) -> bool:
        if self.instance.ownership != "managed":
            return False
        receipt = _receipt(self.instance)
        if await asyncio.to_thread(is_process_absent, receipt.pid):
            return True
        await asyncio.to_thread(verify_process_receipt, receipt)
        try:
            async with asyncio.timeout(3):
                await self.browser.connection.send(cdp.browser.close())
        except Exception:
            pass  # A receipt-checked stop below handles a lost close response.
        for _ in range(20):
            await asyncio.sleep(0.1)
            if await asyncio.to_thread(is_process_absent, receipt.pid):
                return True
        try:
            await asyncio.to_thread(stop_process, receipt)
        except OperationError as error:
            if error.code != "PROCESS_STOP_UNVERIFIED":
                raise
            for _ in range(15):
                await asyncio.sleep(0.2)
                if await asyncio.to_thread(is_process_absent, receipt.pid):
                    return True
            raise
        return True


def _receipt(instance: BrowserInstance) -> ProcessIdentity:
    if instance.pid is None or instance.start_identity is None:
        raise OperationError(
            "OWNERSHIP_UNVERIFIED", "Chrome has no saved process receipt"
        )
    return ProcessIdentity(instance.id, instance.pid, instance.start_identity)


def _endpoint(value: str | None) -> tuple[str, int]:
    try:
        parsed = urlsplit(value or "")
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost"}
            or not parsed.port
            or parsed.path not in {"", "/"}
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
        return parsed.hostname, parsed.port
    except ValueError:
        raise OperationError(
            "INVALID_INPUT", "Chrome CDP requires a loopback HTTP endpoint"
        ) from None


class ZendriverBackend:
    kinds = frozenset({"chrome"})
    debug_capabilities = frozenset({"cdp", "keep_open"})

    async def open(self, options: BrowserOptions) -> ZendriverHandle:
        profile = require_profile(options.profile)
        if options.kind != "chrome" or options.backend_options:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Unsupported Chrome launch settings"
            )
        blocked = (
            "--user-data-dir",
            "--remote-debugging",
            "--proxy-",
            "--no-proxy-server",
        )
        if any(
            argument.startswith(blocked) or not argument.startswith("--")
            for argument in options.launch_arguments
        ):
            raise OperationError(
                "INVALID_INPUT", "Launch argument conflicts with the browser policy"
            )
        try:
            binary = (
                options.executable_path
                or zd.Config(user_data_dir=str(profile)).browser_executable_path
            )
        except (FileNotFoundError, ValueError):
            raise OperationError(
                "BROWSER_UNAVAILABLE", "Install a Chrome or Chromium browser"
            ) from None
        arguments = [
            str(binary),
            f"--user-data-dir={profile}",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            *options.launch_arguments,
        ]
        if options.headless:
            arguments.append("--headless=new")
        if options.proxy:
            url, user, password = proxy_parts(options.proxy)
            if user is not None or password is not None:
                raise OperationError(
                    "CAPABILITY_UNSUPPORTED",
                    "Chrome requires a proxy URL without credentials",
                )
            arguments.append(f"--proxy-server={url}")
        elif options.route_intent == "direct":
            arguments.append("--no-proxy-server")
        arguments.append("about:blank")
        port_file = profile / "DevToolsActivePort"
        baseline = port_file.stat().st_mtime_ns if port_file.exists() else None
        receipt = launch_detached(arguments)
        stage = "Chrome did not open a debugging endpoint"
        try:
            async with asyncio.timeout(30):
                while True:
                    try:
                        if port_file.stat().st_mtime_ns != baseline:
                            port, socket_path = port_file.read_text(
                                encoding="ascii"
                            ).splitlines()[:2]
                            if 0 < int(port) <= 65535 and socket_path.startswith(
                                "/devtools/browser/"
                            ):
                                break
                    except (OSError, ValueError):
                        pass
                    if await asyncio.to_thread(is_process_absent, receipt.pid):
                        raise OperationError(
                            "BROWSER_START_FAILED", "Chrome exited during startup"
                        )
                    await asyncio.sleep(0.15)
            stage = "Zendriver could not attach to Chrome"
            return await self.attach(
                BrowserInstance(
                    receipt.instance_id,
                    "chrome",
                    receipt.pid,
                    receipt.start_identity,
                    f"http://127.0.0.1:{port}",
                    str(profile),
                )
            )
        except BaseException as exc:
            try:
                await asyncio.to_thread(stop_process, receipt)
            except Exception:
                raise OperationError(
                    "BROWSER_CLEANUP_FAILED",
                    "Chrome startup cleanup could not be verified",
                    details={"cleanup_unverified": True},
                ) from None
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise OperationError("BROWSER_START_FAILED", stage) from None

    async def attach(self, instance: BrowserInstance) -> ZendriverHandle:
        if instance.kind != "chrome":
            raise OperationError(
                "BROWSER_KIND_UNSUPPORTED", "Expected a Chrome browser"
            )
        host, port = _endpoint(instance.endpoint)
        if instance.ownership == "managed":
            await asyncio.to_thread(verify_process_receipt, _receipt(instance))
        async with asyncio.timeout(20):
            browser = await zd.start(
                host=host, port=port, user_data_dir=instance.profile
            )
        try:
            tab = next(iter(browser.tabs), None)
            if tab is None:
                raise OperationError("BROWSER_UNAVAILABLE", "Chrome has no open page")
            return ZendriverHandle(instance, browser, tab, owns_transport=True)
        except BaseException:
            if browser.connection is not None:
                await browser.connection.aclose()
                browser.connection = None
            raise

    async def borrow(self, tab: object, *, coordination_key: str) -> ZendriverHandle:
        if not coordination_key or not isinstance(tab, zd.Tab):
            raise OperationError(
                "INVALID_INPUT",
                "Borrowing requires a Zendriver tab and coordination key",
            )
        return ZendriverHandle(
            BrowserInstance(coordination_key, "chrome", ownership="borrowed"),
            tab.browser,
            tab,
            owns_transport=False,
        )
