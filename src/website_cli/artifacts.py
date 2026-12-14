"""Explicit optional execution output, shared by CLI commands and site clients."""

import asyncio
import dataclasses
import os
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar, cast

from .errors import OperationError
from .output import serialize
from .secrets import EnvSecret, SecretValue
from .sessions.store import atomic_json

if TYPE_CHECKING:
    from .runtime import OperationContext

T = TypeVar("T")
TraceFactory = Callable[["OperationContext", Path], AbstractAsyncContextManager[None]]
_boundary: ContextVar["ArtifactWriter | None"] = ContextVar("website_cli_artifacts", default=None)
_trace: ContextVar["ArtifactWriter | None"] = ContextVar("website_cli_trace", default=None)
_report: ContextVar["ArtifactReport | None"] = ContextVar("website_cli_report", default=None)


@dataclass(frozen=True)
class ArtifactPolicy:
    """Destinations apply to this execution only; None never creates output."""

    summary: Path | None = None
    trace: Path | None = None

    def __post_init__(self) -> None:
        for name in ("summary", "trace"):
            path = getattr(self, name)
            if path is not None:
                object.__setattr__(self, name, Path(path).absolute())
        if (
            self.summary is not None and self.trace is not None
            and os.path.normcase(self.summary.resolve()) == os.path.normcase(self.trace.resolve())
        ):
            raise OperationError("INVALID_INPUT", "Summary and trace need different destinations")


@dataclass
class ArtifactReport:
    data: object = None
    encode: Callable[[object], object] = serialize


def summary_value(value: object) -> object:
    """Preserve typed results while omitting exception messages and details."""
    if isinstance(value, (SecretValue, EnvSecret)):
        return serialize(value)
    if isinstance(value, OperationError):
        return {"code": value.code, "outcome": value.outcome}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: summary_value(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        result: dict[str, object] = {}
        for key, item in value.items():
            if key == "error" and isinstance(item, Mapping) and isinstance(item.get("code"), str):
                result[str(key)] = {
                    name: summary_value(item[name]) for name in ("code", "outcome", "exit_code")
                    if name in item
                }
            else:
                result[str(key)] = summary_value(item)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        return [summary_value(v) for v in value]
    return serialize(value)


class ArtifactWriter:
    def __init__(
        self, policy: ArtifactPolicy | None = None,
        *, diagnostics: Callable[[str], None] | None = None,
    ) -> None:
        self.policy = policy or ArtifactPolicy()
        self.diagnostics = diagnostics or self._warn
        self._summary_active = False
        self._trace_active = False

    @staticmethod
    def _warn(message: str) -> None:
        warnings.warn(message, RuntimeWarning, stacklevel=3)

    def _diagnostic(self, message: str) -> None:
        # A diagnostic callback cannot change a completed website outcome.
        try:
            self.diagnostics(message)
        except Exception:
            pass

    def validate_destinations(self) -> None:
        for path in (self.policy.summary, self.policy.trace):
            if path is None:
                continue
            if path.is_dir() or any(parent.is_file() for parent in path.parents):
                raise OperationError("INVALID_INPUT", "Artifact destination must be a file path")

    def write_summary(self, payload: object) -> Path | None:
        """Save explicit module output. Disabled output never inspects payload."""
        if self.policy.summary is None:
            return None
        try:
            atomic_json(self.policy.summary, summary_value(payload))
            return self.policy.summary
        except Exception:
            self._diagnostic("Could not save the requested summary; execution was not retried")
            return None

    @asynccontextmanager
    async def capture(
        self, *, site: str | None, operation: str, session: str | None,
    ) -> AsyncIterator[ArtifactReport]:
        report = ArtifactReport(encode=summary_value)
        if _boundary.get() is self:
            yield _report.get() or report
            return
        self.validate_destinations()
        if self.policy.summary is not None and self._summary_active:
            raise OperationError(
                "INVALID_INPUT", "Concurrent executions need separate summary paths"
            )
        self._summary_active = True
        token = _boundary.set(self)
        report_token = _report.set(report)
        error: BaseException | None = None
        try:
            yield report
        except BaseException as exc:
            error = None if isinstance(exc, GeneratorExit) else exc
            if error is not None and hasattr(error, "result"):
                report.data = error.result
            raise
        finally:
            _boundary.reset(token)
            _report.reset(report_token)
            self._summary_active = False
            if self.policy.summary is not None:
                try:
                    outcome = getattr(error, "outcome", None) if error else "completed"
                    code = getattr(error, "code", None) if error else None
                    if error and not code:
                        code = (
                            "CANCELLED" if isinstance(error, asyncio.CancelledError) else "INTERNAL"
                        )
                    payload: dict[str, object] = {
                        "schema_version": 1, "site": site, "operation": operation,
                        "session": session,
                        "ok": error is None and getattr(report.data, "ok", True),
                        "outcome": outcome or "unknown",
                    }
                    if error is not None:
                        payload["error"] = {"code": code}
                    payload["data"] = report.encode(report.data)
                    self.write_summary(payload)
                except Exception:
                    self._diagnostic(
                        "Could not encode the requested summary; execution was not retried"
                    )

    async def run(
        self, call: Callable[[], Awaitable[T]], *, site: str | None, operation: str,
        session: str | None, encode: Callable[[object], object] = summary_value,
    ) -> T:
        async with self.capture(site=site, operation=operation, session=session) as report:
            try:
                result = await call()
            except BaseException:
                report.data, report.encode = None, summary_value
                raise
            report.data, report.encode = result, encode
            return result

    @property
    def tracing(self) -> bool:
        return _trace.get() is self

    @asynccontextmanager
    async def module_trace(self) -> AsyncIterator[None]:
        """Adapter owns trace startup/cleanup (for deferred native CLI browsers)."""
        token = _trace.set(self)
        try:
            yield
        finally:
            _trace.reset(token)

    @asynccontextmanager
    async def trace_operation(
        self, context: "OperationContext", factory: TraceFactory | None = None,
    ) -> AsyncIterator[None]:
        path = self.policy.trace
        if path is None or self.tracing:
            yield
            return
        if self._trace_active:
            raise OperationError("INVALID_INPUT", "Concurrent executions need separate trace paths")
        if factory is None:
            from .browser.protocol import TraceBrowserHandle

            handle = context.browser
            if (
                handle is None or "trace" not in handle.capabilities
                or not hasattr(handle, "with_trace")
            ):
                raise OperationError("CAPABILITY_UNSUPPORTED", "Browser does not support tracing")
            manager = cast(TraceBrowserHandle, handle).with_trace(
                str(path), output_dir=path.parent,
            )
        else:
            manager = factory(context, path)
        self._trace_active = True
        token = _trace.set(self)
        try:
            await manager.__aenter__()
            error: BaseException | None = None
            try:
                yield
            except BaseException as exc:
                error = exc
                raise
            finally:
                try:
                    await manager.__aexit__(
                        type(error) if error is not None else None,
                        error, error.__traceback__ if error is not None else None,
                    )
                except Exception:
                    self._diagnostic(
                        "Could not finalize the requested trace; execution was not retried"
                    )
        finally:
            _trace.reset(token)
            self._trace_active = False
