"""Async view over the single authoritative session store."""

from pathlib import Path
from typing import Protocol

from ..errors import OperationError
from ..paths import safe_component
from .models import SessionKey
from .store import SessionRecord, SessionStore


class BrowserSessionRepository(Protocol):
    async def load(self, key: SessionKey) -> SessionRecord: ...
    async def save(self, record: SessionRecord) -> None: ...
    async def delete(self, key: SessionKey) -> None: ...
    def owned_profile_root(self, key: SessionKey) -> Path: ...


class StoreBrowserSessionRepository:
    def __init__(self, store: SessionStore, root: Path) -> None:
        self.store = store
        self.root = root

    async def load(self, key: SessionKey) -> SessionRecord:
        return self.store.load(key)

    async def save(self, record: SessionRecord) -> None:
        self.store.save(record)

    @property
    def supports_delete(self) -> bool:
        return callable(getattr(self.store, "delete", None))

    async def delete(self, key: SessionKey) -> None:
        if not self.supports_delete:
            raise OperationError(
                "SESSION_DELETE_UNSUPPORTED", "Session store cannot delete records"
            )
        self.store.delete(key)

    def owned_profile_root(self, key: SessionKey) -> Path:
        # Chrome contains nested profile files with their own Windows path limits.
        # A single 128-bit component keeps them short while separating site/session pairs.
        identity = safe_component(key.site + "\0" + key.name)[:32]
        return self.root / "profiles" / identity
