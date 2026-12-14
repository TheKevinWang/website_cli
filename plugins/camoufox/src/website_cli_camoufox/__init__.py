"""An operation-owned Camoufox browser with a reusable on-disk profile."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from camoufox.async_api import AsyncCamoufox
from playwright.async_api import BrowserContext, Page

from website_cli.browser.dom import DOMHandle, proxy_parts, require_profile
from website_cli.browser.models import BrowserOptions, SnapshotReference
from website_cli.errors import OperationError
from website_cli.sessions.models import BrowserInstance


class CamoufoxHandle(DOMHandle):
    capabilities = frozenset({"keyboard", "main_world_evaluation"})
    snapshot_world = "main"

    def __init__(
        self,
        instance: BrowserInstance,
        page: Page,
        *,
        owner: AsyncCamoufox | None = None,
    ) -> None:
        super().__init__()
        self.instance = instance
        self.page = page
        self.owner = owner

    async def navigate(self, url: str) -> None:
        self.invalidate_snapshot()
        await self.page.goto(url, wait_until="domcontentloaded")

    async def evaluate_json(self, expression: str, *, world: str = "isolated") -> Any:
        if world != "main":
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Camoufox exposes main-world page evaluation"
            )
        return await self.page.evaluate(expression)

    async def click(self, reference: SnapshotReference) -> None:
        await self.page.locator(await self.selector(reference)).click()

    async def fill(self, reference: SnapshotReference, value: str) -> None:
        await self.page.locator(await self.selector(reference)).fill(value)

    async def upload(self, reference: SnapshotReference, paths: list[Path]) -> None:
        await self.page.locator(await self.selector(reference)).set_input_files(paths)

    async def press_key(self, key: str) -> None:
        self.invalidate_snapshot()
        await self.page.keyboard.press(key)

    @asynccontextmanager
    async def work_tab(self, url: str = "about:blank") -> AsyncIterator[CamoufoxHandle]:
        page = await self.page.context.new_page()
        try:
            handle = CamoufoxHandle(
                replace(self.instance, ownership="temporary_work_tab"), page
            )
            await handle.navigate(url)
            yield handle
        finally:
            await page.close()

    async def detach(self) -> None:
        self.invalidate_snapshot()

    async def stop_owned(self) -> bool:
        if self.owner is None:
            return False
        async with asyncio.timeout(15):
            await self.owner.__aexit__(None, None, None)
        self.owner = None
        return True

    async def probe(self) -> bool:
        return not self.page.is_closed()


class CamoufoxBackend:
    kinds = frozenset({"camoufox"})
    debug_capabilities: frozenset[str] = frozenset()
    operation_owned = True

    async def open(self, options: BrowserOptions) -> CamoufoxHandle:
        if options.kind != "camoufox" or options.launch_arguments:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Unsupported Camoufox launch settings"
            )
        if set(options.backend_options) - {"browser"}:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Unknown public Camoufox setting"
            )
        profile = require_profile(options.profile)
        launch: dict[str, Any] = {
            "persistent_context": True,
            "user_data_dir": str(profile),
            "headless": options.headless,
        }
        if options.executable_path:
            launch["executable_path"] = options.executable_path
        if build := options.backend_options.get("browser"):
            if not isinstance(build, str):
                raise OperationError(
                    "INVALID_INPUT", "Camoufox build selector must be text"
                )
            launch["browser"] = build
        if options.route_intent == "direct":
            launch["firefox_user_prefs"] = {"network.proxy.type": 0}
        if options.proxy:
            server, username, password = proxy_parts(options.proxy)
            launch["proxy"] = {"server": server}
            launch["firefox_user_prefs"] = {
                "network.proxy.failover_direct": False,
                "network.proxy.allow_bypass": False,
                "network.proxy.no_proxies_on": "",
            }
            if username is not None:
                launch["proxy"]["username"] = unquote(username)
            if password is not None:
                launch["proxy"]["password"] = unquote(password)

        owner = AsyncCamoufox(**launch)  # type: ignore[no-untyped-call]
        async with asyncio.timeout(55):
            context = await owner.__aenter__()
        try:
            if not isinstance(context, BrowserContext):
                raise OperationError(
                    "BROWSER_START_FAILED", "Expected a persistent Camoufox profile"
                )
            async with asyncio.timeout(15):
                page = context.pages[0] if context.pages else await context.new_page()
        except BaseException:
            try:
                async with asyncio.timeout(15):
                    await owner.__aexit__(None, None, None)
            except Exception:
                raise OperationError(
                    "BROWSER_CLEANUP_FAILED",
                    "Camoufox startup cleanup could not be verified",
                    details={"cleanup_unverified": True},
                ) from None
            raise
        return CamoufoxHandle(
            BrowserInstance(uuid4().hex, "camoufox", profile=str(profile)),
            page,
            owner=owner,
        )

    async def attach(self, instance: BrowserInstance) -> CamoufoxHandle:
        raise OperationError(
            "CAPABILITY_UNSUPPORTED", "Camoufox starts a fresh operation browser"
        )

    async def borrow(self, tab: object, *, coordination_key: str) -> CamoufoxHandle:
        if not coordination_key or not isinstance(tab, Page):
            raise OperationError(
                "INVALID_INPUT",
                "Borrowing requires a Playwright page and coordination key",
            )
        return CamoufoxHandle(
            BrowserInstance(coordination_key, "camoufox", ownership="borrowed"),
            tab,
        )
