from typing import TYPE_CHECKING

from ..registry import PluginRegistry
from .protocol import BrowserBackend

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from ..runtime import ExecutionRuntime, OperationContext
    from .protocol import BrowserHandle

backends: PluginRegistry[BrowserBackend] = PluginRegistry("website_cli.browser_backends")


class DefaultBrowserManager:
    def __init__(self, runtime: "ExecutionRuntime") -> None:
        self.runtime = runtime

    @property
    def debug_capabilities(self) -> frozenset[str]:
        return getattr(self.runtime.get_browser_engine(), "debug_capabilities", frozenset())

    def connect(self, context: "OperationContext") -> "AbstractAsyncContextManager[BrowserHandle]":
        return self.runtime.get_browser_engine().connect(context)
