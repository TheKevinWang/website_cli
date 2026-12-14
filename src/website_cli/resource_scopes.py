"""Explicit local allocation ownership; inherited task context grants no authority."""

import asyncio
from typing import Literal, Protocol

from .errors import OperationError
from .resources import ResourceAssignment, ResourceProvider, ResourceRequest
from .sessions.models import BrowserInstance, SessionKey

ResourceLifetime = Literal["job", "worker", "session"]


class ResourceOwner(Protocol):
    id: str

    async def adopt(self, scope: "ResourceScope") -> None: ...
    async def close(self, scope: "ResourceScope") -> None: ...


class ResourceScope:
    def __init__(
        self,
        assignment: ResourceAssignment,
        provider: ResourceProvider,
        site: str,
        session: SessionKey | None,
        lifetime: ResourceLifetime,
        owner: ResourceOwner,
    ) -> None:
        if lifetime not in {"job", "worker", "session"} or (
            session is not None and session.site != site
        ):
            raise OperationError("INVALID_INPUT", "Invalid resource scope")
        self.assignment = assignment
        self.provider = provider
        self.site = site
        self.session = session
        self.lifetime = lifetime
        self.owner = owner
        self._task = asyncio.current_task()
        self._relinquished_tasks: set[asyncio.Task[object] | None] = set()
        self._handoff_ready = asyncio.Event()
        self._handoff_ready.set()
        self._account = assignment.account
        self._proxy = assignment.proxy
        self._consumers: dict[str, BrowserInstance] = {}
        self._lock = asyncio.Lock()
        self.closed = False
        self.unresolved = False
        self.transferred = False

    @property
    def consumers(self) -> tuple[BrowserInstance, ...]:
        return tuple(self._consumers.values())

    def require_owner(self) -> None:
        if self._task is not asyncio.current_task():
            raise OperationError("RESOURCE_SCOPE_OWNERSHIP", "Scope belongs to another task")
        if self.closed or self.unresolved:
            raise OperationError("RESOURCE_SCOPE_UNAVAILABLE", "Resource scope is unavailable")
        if self.assignment.account != self._account or self.assignment.proxy != self._proxy:
            raise OperationError("REBIND_REQUIRED", "Bound account or route changed")

    def validate(self, request: ResourceRequest) -> None:
        self.require_owner()
        if request.site != self.site or (self.session and request.session != self.session):
            raise OperationError("RESOURCE_SCOPE_CONFLICT", "Resource scope changes site/session")
        if self._account is not None and request.account != self._account:
            raise OperationError("RESOURCE_SCOPE_CONFLICT", "Resource scope changes account")
        if request.proxy is not None and request.proxy != self._proxy:
            raise OperationError("RESOURCE_SCOPE_CONFLICT", "Resource scope changes route")
        if request.account_source != "supplied" or request.proxy_source != "supplied":
            raise OperationError(
                "RESOURCE_SCOPE_UNSUPPORTED", "Local scopes require supplied resource sources"
            )

    async def bind(self, instance: BrowserInstance) -> None:
        self.require_owner()
        old = self._consumers.get(instance.id)
        if old is not None and old != instance:
            raise OperationError("REBIND_REQUIRED", "Browser binding changed")
        self._consumers[instance.id] = instance

    async def unbind(self, instance: BrowserInstance) -> None:
        """Owner acknowledges verified stop or release of its borrowed consumer."""
        self.require_owner()
        if self._consumers.get(instance.id) != instance:
            raise OperationError("OWNERSHIP_UNVERIFIED", "Browser binding is unverified")
        del self._consumers[instance.id]

    async def transfer_to(self, owner: ResourceOwner) -> None:
        self.require_owner()
        async with self._lock:
            self._handoff_ready.clear()
            try:
                await owner.adopt(self)
            except BaseException:
                # Adoption may have partially succeeded; retain the allocation.
                self.unresolved = True
                self._handoff_ready.set()
                raise
            self.owner = owner
            self._relinquished_tasks.add(self._task)
            self._task = None
            self.transferred = True
            self._handoff_ready.set()

    async def claim(self, owner: ResourceOwner) -> None:
        """Explicitly accept a confirmed handoff in the continuing owner's task."""
        await self._handoff_ready.wait()
        async with self._lock:
            task = asyncio.current_task()
            if (
                not self.transferred
                or owner is not self.owner
                or self.closed
                or self.unresolved
                or self._task not in (None, task)
            ):
                raise OperationError("RESOURCE_SCOPE_OWNERSHIP", "Scope handoff is unverified")
            self._task = task
            self._relinquished_tasks.discard(task)

    async def aclose(self, *, owner: ResourceOwner | None = None) -> None:
        if self.closed:
            return
        if owner is not None:
            await self.claim(owner)
        elif asyncio.current_task() in self._relinquished_tasks:
            # A previous job/worker finalizer cannot close the continuing owner.
            return
        self.require_owner()
        async with self._lock:
            if self.closed:
                return
            await self.owner.close(self)
            if self._consumers:
                raise OperationError(
                    "RESOURCE_IN_USE", "Continuing browsers still use this allocation"
                )
            try:
                await self.provider.release(self.assignment)
            except BaseException:
                self.unresolved = True
                raise
            self.closed = True
