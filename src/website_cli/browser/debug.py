"""Per-run browser debugging policy, without browser/controller ownership."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..errors import OperationError


@dataclass(frozen=True)
class BrowserDebugPolicy:
    cdp: str | None = None
    keep_open: bool = False

    def __post_init__(self) -> None:
        if self.cdp is None:
            return
        try:
            parsed = urlsplit(self.cdp)
            valid = (
                parsed.scheme in {"http", "https", "ws", "wss"}
                and parsed.hostname and not parsed.username and not parsed.password
                and not parsed.fragment and not any(c.isspace() for c in self.cdp)
            )
            # Accessing port also rejects malformed/out-of-range ports.
            _ = parsed.port
        except ValueError:
            valid = False
        if not valid:
            raise OperationError("INVALID_INPUT", "CDP requires an HTTP(S) or WS(S) endpoint")

    @property
    def capabilities(self) -> frozenset[str]:
        return frozenset(
            name for name, enabled in (("cdp", self.cdp is not None), ("keep_open", self.keep_open))
            if enabled
        )


_debug: ContextVar[BrowserDebugPolicy | None] = ContextVar(
    "website_cli_browser_debug", default=None,
)


def current_browser_debug() -> BrowserDebugPolicy:
    return _debug.get() or BrowserDebugPolicy()


@contextmanager
def browser_debug_scope(policy: BrowserDebugPolicy) -> Iterator[None]:
    """Native CLI runtimes and work-tab helpers inherit policy, never ownership."""
    token = _debug.set(policy)
    try:
        yield
    finally:
        _debug.reset(token)
