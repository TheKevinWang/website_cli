from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

JsonValue: TypeAlias = "None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]"


@dataclass(frozen=True)
class SnapshotReference:
    handle_id: str
    snapshot_id: str
    frame_id: str
    ref: str


@dataclass(frozen=True)
class BrowserSnapshot:
    text: str
    id: str
    references: tuple[SnapshotReference, ...] = ()


@dataclass(frozen=True)
class BrowserOptions:
    kind: Literal["chrome", "camoufox"] = "chrome"
    headless: bool = True
    profile: str | None = None
    proxy: str | None = field(default=None, repr=False)
    executable_path: str | None = None
    launch_arguments: tuple[str, ...] = ()
    backend_options: Mapping[str, JsonValue] = field(default_factory=dict, repr=False)
    route_intent: Literal["inherit", "direct", "proxy"] = "inherit"


@dataclass(frozen=True)
class TracePrivacyOptions:
    """Opt-in metadata-only trace, omitting page/input/network payloads."""
    metadata_only: bool = True
    secrets: Mapping[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class BrowserBinding:
    backend: str
    kind: str
    profile: str | None
    route_fingerprint: str | None
    account_fingerprint: str | None
    route_verified: bool = False
    inherits_host_route: bool = False
