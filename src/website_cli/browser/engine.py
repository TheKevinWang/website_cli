"""Shared browser lifecycle with module-owned persistence and launch policy."""

import asyncio
import shutil
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from ..config import Settings, resolve_settings
from ..errors import OperationError
from ..processes import ProcessIdentity, is_process_absent, stop_process
from ..sessions.browser_repository import BrowserSessionRepository
from ..sessions.coordination import Coordinator, canonical_profile, physical_keys
from ..sessions.models import BrowserInstance, SessionKey
from ..sessions.store import SessionRecord
from .models import BrowserBinding, BrowserOptions
from .protocol import BrowserBackend, BrowserHandle
from .scopes import BrowserPhysicalScope, browser_scope

if TYPE_CHECKING:
    from ..resource_scopes import ResourceScope
    from ..runtime import ExecutionRuntime, OperationContext


def checked_owned_profile(profile: Path, root: Path, *, allow_root: bool = False) -> Path:
    candidate, owned = profile.resolve(), root.resolve()
    if not candidate.is_relative_to(owned) or (candidate == owned and not allow_root):
        raise OperationError("OWNERSHIP_UNVERIFIED", "Profile is outside the owned subtree")
    return candidate


async def purge_profile(profile: Path, root: Path, *, allow_root: bool = False) -> None:
    candidate = checked_owned_profile(profile, root, allow_root=allow_root)
    try:
        await asyncio.to_thread(shutil.rmtree, candidate)
    except FileNotFoundError:
        pass


@dataclass(frozen=True)
class BrowserSessionPolicy:
    options: BrowserOptions
    lifetime: Literal["operation", "worker", "session"] = "session"
    open_if_missing: bool = True
    purge_owned_profile_on_close: bool = False
    backend: str = "zendriver"
    timeout: float = 120
    coordination_keys: tuple[str, ...] = ()


class BrowserPolicyProvider(Protocol):
    async def for_operation(
        self, context: "OperationContext", record: SessionRecord
    ) -> BrowserSessionPolicy: ...
    async def for_session(self, key: SessionKey, record: SessionRecord) -> BrowserSessionPolicy: ...


class BrowserSessionEngine(Protocol):
    def connect(
        self, context: "OperationContext"
    ) -> AbstractAsyncContextManager[BrowserHandle]: ...
    async def status(self, key: SessionKey) -> SessionRecord: ...
    async def close(
        self, key: SessionKey, *, purge_owned_profile: bool | None = None
    ) -> SessionRecord: ...
    async def delete(self, key: SessionKey) -> None: ...
    async def recover(self, key: SessionKey) -> SessionRecord: ...


class SessionLifecycle(Protocol):
    async def control(self, action: str, key: SessionKey) -> object: ...


class DefaultBrowserPolicyProvider:
    def __init__(self, runtime: "ExecutionRuntime") -> None:
        self.runtime = runtime

    async def for_session(self, key: SessionKey, record: SessionRecord) -> BrowserSessionPolicy:
        settings = resolve_settings(
            self.runtime.configuration,
            key.site,
            explicit=self.runtime.explicit_settings,
            environment=self.runtime.environment,
            session={k: v for k, v in record.settings.items() if k in Settings.model_fields},
        )
        return BrowserSessionPolicy(
            BrowserOptions(
                kind=settings.browser_kind,
                headless=settings.headless,
                proxy=None if settings.route_intent == "direct" else settings.proxy,
                route_intent=settings.route_intent,
            ),
            backend=settings.browser_backend,
            timeout=settings.timeout,
        )

    async def for_operation(
        self, context: "OperationContext", record: SessionRecord
    ) -> BrowserSessionPolicy:
        policy = await self.for_session(context.session, record)
        proxy = context.assignment.proxy
        finite_lease = context.assignment.provider == "spinneret"
        if finite_lease and record.instance is not None:
            raise OperationError("REBIND_REQUIRED", "Close the saved browser before using a lease")
        return replace(
            policy,
            lifetime="operation" if finite_lease else policy.lifetime,
            options=replace(policy.options, proxy=proxy.value if proxy else policy.options.proxy),
        )


class DefaultSessionLifecycle:
    def __init__(self, runtime: "ExecutionRuntime") -> None:
        self.runtime = runtime

    async def control(self, action: str, key: SessionKey) -> object:
        engine = self.runtime.get_browser_engine()
        if action == "status":
            return await engine.status(key)
        if action == "close":
            return await engine.close(key)
        if action == "delete":
            delete = getattr(engine, "delete", None)
            if not callable(delete):
                raise OperationError(
                    "SESSION_DELETE_UNSUPPORTED", "Selected browser engine cannot delete sessions"
                )
            return await delete(key)
        if action == "recover":
            return await engine.recover(key)
        raise OperationError("INVALID_INPUT", "Unknown session control action")


