import asyncio
import os
import re
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TypeVar, cast

from .accounts import SuppliedAccount
from .artifacts import ArtifactPolicy, ArtifactWriter, TraceFactory, summary_value
from .browser.debug import BrowserDebugPolicy, browser_debug_scope, current_browser_debug
from .config import Configuration, Settings, resolve_settings
from .errors import OperationError, Outcome
from .jobs import DefaultJobRunner, JobBatchResult, JobBatchState, JobRunner, WorkerContext
from .operations import ExecutionHooks, OperationBinding, OperationReceipt, OperationSpec
from .paths import data_dir
from .resource_evidence import ResourceEvidence
from .resource_scopes import ResourceScope
from .resources import (
    Observation,
    ResourceAssignment,
    ResourceProvider,
    ResourceRequest,
    RoutedResources,
)
from .run_logging import RunLogger, current_run_logger, steps
from .secrets import SecretValue
from .sessions.coordination import Coordinator, canonical_profile
from .sessions.models import SessionKey
from .sessions.store import JsonSessionStore, SessionStore
from .step_deadlines import step_timeout_scope

if TYPE_CHECKING:
    from .batch import BatchResult
    from .browser.engine import BrowserSessionEngine, SessionLifecycle
    from .browser.protocol import BrowserHandle, BrowserSessionManager

T = TypeVar("T")
R = TypeVar("R")
W = TypeVar("W")


@dataclass
class OperationContext:
    spec: OperationSpec
    session: SessionKey
    assignment: ResourceAssignment
    settings: Settings
    owner: asyncio.Task[object] | None
    browser: "BrowserHandle | None" = None
    observation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    active: bool = True
    runtime_root: str = ""
    resource_scope: ResourceScope | None = None
    resource_cleanup_failed: bool = False
    arguments: Mapping[str, object] = field(default_factory=dict)
    services: object = None
    artifacts: ArtifactWriter = field(default_factory=ArtifactWriter)
    browser_debug: BrowserDebugPolicy = field(default_factory=BrowserDebugPolicy)
    diagnostics: Callable[[str], None] = field(default=lambda message: None, repr=False)
    resource_evidence: ResourceEvidence | None = None

    def report_resource_evidence(self, evidence: ResourceEvidence) -> None:
        """Record the request facts used for this operation's resource report."""
        if not self.active or self.owner is not asyncio.current_task():
            raise OperationError(
                "NESTED_TASK_OWNERSHIP", "Evidence belongs to the active operation task"
            )
        if not isinstance(evidence, ResourceEvidence):
            raise OperationError("INVALID_INPUT", "Resource evidence must be typed")
        self.resource_evidence = evidence


class Dispatcher(Protocol):
    def routes(self, request: ResourceRequest) -> bool: ...
    async def invoke(
        self, spec: OperationSpec, arguments: Mapping[str, object], request: ResourceRequest
    ) -> object: ...
    def invoke_stream(
        self, spec: OperationSpec, arguments: Mapping[str, object], request: ResourceRequest
    ) -> AsyncIterator[object]: ...


_current: ContextVar[OperationContext | None] = ContextVar("website_cli_operation", default=None)
_parent_request: ContextVar[str | None] = ContextVar("website_cli_request", default=None)


def _validated_arguments(
    spec: OperationSpec, arguments: Mapping[str, object], binding: OperationBinding | None
) -> Mapping[str, object]:
    if binding is None:
        return dict(arguments)
    if (
        binding.spec.id != spec.id
        or binding.spec.requires_browser != spec.requires_browser
        or replace(binding.spec, resource_needs=spec.resource_needs) != spec
        or (binding.spec.resource_needs ^ spec.resource_needs) - {"account"}
    ):
        raise OperationError("INVALID_INPUT", "Binding differs from the operation ID")
    decoded = binding.argument_codec.decode(dict(arguments))
    if not isinstance(decoded, Mapping) or any(not isinstance(key, str) for key in decoded):
        raise OperationError("INVALID_INPUT", "Operation arguments must be named fields")
    return dict(decoded)


