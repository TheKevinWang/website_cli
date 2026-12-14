import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from ..errors import OperationError
from ..paths import safe_component
from .models import BrowserInstance, SessionKey


@dataclass
class SessionRecord:
    key: SessionKey
    instance: BrowserInstance | None = None
    settings: dict[str, object] = field(default_factory=dict)
    liveness: str = "unchecked"
    schema_version: int = 1


class SessionStore(Protocol):
    def load(self, key: SessionKey) -> SessionRecord: ...
    def save(self, record: SessionRecord) -> None: ...
    def delete(self, key: SessionKey) -> None: ...


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class JsonSessionStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, key: SessionKey) -> Path:
        return self.root / safe_component(key.site) / (safe_component(key.name) + ".json")

    def load(self, key: SessionKey) -> SessionRecord:
        path = self.path(key)
        if not path.exists():
            return SessionRecord(key)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if set(raw) != {"key", "instance", "settings", "liveness", "schema_version"}:
                raise ValueError("Unknown fields")
            if raw["schema_version"] != 1 or raw["key"] != asdict(key):
                raise ValueError("Invalid version/key")
            return SessionRecord(
                key,
                BrowserInstance(**raw["instance"]) if raw["instance"] else None,
                raw["settings"],
                raw["liveness"],
                raw["schema_version"],
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise OperationError(
                "SESSION_INVALID", "Session record is unreadable or unsupported"
            ) from exc

    def save(self, record: SessionRecord) -> None:
        atomic_json(self.path(record.key), asdict(record))

    def delete(self, key: SessionKey) -> None:
        """Forget a record; callers coordinate browser cleanup and session locking."""
        self.path(key).unlink(missing_ok=True)