def _clear_binding(record: SessionRecord) -> None:
    """Forget only the fields belonging to the previous browser process."""
    record.instance = None
    for name in (
        "browser_binding",
        "browser_backend",
        "browser_kind",
        "route_fingerprint",
        "account_fingerprint",
    ):
        record.settings.pop(name, None)


async def owned_process_exited(instance: BrowserInstance) -> bool:
    # A lost transport or invalid receipt alone cannot establish absence.
    return (
        instance.ownership == "managed"
        and instance.pid is not None
        and isinstance(instance.start_identity, str)
        and instance.start_identity.startswith(("win32-filetime:", "linux-boot:"))
        and await asyncio.to_thread(is_process_absent, instance.pid)
    )


class DefaultBrowserSessionEngine:
    debug_capabilities = frozenset({"cdp", "keep_open"})

    def __init__(
        self,
        repository: BrowserSessionRepository,
        policy_provider: BrowserPolicyProvider,
        backend_resolver: Callable[[str], BrowserBackend],
        coordinator: Coordinator,
        session_scope: Callable[[SessionKey], AbstractAsyncContextManager[None]],
        *,
        idle_check: Callable[[SessionKey], None] | None = None,
    ) -> None:
        self.repository = repository
        self.policy_provider = policy_provider
        self.backend_resolver = backend_resolver
        self.coordinator = coordinator
        self.session_scope = session_scope
        self.idle_check = idle_check
        self._bindings: dict[str, ResourceScope] = {}

    def backend_for(self, record: SessionRecord, policy: BrowserSessionPolicy) -> BrowserBackend:
        return self.backend_resolver(policy.backend)

    @asynccontextmanager
    async def reserve(
        self, context: "OperationContext"
    ) -> AsyncIterator[tuple[SessionRecord, BrowserSessionPolicy, BrowserPhysicalScope]]:
        """Reserve a module's deferred connection without opening a login browser.

        Login mode and mailbox preparation can be module policy evaluated inside
        the operation. Its later save calls publish_browser before publication.
        """
        record = await self.repository.load(context.session)
        if record.instance is None and (
            "browser_binding" in record.settings or record.liveness in {"stopped", "detached"}
        ):
            # Older operation-owned sessions kept live settings after shutdown.
            _clear_binding(record)
        policy = await self.policy_provider.for_operation(context, record)
        debug = context.browser_debug
        if debug.cdp is not None:
            if (
                policy.options.kind != "chrome" or policy.options.proxy is not None
                or policy.options.route_intent != "inherit"
            ):
                raise OperationError(
                    "CAPABILITY_UNSUPPORTED", "CDP requires Chrome with its existing browser route"
                )
            if record.instance is not None and record.instance.endpoint != debug.cdp:
                raise OperationError(
                    "REBIND_REQUIRED", "CDP would replace a saved browser; use another session"
                )
            if record.instance is None:
                record.instance = BrowserInstance(
                    "cdp-" + sha256(debug.cdp.encode()).hexdigest(), "chrome",
                    endpoint=debug.cdp, ownership="external",
                )
            # Reattaching the recorded owned browser preserves its receipt and
            # explicit close authority; CDP itself never closes it at run exit.
            policy = replace(policy, lifetime="session")
        if debug.keep_open:
            policy = replace(policy, lifetime="session")
        profile = policy.options.profile or (
            record.instance.profile
            if record.instance and record.instance.profile
            else str(self.repository.owned_profile_root(context.session))
        )
        allocation = context.resource_scope
        if record.instance is not None:
            bound = self._bindings.get(record.instance.id)
            if bound is not None and bound is not allocation:
                raise OperationError("RESOURCE_SCOPE_CONFLICT", "Browser has another route owner")
        if policy.lifetime == "worker" and (allocation is None or allocation.lifetime != "worker"):
            raise OperationError("RESOURCE_SCOPE_REQUIRED", "Worker browser needs a worker owner")
        if (
            policy.lifetime == "session"
            and context.assignment.lease_groups
            and (
                allocation is None
                or (allocation.lifetime != "session" and not allocation.transferred)
            )
        ):
            raise OperationError(
                "RESOURCE_SCOPE_REQUIRED", "Retained browser needs a continuing owner"
            )

        async def published(instance: BrowserInstance) -> None:
            if allocation is not None:
                await allocation.bind(instance)
                self._bindings[instance.id] = allocation

        keys = policy.coordination_keys or tuple(
            physical_keys(record.instance)
            if record.instance
            else ["profile:" + canonical_profile(profile)]
        )
        async with browser_scope(
            self.coordinator, keys, timeout=policy.timeout, on_publish=published
        ) as physical:
            try:
                yield (
                    record,
                    replace(policy, options=replace(policy.options, profile=profile)),
                    physical,
                )
            except BaseException as error:
                # Deferred module launches can translate backend errors into their
                # own exception type. The shared reservation retains the same
                # cleanup boundary before an operation can release its route.
                details = getattr(error, "details", None)
                if context.resource_cleanup_failed and isinstance(error, OperationError):
                    # Propagate uncertainty to caller-managed reservations too.
                    error.details = {
                        **(details if isinstance(details, dict) else {}),
                        "cleanup_unverified": True,
                    }
                if isinstance(details, dict) and details.get("cleanup_unverified") is True:
                    context.resource_cleanup_failed = True
                    if allocation is not None:
                        allocation.unresolved = True
                raise

    @asynccontextmanager
    async def connect(self, context: "OperationContext") -> AsyncIterator[BrowserHandle]:
        async with self.reserve(context) as (record, policy, physical):
            options = policy.options
            backend = self.backend_for(record, policy)
            supported: frozenset[str] = getattr(backend, "debug_capabilities", frozenset())
            if context.browser_debug.capabilities - supported:
                raise OperationError(
                    "CAPABILITY_UNSUPPORTED", "Selected backend does not support browser debugging"
                )
            if options.kind not in backend.kinds:
                raise OperationError(
                    "BROWSER_KIND_UNSUPPORTED", "Backend does not support browser kind"
                )
            if getattr(backend, "operation_owned", False):
                policy = replace(policy, lifetime="operation")
            scope = context.resource_scope
            if policy.lifetime == "worker" and (scope is None or scope.lifetime != "worker"):
                raise OperationError(
                    "RESOURCE_SCOPE_REQUIRED", "Worker browser needs a worker owner"
                )
            if (
                policy.lifetime == "session"
                and context.assignment.lease_groups
                and (scope is None or (scope.lifetime != "session" and not scope.transferred))
            ):
                raise OperationError(
                    "RESOURCE_SCOPE_REQUIRED",
                    "Retained browser needs a continuing allocation owner",
                )
            keys = physical.keys
            if options.route_intent == "direct" and options.proxy is not None:
                raise OperationError("INVALID_INPUT", "A direct browser cannot use a proxy")
            if options.route_intent == "proxy" and not options.proxy:
                raise OperationError("INVALID_INPUT", "Proxy route intent requires an endpoint")
            fingerprint = sha256(options.proxy.encode()).hexdigest() if options.proxy else None
            account = context.assignment.account
            account_fingerprint = (
                sha256((account.site + "\0" + account.key).encode()).hexdigest()
                if account
                else None
            )
            opened = record.instance is None
            route_verified = options.route_intent == "direct" or bool(options.proxy)
            inherits_host_route = options.route_intent == "inherit" and options.proxy is None
            published = False
            if record.instance:
                saved = record.settings.get("browser_binding")
                saved_backend = record.settings.get("browser_backend", policy.backend)
                if isinstance(saved, dict):
                    saved_backend = saved.get("backend", saved_backend)
                actual_profile = record.instance.profile
                if (
                    record.instance.kind != options.kind
                    or saved_backend != policy.backend
                    or (
                        actual_profile
                        and options.profile
                        and canonical_profile(actual_profile) != canonical_profile(options.profile)
                    )
                ):
                    raise OperationError(
                        "REBIND_REQUIRED", "Saved browser identity differs from requested binding"
                    )
                bound_scope = self._bindings.get(record.instance.id)
                if bound_scope is not None and bound_scope is not scope:
                    raise OperationError(
                        "RESOURCE_SCOPE_CONFLICT", "Browser has another route owner"
                    )
                if account_fingerprint and record.settings.get("account_fingerprint") not in (
                    None,
                    account_fingerprint,
                ):
                    raise OperationError(
                        "REBIND_REQUIRED", "Changing browser account requires rebind"
                    )
                saved_route = record.settings.get("route_fingerprint")
                route_verified = (
                    isinstance(saved, dict)
                    and saved.get("route_verified") is True
                    and saved.get("route_fingerprint") == saved_route
                )
                inherits_host_route = (
                    isinstance(saved, dict)
                    and saved.get("inherits_host_route") is True
                    and saved.get("route_verified") is False
                    and saved.get("route_fingerprint") is None
                    and saved_route is None
                )
                if options.proxy is not None and (
                    fingerprint != saved_route or not route_verified
                ):
                    raise OperationError(
                        "REBIND_REQUIRED", "Changing browser route requires rebind"
                    )
                if options.route_intent == "direct" and (
                    saved_route is not None or not route_verified
                ):
                    raise OperationError(
                        "REBIND_REQUIRED", "Direct routing requires a deliberate rebind"
                    )
                handle = await backend.attach(record.instance)
            else:
                if not policy.open_if_missing:
                    raise OperationError("NO_BROWSER_SESSION", "No saved browser session")
                try:
                    handle = await backend.open(options)
                except OperationError as error:
                    if (
                        isinstance(error.details, dict)
                        and error.details.get("cleanup_unverified") is True
                    ):
                        context.resource_cleanup_failed = True
                        if scope is not None:
                            scope.unresolved = True
                    raise
            try:
                if record.instance and handle.instance.id != record.instance.id:
                    raise OperationError(
                        "BROWSER_IDENTITY_MISMATCH", "Backend attached to another browser"
                    )
                if handle.instance.kind != options.kind:
                    raise OperationError(
                        "BROWSER_IDENTITY_MISMATCH", "Backend returned a different browser kind"
                    )
                if context.browser_debug.keep_open and not handle.instance.endpoint:
                    raise OperationError(
                        "CAPABILITY_UNSUPPORTED", "Kept browser needs a reconnectable endpoint"
                    )
                extra_keys = set(physical_keys(handle.instance)) - set(keys)
                if extra_keys:
                    await physical.acquire(extra_keys)
                if opened:
                    _clear_binding(record)
                record.instance = handle.instance
                record.settings.update(
                    browser_backend=policy.backend, browser_kind=handle.instance.kind
                )
                route = (
                    fingerprint
                    if opened or options.proxy
                    else record.settings.get("route_fingerprint")
                )
                account_binding = account_fingerprint or record.settings.get("account_fingerprint")
                record.settings["browser_binding"] = asdict(
                    BrowserBinding(
                        policy.backend,
                        handle.instance.kind,
                        canonical_profile(handle.instance.profile)
                        if handle.instance.profile
                        else None,
                        route if isinstance(route, str) else None,
                        account_binding if isinstance(account_binding, str) else None,
                        route_verified,
                        inherits_host_route=inherits_host_route,
                    )
                )
                if fingerprint:
                    record.settings["route_fingerprint"] = fingerprint
                if account_fingerprint:
                    record.settings["account_fingerprint"] = account_fingerprint
                record.liveness = "reachable" if await handle.probe() else "unreachable"
                # Save a verified locator before publication, including on later cancellation.
                await self.repository.save(record)
                if scope:
                    await scope.bind(handle.instance)
                    self._bindings[handle.instance.id] = scope
                published = True
                try:
                    yield handle
                finally:
                    if policy.lifetime == "operation":
                        try:
                            stopped = await self._stop(handle)
                        except BaseException:
                            context.resource_cleanup_failed = True
                            record.liveness = "unknown"
                            await self.repository.save(record)
                            raise
                        _clear_binding(record)
                        record.liveness = "stopped" if stopped else "detached"
                        await self.repository.save(record)
                        await self._unbind(handle.instance.id)
                    elif handle.instance.ownership in {
                        "borrowed",
                        "external",
                        "temporary_work_tab",
                    }:
                        await self._unbind(handle.instance.id)
            finally:
                primary = sys.exception()
                cleanup_error: BaseException | None = None
                try:
                    if opened and not published:
                        stopped = await self._stop(handle)
                        _clear_binding(record)
                        record.liveness = "stopped" if stopped else "detached"
                        await self.repository.save(record)
                except BaseException as exc:
                    cleanup_error = exc
                    context.resource_cleanup_failed = True
                try:
                    await handle.detach()
                    if published and context.browser_debug.keep_open:
                        try:
                            context.diagnostics(
                                f"Browser kept open: session={context.session.site}/"
                                f"{context.session.name} kind={handle.instance.kind} "
                                f"endpoint={handle.instance.endpoint}"
                            )
                        except Exception:
                            pass  # Diagnostics must preserve the original operation outcome.
                except BaseException as exc:
                    cleanup_error = cleanup_error or exc
                    context.resource_cleanup_failed = True
                if primary is None and cleanup_error is not None:
                    raise cleanup_error

    async def _unbind(self, instance_id: str) -> None:
        scope = self._bindings.get(instance_id)
        if scope:
            for instance in scope.consumers:
                if instance.id == instance_id:
                    await scope.unbind(instance)
            del self._bindings[instance_id]

    @staticmethod
    async def _stop(handle: BrowserHandle) -> bool:
        if handle.instance.ownership != "managed":
            return False
        if not await handle.stop_owned():
            raise OperationError(
                "BROWSER_STOP_UNVERIFIED", "Owned browser shutdown could not be verified",
                outcome="unknown",
            )
        return True

    async def status(self, key: SessionKey) -> SessionRecord:
        async with self.session_scope(key):
            record = await self.repository.load(key)
            if record.instance and await owned_process_exited(record.instance):
                return replace(record, liveness="stopped")
            return record

    async def recover(self, key: SessionKey) -> SessionRecord:
        raise OperationError(
            "RECOVERY_UNSUPPORTED", "Supplied browser recovery needs its site adapter"
        )

    async def stop_recorded(self, key: SessionKey) -> SessionRecord:
        """Explicit adapter fallback when transport is unreachable; force adds no authority."""
        async with self.session_scope(key):
            record = await self.repository.load(key)
            instance = record.instance
            if instance is None:
                return record
            bound = self._bindings.get(instance.id)
            if bound is not None:
                bound.require_owner()
            if instance.ownership != "managed" or instance.pid is None:
                raise OperationError("OWNERSHIP_UNVERIFIED", "No owned browser actor is recorded")
            async with browser_scope(self.coordinator, physical_keys(instance)):
                if not is_process_absent(instance.pid):
                    try:
                        receipt = ProcessIdentity(
                            instance.id, instance.pid, instance.start_identity or ""
                        )
                    except ValueError as error:
                        raise OperationError(
                            "OWNERSHIP_UNVERIFIED", "Saved actor receipt is unavailable"
                        ) from error
                    await asyncio.to_thread(stop_process, receipt)
                _clear_binding(record)
                record.liveness = "stopped"
                await self.repository.save(record)
                await self._unbind(instance.id)
                return record

    async def close(
        self, key: SessionKey, *, purge_owned_profile: bool | None = None
    ) -> SessionRecord:
        return await self._end_session(key, purge_owned_profile=purge_owned_profile)

    async def delete(self, key: SessionKey) -> None:
        """Close/detach before forgetting the record, retaining browser profiles."""
        await self._end_session(key, purge_owned_profile=False, delete_record=True)

    async def _end_session(
        self, key: SessionKey, *, purge_owned_profile: bool | None, delete_record: bool = False
    ) -> SessionRecord:
        if self.idle_check is not None:
            self.idle_check(key)
        async with self.session_scope(key):
            remove = getattr(self.repository, "delete", None)
            if delete_record and (
                not callable(remove) or not getattr(self.repository, "supports_delete", True)
            ):
                raise OperationError(
                    "SESSION_DELETE_UNSUPPORTED", "Session repository cannot delete records"
                )
            record = await self.repository.load(key)
            instance = record.instance
            if instance is None:
                if delete_record and remove is not None:
                    await remove(key)
                elif "browser_binding" in record.settings:
                    _clear_binding(record)
                    await self.repository.save(record)
                return record
            bound = self._bindings.get(instance.id)
            if bound is not None:
                bound.require_owner()
            policy = await self.policy_provider.for_session(key, record)
            purge = (
                policy.purge_owned_profile_on_close
                if purge_owned_profile is None
                else purge_owned_profile
            )
            async with browser_scope(
                self.coordinator, physical_keys(instance), timeout=policy.timeout
            ):
                profile = None
                if purge:
                    from pathlib import Path

                    root = self.repository.owned_profile_root(key)
                    if instance.ownership != "managed" or instance.profile is None:
                        raise OperationError(
                            "OWNERSHIP_UNVERIFIED", "Profile is outside owned root"
                        )
                    profile = checked_owned_profile(Path(instance.profile), root, allow_root=True)
                stopped = await owned_process_exited(instance)
                if not stopped:
                    backend = self.backend_for(record, policy)
                    handle = await backend.attach(instance)
                    try:
                        stopped = await self._stop(handle)
                    except BaseException:
                        record.liveness = "unknown"
                        await self.repository.save(record)
                        raise
                    finally:
                        primary = sys.exception()
                        try:
                            await handle.detach()
                        except BaseException:
                            if primary is None:
                                raise
                if purge and profile is not None:
                    await purge_profile(
                        profile, self.repository.owned_profile_root(key), allow_root=True
                    )
                _clear_binding(record)
                record.liveness = "stopped" if stopped else "detached"
                await self.repository.save(record)
                await self._unbind(instance.id)
                if delete_record and remove is not None:
                    await remove(key)
                return record
