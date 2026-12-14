from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ..sessions.models import BrowserInstance
from .models import (
    BrowserOptions,
    BrowserSnapshot,
    JsonValue,
    SnapshotReference,
    TracePrivacyOptions,
)

if TYPE_CHECKING:
    from ..runtime import OperationContext


class BrowserHandle(Protocol):
    instance: BrowserInstance
    capabilities: frozenset[str]

    async def navigate(self, url: str) -> None: ...
    async def snapshot(self) -> BrowserSnapshot: ...
    async def click(self, reference: SnapshotReference) -> None: ...
    async def fill(self, reference: SnapshotReference, value: str) -> None: ...
    async def upload(self, reference: SnapshotReference, paths: list[Path]) -> None: ...
    async def evaluate_json(self, expression: str, *, world: str = "isolated") -> JsonValue: ...
    def work_tab(
        self, url: str = "about:blank"
    ) -> AbstractAsyncContextManager["BrowserHandle"]: ...
    async def detach(self) -> None: ...
    async def stop_owned(self) -> bool: ...
    async def probe(self) -> bool: ...


class BrowserBackend(Protocol):
    kinds: frozenset[str]

    async def open(self, options: BrowserOptions) -> BrowserHandle: ...
    async def attach(self, instance: BrowserInstance) -> BrowserHandle: ...
    async def borrow(self, tab: object, *, coordination_key: str) -> BrowserHandle: ...


class BrowserSessionManager(Protocol):
    def connect(
        self, context: "OperationContext"
    ) -> AbstractAsyncContextManager[BrowserHandle]: ...


class TraceBrowserHandle(Protocol):
    def with_trace(
        self, requested_path: str, *, output_dir: Path
    ) -> AbstractAsyncContextManager[None]: ...


class RedactedTraceBrowserHandle(Protocol):
    def with_redacted_trace(
        self, requested_path: str, *, output_dir: Path, privacy: TracePrivacyOptions
    ) -> AbstractAsyncContextManager[None]: ...


class KeyboardBrowserHandle(Protocol):
    async def press_key(self, key: str) -> None: ...
    async def key_down(self, key: str) -> None: ...
    async def key_up(self, key: str) -> None: ...