class ExecutionRuntime:
    def __init__(
        self,
        *,
        environment: Mapping[str, str] | None = None,
        configuration: Configuration | None = None,
        settings: Mapping[str, object] | None = None,
        provider: ResourceProvider | None = None,
        dispatcher: Dispatcher | None = None,
        root: Path | None = None,
        coordination_root: Path | None = None,
        session_store: SessionStore | None = None,
        browser_manager: "BrowserSessionManager | None" = None,
        job_runner: JobRunner | None = None,
        browser_engine: "BrowserSessionEngine | None" = None,
        session_lifecycle: "SessionLifecycle | None" = None,
        host_local: bool = False,
        diagnostics: Callable[[str], None] | None = None,
        enforce_deadline: bool = True,
        operation_id: str | None = None,
        artifact_policy: ArtifactPolicy | None = None,
        artifacts: ArtifactWriter | None = None,
        trace_factory: TraceFactory | None = None,
        browser_debug: BrowserDebugPolicy | None = None,
        run_logger: RunLogger | None = None,
    ) -> None:
        self.environment = dict(os.environ if environment is None else environment)
        self.configuration = configuration or Configuration()
        self.explicit_settings = dict(settings or {})
        self.provider = provider or RoutedResources(self)
        self.dispatcher = dispatcher
        self.root = root or data_dir(self.environment)
        self.coordinator = Coordinator(coordination_root)
        self.sessions = session_store or JsonSessionStore(self.root / "sessions")
        self.browser_manager = browser_manager
        self.job_runner = job_runner if job_runner is not None else DefaultJobRunner()
        self._browser_engine = browser_engine
        self._browser_engine_explicit = browser_engine is not None
        self._session_lifecycle = session_lifecycle
        self._session_lifecycle_explicit = session_lifecycle is not None
        self.host_local = host_local
        self.diagnostics = diagnostics or (lambda message: None)
        self.observations: list[Observation] = []
        self.enforce_deadline = enforce_deadline
        self.operation_id = self._operation_id(operation_id) if operation_id is not None else None
        if artifacts is not None and artifact_policy is not None:
            raise OperationError("INVALID_INPUT", "Supply an artifact policy or shared writer")
        self.artifacts = artifacts or ArtifactWriter(artifact_policy, diagnostics=diagnostics)
        self.trace_factory = trace_factory
        self.browser_debug = browser_debug if browser_debug is not None else current_browser_debug()
        self.run_logger = run_logger if run_logger is not None else current_run_logger()

    @staticmethod
    def _operation_id(identifier: str) -> str:
        if not isinstance(identifier, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", identifier
        ):
            raise OperationError(
                "INVALID_INPUT", "Operation ID must be 1-128 simple identifier characters"
            )
        return identifier

    def _identified(self, request: ResourceRequest, identifier: str | None) -> ResourceRequest:
        parent = _current.get()
        selected = (
            identifier
            if identifier is not None
            else (
                self.operation_id
                if (parent is None or not parent.active) and _parent_request.get() is None
                else None
            )
        )
        return replace(
            request,
            operation_id=self._operation_id(selected) if selected is not None else uuid.uuid4().hex,
        )

    async def operation_status(self, identifier: str, *, session: SessionKey) -> OperationReceipt:
        from pydantic import TypeAdapter, ValidationError

        identifier = self._operation_id(identifier)
        spec = OperationSpec(session.site, "operation_status", lifecycle="status")
        settings, request = self._request(spec, session, None, None)
        dispatcher = self._selected_dispatcher(spec, request)
        status = getattr(dispatcher, "operation_status", None)
        if status is None:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Selected executor has no durable operation status"
            )
        async with asyncio.timeout(settings.timeout):
            value = await status(identifier, request)
        try:
            receipt = TypeAdapter(OperationReceipt).validate_python(value)
        except ValidationError as error:
            raise OperationError("HOST_PROTOCOL_INVALID", "Invalid operation receipt") from error
        if (
            receipt.id != identifier
            or receipt.site != session.site
            or receipt.session != session.name
        ):
            raise OperationError(
                "HOST_PROTOCOL_INVALID", "Operation receipt belongs to another scope"
            )
        return receipt

    @property
    def browser_engine(self) -> "BrowserSessionEngine | None":
        return self._browser_engine

    @browser_engine.setter
    def browser_engine(self, value: "BrowserSessionEngine | None") -> None:
        self._browser_engine = value
        self._browser_engine_explicit = value is not None

    @property
    def has_browser_engine_override(self) -> bool:
        return self._browser_engine_explicit

    @property
    def session_lifecycle(self) -> "SessionLifecycle | None":
        return self._session_lifecycle

    @session_lifecycle.setter
    def session_lifecycle(self, value: "SessionLifecycle | None") -> None:
        self._session_lifecycle = value
        self._session_lifecycle_explicit = value is not None

    @property
    def has_session_lifecycle_override(self) -> bool:
        return self._session_lifecycle_explicit

    def get_browser_engine(self) -> "BrowserSessionEngine":
        if self.browser_engine is None:
            from .browser.engine import DefaultBrowserPolicyProvider, DefaultBrowserSessionEngine
            from .browser.registry import backends
            from .sessions.browser_repository import StoreBrowserSessionRepository

            self._browser_engine = DefaultBrowserSessionEngine(
                StoreBrowserSessionRepository(self.sessions, self.root),
                DefaultBrowserPolicyProvider(self),
                backends.load,
                self.coordinator,
                self.session_scope,
                idle_check=self.require_idle_browser,
            )
        assert self._browser_engine is not None
        return self._browser_engine

    def _validate_scope(
        self, scope: ResourceScope | None, spec: OperationSpec, request: ResourceRequest
    ) -> None:
        if scope is None:
            return
        scope.validate(request)
        if (
            spec.orchestrates
            or spec.lifecycle
            or self.host_local
            or self._selected_dispatcher(spec, request) is not None
        ):
            raise OperationError(
                "RESOURCE_SCOPE_UNSUPPORTED", "Local resource scopes cannot be forwarded to hosts"
            )

    def _request(
        self,
        spec: OperationSpec,
        session: SessionKey,
        account: SuppliedAccount | None,
        proxy: SecretValue | None,
    ) -> tuple[Settings, ResourceRequest]:
        if session.site != spec.site or (account and account.site != spec.site):
            raise OperationError(
                "INVALID_INPUT", "Operation, account and session must share a site"
            )
        settings = resolve_settings(
            self.configuration,
            spec.site,
            explicit=self.explicit_settings,
            environment=self.environment,
        )
        if settings.route_intent == "direct" and settings.proxy_source != "supplied":
            raise OperationError("INVALID_INPUT", "Direct routing requires a supplied route source")
        if settings.route_intent == "direct" and proxy is not None:
            raise OperationError(
                "INVALID_INPUT", "Direct route intent conflicts with a supplied proxy"
            )
        if proxy is None and settings.proxy and settings.route_intent != "direct":
            proxy = SecretValue(settings.proxy)
        if account:
            account = account.resolve(self.environment)  # Validate before acquisition/dispatch.
        request = ResourceRequest(
            spec.site,
            session,
            account,
            proxy,
            settings.account_source,
            settings.proxy_source,
            spec.resource_needs,
            settings.timeout,
            settings.resource_lifetime,
            step_timeout=settings.step_timeout,
        )
        if getattr(self.browser_manager, "borrowed", False) and (
            request.account_source != "supplied" or request.proxy_source != "supplied"
        ):
            raise OperationError(
                "BORROWED_MANAGED_UNSUPPORTED", "Borrowed browsers require supplied resources"
            )
        return settings, request

    @asynccontextmanager
    async def session_scope(self, session: SessionKey) -> AsyncIterator[None]:
        parent = _current.get()
        if parent and parent.active:
            if parent.owner is not asyncio.current_task():
                raise OperationError(
                    "NESTED_TASK_OWNERSHIP", "Inherited context belongs to another task"
                )
            if parent.runtime_root == canonical_profile(self.root) and parent.session == session:
                yield
                return
        async with self.coordinator.hold([self.coordinator.logical_key(session, root=self.root)]):
            yield

    async def session_control(self, action: str, session: SessionKey) -> object:
        async with self.run_logger.operation(session.site, "session." + action, session.name):
            return await self._session_control(action, session)

    async def _session_control(self, action: str, session: SessionKey) -> object:
        """Inspect/end a session without selecting accounts or allocating resources."""
        if action not in {"status", "close", "delete", "recover"}:
            raise OperationError("INVALID_INPUT", "Unknown session control action")
        self.require_idle_browser(session)
        parent = _current.get()
        if parent is not None and parent.active:
            raise OperationError("NESTED_CONTEXT_CONFLICT", "Session control requires idle context")
        _, request = self._request(
            OperationSpec(session.site, "session." + action), session, None, None
        )
        provider = (
            self.provider.resolve(request)
            if isinstance(self.provider, RoutedResources)
            else self.provider
        )
        control = getattr(provider, "session_control", None)
        if control is not None:
            return await cast(Callable[[str, ResourceRequest], Awaitable[object]], control)(
                action, request
            )
        if request.account_source != "supplied" or request.proxy_source != "supplied":
            raise OperationError(
                "SESSION_CONTROL_UNSUPPORTED", "Selected provider has no session control"
            )
        if self.session_lifecycle is None:
            from .browser.engine import DefaultSessionLifecycle

            self._session_lifecycle = DefaultSessionLifecycle(self)
        assert self._session_lifecycle is not None
        return await self._session_lifecycle.control(action, session)

    def require_idle_browser(self, session: SessionKey) -> None:
        parent = _current.get()
        if parent and parent.active and parent.browser and parent.session == session:
            raise OperationError(
                "NESTED_CONTEXT_CONFLICT", "Cannot close a browser during its active operation"
            )

    @asynccontextmanager
    async def operation(
        self,
        spec: OperationSpec,
        session: SessionKey,
        account: SuppliedAccount | None = None,
        proxy: SecretValue | None = None,
        *,
        hooks: ExecutionHooks | None = None,
        resource_scope: ResourceScope | None = None,
        arguments: Mapping[str, object] | None = None,
        services: object = None,
        binding: OperationBinding | None = None,
        operation_id: str | None = None,
    ) -> AsyncIterator[OperationContext]:
        self._validate_artifacts(spec, None, binding)
        settings, request = self._request(spec, session, account, proxy)
        self._validate_scope(resource_scope, spec, request)
        self._validate_browser_debug(spec, None, settings, request, resource_scope)
        parent = _current.get()
        nested = parent is not None and parent.active
        if nested and parent is not None:
            if parent.owner is not asyncio.current_task():
                raise OperationError(
                    "NESTED_TASK_OWNERSHIP", "Inherited context belongs to another task"
                )
            if (
                parent.runtime_root != canonical_profile(self.root)
                or parent.session != session
                or parent.assignment.account != request.account
                or parent.browser_debug != self.browser_debug
            ):
                raise OperationError(
                    "NESTED_CONTEXT_CONFLICT", "Nested operation changes session/account"
                )
            if request.proxy is not None and parent.assignment.proxy != request.proxy:
                raise OperationError("NESTED_CONTEXT_CONFLICT", "Nested operation changes proxy")
            if spec.requires_browser and parent.browser is None:
                raise OperationError("NESTED_CONTEXT_CONFLICT", "Nested browser was not acquired")
            if resource_scope is not None and resource_scope is not parent.resource_scope:
                raise OperationError("NESTED_CONTEXT_CONFLICT", "Nested operation changes scope")
            context = OperationContext(
                spec,
                session,
                parent.assignment,
                settings,
                parent.owner,
                parent.browser,
                runtime_root=parent.runtime_root,
                resource_scope=parent.resource_scope,
                browser_debug=self.browser_debug,
                diagnostics=self.diagnostics,
            )
            assignment = parent.assignment
        else:
            context = None
            assignment = None
        outcome: Outcome = "not_started"
        error_code: str | None = None
        began = False
        active_hooks = hooks or ExecutionHooks()
        async with AsyncExitStack() as stack:
            stack.enter_context(browser_debug_scope(self.browser_debug))
            stack.enter_context(step_timeout_scope(settings.step_timeout))
            try:
                if context is None:
                    if not spec.orchestrates:
                        await stack.enter_async_context(
                            self.coordinator.hold(
                                [self.coordinator.logical_key(session, root=self.root)],
                                timeout=settings.timeout,
                            )
                        )
                    if spec.orchestrates or spec.lifecycle:
                        assignment = ResourceAssignment()
                    elif resource_scope is not None:
                        assignment = ResourceAssignment(
                            request.account,
                            resource_scope.assignment.proxy,
                            resource_scope.assignment.provider,
                            resource_scope.assignment.lease_groups,
                            resource_scope.assignment.metadata,
                        )
                    else:
                        assignment = await self.provider.acquire(request)
                    context = OperationContext(
                        spec,
                        session,
                        assignment,
                        settings,
                        asyncio.current_task(),
                        runtime_root=canonical_profile(self.root),
                        resource_scope=resource_scope,
                        browser_debug=self.browser_debug,
                        diagnostics=self.diagnostics,
                    )
                    if not spec.orchestrates and not spec.lifecycle:
                        stack.push_async_callback(self._finalize_resources, context)
                    if spec.requires_browser:
                        if self.browser_manager is None:
                            from .browser.registry import DefaultBrowserManager

                            self.browser_manager = DefaultBrowserManager(self)
                        context.browser = await stack.enter_async_context(
                            self.browser_manager.connect(context)
                        )
                        if steps.enabled:
                            snapshot = getattr(context.browser, "snapshot", None)
                            if callable(snapshot):
                                stack.enter_context(steps.evidence(snapshot))
                context.arguments = dict(arguments or {})
                context.services = services
                context.artifacts = self.artifacts
                if operation_id:
                    context.observation_id = operation_id
                if not spec.orchestrates:
                    token = _current.set(context)
                    stack.callback(_current.reset, token)
                if active_hooks.before:
                    await active_hooks.before(context)
                began = True
                outcome = "unknown"
                try:
                    async with self.artifacts.trace_operation(context, self.trace_factory):
                        yield context
                    outcome = "completed"
                finally:
                    if active_hooks.after:
                        await active_hooks.after(context)
            except BaseException as exc:
                await steps.capture_failure(exc)
                original = exc
                if (
                    isinstance(exc, Exception)
                    and not isinstance(exc, OperationError)
                    and binding
                    and binding.error_adapter
                ):
                    exc = binding.error_adapter(exc)
                if isinstance(exc, OperationError):
                    error_code = exc.code
                    if context is not None and exc.resource_evidence is not None:
                        context.resource_evidence = exc.resource_evidence
                    if began and exc.outcome == "not_started" and not exc.outcome_explicit:
                        exc.outcome = outcome
                    outcome = exc.outcome
                else:
                    error_code = (
                        "CANCELLED" if isinstance(exc, asyncio.CancelledError) else "INTERNAL"
                    )
                if exc is not original and binding and binding.preserve_local_errors:
                    if hasattr(original, "outcome"):
                        original.outcome = outcome
                elif exc is not original:
                    raise exc from original
                raise
            finally:
                if context is not None:
                    context.active = False
                    observation = Observation(
                        context.observation_id,
                        spec.id,
                        outcome,
                        error_code,
                        context.resource_evidence,
                    )
                    self.observations.append(observation)

    async def _finalize_resources(self, context: OperationContext) -> None:
        observation = next(
            row for row in reversed(self.observations) if row.id == context.observation_id
        )
        scope = context.resource_scope
        provider = scope.provider if scope is not None else self.provider
        assignment = scope.assignment if scope is not None else context.assignment
        actions: list[Callable[[], Awaitable[None]]] = [
            lambda: provider.report(assignment, observation),
        ]
        if scope is None and not context.resource_cleanup_failed:
            actions.append(lambda: provider.release(assignment))
        elif context.resource_cleanup_failed:
            self.diagnostics("Browser cleanup is unresolved; resource assignment remains held")
        for action in actions:
            try:
                async with asyncio.timeout(10):
                    await action()
            except Exception:
                self.diagnostics("Resource finalization failed; reconciliation required")

    def _selected_dispatcher(
        self, spec: OperationSpec, request: ResourceRequest
    ) -> Dispatcher | None:
        parent = _current.get()
        if self.host_local or spec.orchestrates or (parent is not None and parent.active):
            # Nested calls are validated/reused by operation(), including its
            # actual task-owner check. Orchestrators dispatch their children.
            return None
        dispatcher = self.dispatcher
        if dispatcher is None:
            provider = (
                self.provider.resolve(request)
                if isinstance(self.provider, RoutedResources)
                else self.provider
            )
            dispatcher = self.dispatcher or cast(
                Dispatcher | None, getattr(provider, "dispatcher", None)
            )
        return dispatcher if dispatcher is not None and dispatcher.routes(request) else None

    async def execute(
        self,
        binding: OperationBinding,
        arguments: Mapping[str, object],
        *,
        session: SessionKey,
        account: SuppliedAccount | None = None,
        proxy: SecretValue | None = None,
        services: object = None,
        resource_scope: ResourceScope | None = None,
        operation_id: str | None = None,
    ) -> object:
        """Execute the registered handler with normalized inputs and checked outputs."""
        return await self.invoke(
            binding.spec,
            arguments,
            session=session,
            account=account,
            proxy=proxy,
            binding=binding,
            services=services,
            resource_scope=resource_scope,
            operation_id=operation_id,
        )

    @asynccontextmanager
    async def stream(
        self,
        binding: OperationBinding,
        arguments: Mapping[str, object],
        *,
        session: SessionKey,
        account: SuppliedAccount | None = None,
        proxy: SecretValue | None = None,
        services: object = None,
        resource_scope: ResourceScope | None = None,
        operation_id: str | None = None,
    ) -> AsyncIterator[AsyncIterator[object]]:
        """Own a stream in the consuming task and always settle early exit."""
        owner = asyncio.current_task()
        iterator: AsyncGenerator[object, None] = self.invoke_stream(
            binding.spec,
            arguments,
            session=session,
            account=account,
            proxy=proxy,
            binding=binding,
            services=services,
            resource_scope=resource_scope,
            operation_id=operation_id,
        )
        try:
            yield iterator
        finally:
            if asyncio.current_task() is not owner:
                raise OperationError("NESTED_TASK_OWNERSHIP", "Stream belongs to another task")
            await iterator.aclose()

    @staticmethod
    def _legacy_arguments(
        original: Mapping[str, object],
        normalized: Mapping[str, object],
        legacy: bool,
    ) -> None:
        if legacy and original != normalized:
            raise OperationError(
                "INVALID_INPUT", "Normalized arguments require the registered handler; use execute"
            )

    async def invoke(
        self,
        spec: OperationSpec,
        arguments: Mapping[str, object],
        *,
        session: SessionKey,
        local_call: Callable[[OperationContext], Awaitable[T]] | None = None,
        account: SuppliedAccount | None = None,
        proxy: SecretValue | None = None,
        binding: OperationBinding | None = None,
        resource_scope: ResourceScope | None = None,
        services: object = None,
        operation_id: str | None = None,
    ) -> T:
        identifier = (
            self._identified(ResourceRequest(spec.site, session), operation_id).operation_id
            if not spec.orchestrates else operation_id
        )
        async def perform() -> T:
            return await self._invoke(
                spec,
                arguments,
                session=session,
                local_call=local_call,
                account=account,
                proxy=proxy,
                binding=binding,
                resource_scope=resource_scope,
                services=services,
                operation_id=identifier,
            )

        from .output import serialize

        async with self.run_logger.operation(
            spec.site, spec.name, session.name, operation_id=identifier,
        ):
            return await self.artifacts.run(
                perform,
                site=spec.site,
                operation=spec.name,
                session=session.name,
                encode=binding.result_codec.encode if binding else serialize,
            )

    def _validate_artifacts(
        self,
        spec: OperationSpec,
        dispatcher: Dispatcher | None,
        binding: OperationBinding | None,
    ) -> None:
        if self.artifacts.policy.trace is None:
            return
        if dispatcher is not None:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Hosted execution cannot save caller-local traces"
            )
        if self.artifacts.tracing:
            return
        if not spec.requires_browser or (binding is not None and not binding.trace_supported):
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Operation does not support browser tracing"
            )

    def _validate_browser_debug(
        self,
        spec: OperationSpec,
        dispatcher: Dispatcher | None,
        settings: Settings,
        request: ResourceRequest,
        scope: ResourceScope | None,
    ) -> None:
        policy = self.browser_debug
        if not policy.capabilities:
            return
        if dispatcher is not None or not spec.requires_browser:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Browser debugging requires a local browser operation"
            )
        if request.account_source != "supplied" or request.proxy_source != "supplied":
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Browser debugging requires supplied resources"
            )
        if scope is not None and (scope.lifetime != "session" or not scope.transferred):
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Browser debugging requires a continuing session owner"
            )
        if policy.cdp is not None and (
            settings.browser_kind != "chrome"
            or request.proxy is not None
            or settings.route_intent != "inherit"
        ):
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "CDP attaches to Chrome with its existing browser route"
            )
        manager = (
            self.browser_manager if self.browser_manager is not None else self.get_browser_engine()
        )
        supported: frozenset[str] = getattr(manager, "debug_capabilities", frozenset())
        if policy.capabilities - supported:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Selected browser manager does not support debug options"
            )

    async def _invoke(
        self,
        spec: OperationSpec,
        arguments: Mapping[str, object],
        *,
        session: SessionKey,
        local_call: Callable[[OperationContext], Awaitable[T]] | None = None,
        account: SuppliedAccount | None = None,
        proxy: SecretValue | None = None,
        binding: OperationBinding | None = None,
        resource_scope: ResourceScope | None = None,
        services: object = None,
        operation_id: str | None = None,
    ) -> T:
        if spec.orchestrates and (operation_id is not None or self.operation_id is not None):
            raise OperationError(
                "INVALID_INPUT", "Use separate operation IDs for orchestrated child operations"
            )
        settings, request = self._request(spec, session, account, proxy)
        request = self._identified(request, operation_id)
        self._validate_scope(resource_scope, spec, request)
        validated = _validated_arguments(spec, arguments, binding)
        dispatcher = self._selected_dispatcher(spec, request)
        self._validate_browser_debug(spec, dispatcher, settings, request, resource_scope)
        self._validate_artifacts(spec, dispatcher, binding)
        if dispatcher is not None:
            try:
                async with asyncio.timeout(settings.timeout if self.enforce_deadline else None):
                    if binding and binding.execution_hooks.before_dispatch:
                        await binding.execution_hooks.before_dispatch()
                    value = await dispatcher.invoke(spec, validated, request)
                    try:
                        return cast(T, binding.result_codec.decode(value) if binding else value)
                    except OperationError as error:
                        if error.outcome == "not_started":
                            error.outcome = "unknown"
                        raise
            except TimeoutError as error:
                raise OperationError(
                    "DEADLINE_EXCEEDED", "Hosted operation deadline exceeded", outcome="unknown"
                ) from error
        self._legacy_arguments(arguments, validated, local_call is not None and binding is not None)
        if local_call is None and binding is None:
            raise OperationError("INVALID_INPUT", "An operation handler is required")
        try:
            async with asyncio.timeout(
                settings.timeout if self.enforce_deadline else None
            ) as deadline:
                async with self.operation(
                    spec,
                    session,
                    account,
                    proxy,
                    hooks=binding.execution_hooks if binding else None,
                    resource_scope=resource_scope,
                    arguments=validated,
                    services=services,
                    binding=binding,
                    operation_id=request.operation_id,
                ) as ctx:
                    if local_call is not None:
                        result = await local_call(ctx)
                    else:
                        assert binding is not None
                        result = cast(T, await binding.local_call(ctx, validated))
                    if deadline.expired():
                        raise OperationError(
                            "DEADLINE_EXCEEDED", "Operation deadline exceeded", outcome="unknown"
                        )
                    return cast(T, binding.result_codec.decode(result) if binding else result)
        except TimeoutError as exc:
            raise OperationError(
                "DEADLINE_EXCEEDED", "Operation deadline exceeded", outcome="unknown"
            ) from exc

    async def invoke_stream(
        self,
        spec: OperationSpec,
        arguments: Mapping[str, object],
        *,
        session: SessionKey,
        local_call: Callable[[OperationContext], AsyncIterator[T]] | None = None,
        account: SuppliedAccount | None = None,
        proxy: SecretValue | None = None,
        binding: OperationBinding | None = None,
        resource_scope: ResourceScope | None = None,
        services: object = None,
        operation_id: str | None = None,
    ) -> AsyncGenerator[T, None]:
        identifier = self._identified(
            ResourceRequest(spec.site, session), operation_id,
        ).operation_id
        async with self.run_logger.operation(
            spec.site, spec.name, session.name, operation_id=identifier,
        ), self.artifacts.capture(
            site=spec.site,
            operation=spec.name,
            session=session.name,
        ) as report:
            progress = {"items": 0, "closed_early": True}
            report.data = progress
            iterator = self._invoke_stream(
                spec,
                arguments,
                session=session,
                local_call=local_call,
                account=account,
                proxy=proxy,
                binding=binding,
                resource_scope=resource_scope,
                services=services,
                operation_id=identifier,
            )
            try:
                async for item in iterator:
                    progress["items"] += 1
                    yield item
                progress["closed_early"] = False
            finally:
                try:
                    await iterator.aclose()
                finally:
                    # Consumer-side nested reads must not replace stream progress.
                    report.data, report.encode = progress, summary_value

    async def _invoke_stream(
        self,
        spec: OperationSpec,
        arguments: Mapping[str, object],
        *,
        session: SessionKey,
        local_call: Callable[[OperationContext], AsyncIterator[T]] | None = None,
        account: SuppliedAccount | None = None,
        proxy: SecretValue | None = None,
        binding: OperationBinding | None = None,
        resource_scope: ResourceScope | None = None,
        services: object = None,
        operation_id: str | None = None,
    ) -> AsyncGenerator[T, None]:
        settings, request = self._request(spec, session, account, proxy)
        request = self._identified(request, operation_id)
        self._validate_scope(resource_scope, spec, request)
        validated = _validated_arguments(spec, arguments, binding)
        due = (
            asyncio.get_running_loop().time() + settings.timeout if self.enforce_deadline else None
        )
        dispatcher = self._selected_dispatcher(spec, request)
        self._validate_browser_debug(spec, dispatcher, settings, request, resource_scope)
        self._validate_artifacts(spec, dispatcher, binding)
        async with AsyncExitStack() as stack:
            iterator: AsyncIterator[object] | None = None
            try:
                async with asyncio.timeout_at(due):
                    if dispatcher is not None:
                        token = _parent_request.set(request.operation_id)
                        stack.callback(_parent_request.reset, token)
                        if binding and binding.execution_hooks.before_dispatch:
                            await binding.execution_hooks.before_dispatch()
                        iterator = dispatcher.invoke_stream(spec, validated, request)
                    else:
                        self._legacy_arguments(
                            arguments, validated, local_call is not None and binding is not None
                        )
                        ctx = await stack.enter_async_context(
                            self.operation(
                                spec,
                                session,
                                account,
                                proxy,
                                hooks=binding.execution_hooks if binding else None,
                                resource_scope=resource_scope,
                                arguments=validated,
                                services=services,
                                binding=binding,
                                operation_id=request.operation_id,
                            )
                        )
                        if local_call is not None:
                            iterator = local_call(ctx)
                        elif binding is not None and binding.stream_call is not None:
                            iterator = binding.stream_call(ctx, validated)
                        else:
                            raise OperationError("INVALID_INPUT", "A stream handler is required")
                while True:
                    if due is not None and asyncio.get_running_loop().time() >= due:
                        raise TimeoutError
                    try:
                        async with asyncio.timeout_at(due) as deadline:
                            value = await anext(iterator)
                            if deadline.expired():
                                raise TimeoutError
                    except StopAsyncIteration:
                        if due is not None and asyncio.get_running_loop().time() >= due:
                            raise TimeoutError from None
                        break
                    # No cancellation scope remains armed while the consumer runs.
                    try:
                        checked = binding.result_codec.decode(value) if binding else value
                    except OperationError as error:
                        if error.outcome == "not_started":
                            error.outcome = "unknown"
                        raise
                    yield cast(T, checked)
            except TimeoutError as exc:
                raise OperationError(
                    "DEADLINE_EXCEEDED", "Operation deadline exceeded", outcome="unknown"
                ) from exc
            finally:
                if iterator is not None:
                    close = getattr(iterator, "aclose", None)
                    if close:
                        await close()

    async def run_jobs(
        self,
        items: Sequence[T],
        process: Callable[[T, WorkerContext[W]], Awaitable[R]],
        *,
        concurrency: int = 1,
        stop_on_error: bool = False,
        worker_scope: Callable[[int], AbstractAsyncContextManager[W]] | None = None,
        before_job: Callable[[T, WorkerContext[W]], Awaitable[None]] | None = None,
        error_classifier: Callable[[Exception], OperationError | None] | None = None,
        state: JobBatchState[R] | None = None,
    ) -> JobBatchResult[R]:
        if self.browser_debug.capabilities:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Job batches require separate browser debug runs"
            )
        if self.artifacts.policy.trace is not None:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Job batches need separate trace destinations"
            )
        return await self.artifacts.run(
            lambda: self.job_runner.run(
                items,
                process,
                concurrency=concurrency,
                stop_on_error=stop_on_error,
                worker_scope=worker_scope,
                before_job=before_job,
                error_classifier=error_classifier,
                state=state,
            ),
            site=None,
            operation="jobs",
            session=None,
        )

    async def run_many(
        self,
        accounts: Sequence[SuppliedAccount],
        site: str,
        method: Callable[[SuppliedAccount], Awaitable[T]],
        *,
        concurrency: int = 1,
        stop_on_error: bool = False,
        prepare_account: Callable[[SuppliedAccount], Awaitable[object]] | None = None,
    ) -> "BatchResult[T]":
        from .batch import run_many

        if self.browser_debug.capabilities:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Account batches require separate browser debug runs"
            )
        if self.artifacts.policy.trace is not None:
            raise OperationError(
                "CAPABILITY_UNSUPPORTED", "Account batches need separate trace destinations"
            )

        return await self.artifacts.run(
            lambda: run_many(
                accounts,
                site,
                method,
                concurrency=concurrency,
                stop_on_error=stop_on_error,
                prepare_account=prepare_account,
                environment=self.environment,
                runner=self.job_runner,
            ),
            site=site,
            operation="batch",
            session=None,
        )
