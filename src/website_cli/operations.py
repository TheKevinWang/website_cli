from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from .errors import OperationError, Outcome


@dataclass(frozen=True)
class OperationReceipt:
    id: str
    site: str
    session: str
    operation: str
    state: Literal["started", "completed"]
    outcome: Outcome
    result_available: bool = False


if TYPE_CHECKING:
    from .runtime import OperationContext


@dataclass(frozen=True)
class OperationSpec:
    site: str
    name: str
    effects: Literal["read", "changes_state", "authentication"] = "read"
    requires_browser: bool = False
    resource_needs: frozenset[str] = frozenset()
    orchestrates: bool = False
    lifecycle: Literal["status", "close", "delete", "recover"] | None = None

    def __post_init__(self) -> None:
        if self.requires_browser != ("browser" in self.resource_needs):
            raise ValueError("requires_browser must agree with browser resource need")
        if (self.orchestrates or self.lifecycle) and self.resource_needs:
            raise ValueError("Orchestrators/lifecycle operations cannot allocate resources")

    @property
    def id(self) -> str:
        return f"{self.site}.{self.name}"


class Codec(Protocol):
    def decode(self, value: object) -> object: ...
    def encode(self, value: object) -> object: ...


class IdentityCodec:
    def decode(self, value: object) -> object:
        return value

    def encode(self, value: object) -> object:
        from .output import serialize

        return serialize(value)


@dataclass
class ExecutionHooks:
    before: Callable[["OperationContext"], Awaitable[None]] | None = None
    after: Callable[["OperationContext"], Awaitable[None]] | None = None
    before_dispatch: Callable[[], Awaitable[None]] | None = None


@dataclass
class OperationBinding:
    spec: OperationSpec
    local_call: Callable[["OperationContext", Mapping[str, object]], Awaitable[object]]
    argument_codec: Codec = field(default_factory=IdentityCodec)
    result_codec: Codec = field(default_factory=IdentityCodec)
    error_adapter: Callable[[Exception], OperationError] | None = None
    execution_hooks: ExecutionHooks = field(default_factory=ExecutionHooks)
    stream_call: (
        Callable[["OperationContext", Mapping[str, object]], AsyncIterator[object]] | None
    ) = None
    # Hosted argument transport is distinct from redacted presentation encoding.
    secret_arguments: frozenset[str] = frozenset()
    file_arguments: frozenset[str] = frozenset()
    preserve_local_errors: bool = False
    # Modules may forbid traces for operations that expose sensitive credentials.
    trace_supported: bool = True
