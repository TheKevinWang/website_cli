"""Compatibility entry points for the runtime's selected lifecycle engine."""

from typing import TYPE_CHECKING

from ..sessions.models import SessionKey
from ..sessions.store import SessionRecord

if TYPE_CHECKING:
    from ..runtime import ExecutionRuntime


async def status(runtime: "ExecutionRuntime", key: SessionKey) -> SessionRecord:
    return await runtime.get_browser_engine().status(key)


async def close_session(
    runtime: "ExecutionRuntime", key: SessionKey, *, purge_owned_profile: bool = False
) -> SessionRecord:
    runtime.require_idle_browser(key)
    return await runtime.get_browser_engine().close(key, purge_owned_profile=purge_owned_profile)


async def delete_session(runtime: "ExecutionRuntime", key: SessionKey) -> None:
    await runtime.session_control("delete", key)
