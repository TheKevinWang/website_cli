import asyncio
import os
import weakref
from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from filelock import FileLock, Timeout
from platformdirs import user_data_dir

from ..errors import OperationError
from ..paths import safe_component
from .models import BrowserInstance, SessionKey

_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def canonical_profile(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def physical_keys(instance: BrowserInstance, *, explicit: str | None = None) -> list[str]:
    keys = []
    if instance.profile:
        keys.append("profile:" + canonical_profile(instance.profile))
    if explicit:
        keys.append("external:" + explicit)
    if instance.pid is not None and instance.start_identity is not None:
        keys.append(f"process:{instance.pid}:{instance.start_identity}")
    if instance.endpoint:
        parsed = urlsplit(instance.endpoint)
        # CDP websocket paths are per-target aliases. Only canonical loopback authority is safe.
        if parsed.hostname in ("127.0.0.1", "localhost", "::1") and parsed.port:
            keys.append(f"endpoint:loopback:{parsed.port}")
    if keys:
        return sorted(set(keys))
    raise OperationError("RESOURCE_IDENTITY_UNVERIFIED", "Browser needs a stable coordination key")


class Coordinator:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or (
            Path(user_data_dir("website-cli-public", appauthor=False)) / "coordination"
        )

    def logical_key(self, key: SessionKey, *, root: Path | None = None) -> str:
        namespace = canonical_profile(root) + "\0" if root is not None else ""
        return "session:" + namespace + key.site + "\0" + key.name

    @asynccontextmanager
    async def hold(self, keys: Iterable[str], *, timeout: float = 120) -> AsyncIterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        loop = asyncio.get_running_loop()
        registry = _locks.setdefault(loop, {})
        async with AsyncExitStack() as stack:
            # This is the acquisition budget. ExecutionRuntime owns any
            # deadline for work performed while the acquired locks are held.
            async with asyncio.timeout(timeout):
                for key in sorted(set(keys)):
                    path = self.root / (safe_component(key) + ".lock")
                    lock = registry.setdefault(str(path.resolve()), asyncio.Lock())
                    await stack.enter_async_context(lock)
                    file_lock = FileLock(path, thread_local=False)
                    while True:
                        try:
                            file_lock.acquire(timeout=0)
                            break
                        except Timeout:
                            await asyncio.sleep(0.02)
                    stack.callback(file_lock.release)
            yield
