import asyncio

import pytest

from website_cli import OperationError
from website_cli.browser.scopes import browser_scope, publish_browser
from website_cli.sessions.coordination import Coordinator
from website_cli.sessions.models import BrowserInstance


async def test_late_publication_joins_existing_scope_and_rejects_inherited_task(tmp_path):
    coordinator = Coordinator(tmp_path / "locks")
    instance = BrowserInstance("new", "chrome", endpoint="http://localhost:9001")
    async with browser_scope(coordinator, ["profile:fixture"]) as scope:
        await publish_browser(instance)
        assert scope.keys == {"profile:fixture", "endpoint:loopback:9001"}
        async with browser_scope(coordinator, ["profile:fixture"]) as nested:
            assert nested is scope
        with pytest.raises(OperationError) as caught:
            await asyncio.create_task(publish_browser(instance))
        assert caught.value.code == "NESTED_TASK_OWNERSHIP"
    async with browser_scope(coordinator, ["profile:fixture"]):
        pass
