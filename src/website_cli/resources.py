from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

from .accounts import SuppliedAccount
from .errors import OperationError
from .registry import PluginRegistry
from .resource_evidence import ResourceEvidence
from .secrets import SecretValue
from .sessions.models import SessionKey

if TYPE_CHECKING:
    from .runtime import ExecutionRuntime


@dataclass(frozen=True)
class ResourceRequest:
    site: str
    session: SessionKey
    account: SuppliedAccount | None = None
    proxy: SecretValue | None = None
    account_source: str = "supplied"
    proxy_source: str = "supplied"
    needs: frozenset[str] = frozenset()
    operation_timeout: float = 120.0
    lifetime: Literal["operation", "browser"] = "operation"
    operation_id: str | None = None
    step_timeout: float | None = None


@dataclass
class ResourceAssignment:
    account: SuppliedAccount | None = None
    proxy: SecretValue | None = None
    provider: str = "supplied"
    lease_groups: tuple[str, ...] = ()
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Observation:
    id: str
    operation: str
    outcome: str
    error_code: str | None = None
    resource_evidence: ResourceEvidence | None = None


class AccountSource(Protocol):
    async def select_account(self, request: ResourceRequest) -> SuppliedAccount | None: ...


class ProxySource(Protocol):
    async def select_proxy(self, request: ResourceRequest) -> SecretValue | None: ...


class ResourceProvider(Protocol):
    async def acquire(self, request: ResourceRequest) -> ResourceAssignment: ...
    async def report(self, assignment: ResourceAssignment, observation: Observation) -> None: ...
    async def release(self, assignment: ResourceAssignment) -> None: ...


class ProvidedResources:
    def __init__(self, environment: Mapping[str, str]) -> None:
        self.environment = environment

    async def acquire(self, request: ResourceRequest) -> ResourceAssignment:
        if request.account_source != "supplied" or request.proxy_source != "supplied":
            raise OperationError(
                "PROVIDER_UNAVAILABLE", "Selected provider is not installed/configured"
            )
        account = request.account.resolve(self.environment) if request.account else None
        return ResourceAssignment(account, request.proxy)

    async def report(self, assignment: ResourceAssignment, observation: Observation) -> None:
        return None

    async def release(self, assignment: ResourceAssignment) -> None:
        return None


# Provider entry points expose a factory accepting the configured runtime.
providers: PluginRegistry[Callable[["ExecutionRuntime"], ResourceProvider]] = PluginRegistry(
    "website_cli.resource_providers", instantiate=False
)


class RoutedResources:
    def __init__(self, runtime: "ExecutionRuntime") -> None:
        self.runtime = runtime
        self.loaded: dict[str, ResourceProvider] = {
            "supplied": ProvidedResources(runtime.environment)
        }

    @staticmethod
    def _selected_name(request: ResourceRequest) -> str:
        selected = {request.account_source, request.proxy_source} - {"supplied"}
        if len(selected) > 1:
            raise OperationError(
                "PROVIDER_CONFLICT", "Account and proxy must use one coordinated provider"
            )
        return next(iter(selected), "supplied")

    def resolve(self, request: ResourceRequest) -> ResourceProvider:
        """Load the selected provider before deciding where a method executes."""
        name = self._selected_name(request)
        if name not in self.loaded:
            self.loaded[name] = providers.load(name)(self.runtime)
        return self.loaded[name]

    async def acquire(self, request: ResourceRequest) -> ResourceAssignment:
        selected = self.resolve(request)
        assignment = await selected.acquire(request)
        assignment.provider = self._selected_name(request)
        return assignment

    async def report(self, assignment: ResourceAssignment, observation: Observation) -> None:
        await self.loaded[assignment.provider].report(assignment, observation)

    async def release(self, assignment: ResourceAssignment) -> None:
        await self.loaded[assignment.provider].release(assignment)
