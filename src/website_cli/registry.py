from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from importlib import metadata
from typing import TYPE_CHECKING, Any, Generic, TypeVar

import click
import typer

from .errors import OperationError
from .operations import OperationBinding

if TYPE_CHECKING:
    from .browser.models import BrowserOptions
    from .browser.protocol import BrowserHandle
    from .runtime import ExecutionRuntime
    from .sessions.models import SessionKey


@dataclass
class SiteDefinition:
    site: str
    client_factory: Callable[..., object]
    register_cli: Callable[[], typer.Typer | click.Command]
    prepare_account: Callable[..., Awaitable[object]] | None = None
    serializers: Mapping[str, Callable[[object], object]] = field(default_factory=dict)
    operations: Mapping[str, OperationBinding] = field(default_factory=dict)
    host_browser_factory: (
        Callable[["ExecutionRuntime", "SessionKey", "BrowserOptions"], Awaitable["BrowserHandle"]]
        | None
    ) = None
    host_close_result: Callable[[str, bool], object] | None = None
    # Opaque native parsers keep their original argv until the adapter opts in
    # to shared debug parsing and forwards the runtime policy to its components.
    cli_debug_options: bool = False


T = TypeVar("T")


class PluginRegistry(Generic[T]):
    def __init__(self, group: str, *, instantiate: bool = True) -> None:
        self.group = group
        self.instantiate = instantiate
        self._loaded: dict[str, T] = {}

    def entries(self) -> dict[str, metadata.EntryPoint]:
        result: dict[str, metadata.EntryPoint] = {}
        for entry in metadata.entry_points(group=self.group):
            if entry.name in result:
                raise OperationError("MODULE_CONFLICT", f"Duplicate installed plugin: {entry.name}")
            result[entry.name] = entry
        return result

    def names(self) -> list[str]:
        return sorted(self.entries())

    def load(self, name: str) -> T:
        if name not in self._loaded:
            entry = self.entries().get(name)
            if entry is None:
                raise OperationError("MODULE_UNAVAILABLE", f"Plugin is not installed: {name}")
            loaded: Any = entry.load()
            self._loaded[name] = loaded() if callable(loaded) and self.instantiate else loaded
        return self._loaded[name]


sites: PluginRegistry[SiteDefinition] = PluginRegistry("website_cli.sites")
