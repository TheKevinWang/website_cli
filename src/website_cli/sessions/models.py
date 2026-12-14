from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class SessionKey:
    site: str
    name: str = "default"

    def __post_init__(self) -> None:
        if not self.site or not self.name:
            raise ValueError("Session requires a site and name")


@dataclass(frozen=True)
class BrowserInstance:
    id: str
    kind: str
    pid: int | None = None
    start_identity: str | None = None
    endpoint: str | None = None
    profile: str | None = None
    ownership: Literal["managed", "external", "borrowed", "temporary_work_tab"] = "managed"
