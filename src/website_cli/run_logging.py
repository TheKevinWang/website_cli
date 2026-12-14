"""Optional, task-local action diagnostics. Logging never retries application work."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
import threading
import time
import traceback
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

from .errors import OperationError, StepTimeoutError
from .step_deadlines import enforce_step_timeout, report_step_progress

P = ParamSpec("P")
R = TypeVar("R")
Evidence = Callable[[], Awaitable[object]]


def _value(value: object, depth: int = 0) -> Any:
    if depth > 8:
        return "<depth limit>"
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:16000]
    if isinstance(value, Mapping):
        return {str(k): _value(v, depth + 1) for k, v in list(value.items())[:100]}
    if isinstance(value, (tuple, list)):
        return [_value(v, depth + 1) for v in value[:100]]
    return str(value)[:16000]


@dataclass
class _Run:
    logger: RunLogger
    id: str
    sequence: int = 0
    disabled: bool = False
    captured: set[int] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class _Context:
    run: _Run
    site: str
    operation: str
    session: str
    operation_id: str
    step_id: str
    parent_step_id: str | None
    path: str
    kind: str
    state: Step
    owner: object
    evidence: Evidence | None = None
    evidence_owner: object = None


_current: ContextVar[_Context | None] = ContextVar("website_cli_steps", default=None)
_configured: ContextVar[RunLogger | None] = ContextVar("website_cli_run_logger", default=None)


class Step:
    def __init__(self) -> None:
        self.data: dict[str, object] = {}
        self.status = "completed"

    def observe(self, **data: object) -> None:
        self.data.update(data)

    def skip(self, reason: str) -> None:
        self.status = "skipped"
        self.data["reason"] = reason


class RunLogger:
    """An optional output directory; construction performs no filesystem work.

    Each top-level invocation creates a unique child directory. Nested operations
    using the same logger share a run, with independent operation/session metadata.
    """

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        diagnostics: Callable[[str], None] | None = None,
        code_version: str | None = None,
    ) -> None:
        self.directory = Path(directory).absolute() if directory is not None else None
        self.diagnostics = diagnostics
        self.code_version = code_version

    @property
    def enabled(self) -> bool:
        return self.directory is not None

    def _warning(self) -> None:
        if self.diagnostics:
            try:
                self.diagnostics("Run logging failed; application execution continues")
            except Exception:
                pass

    def _emit(self, context: _Context, event: str, **fields: object) -> None:
        run = context.run
        if self.directory is None or run.disabled:
            return
        try:
            with run.lock:
                directory = self.directory / run.id
                directory.mkdir(parents=True, exist_ok=True)
                run.sequence += 1
                payload = {
                    "schema_version": 1,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "sequence": run.sequence,
                    "run_id": run.id,
                    "site": context.site,
                    "operation": context.operation,
                    "session": context.session,
                    "operation_id": context.operation_id,
                    "code_version": self.code_version,
                    "attempt": context.state.data.get("attempt", 1),
                    "step_id": context.step_id,
                    "parent_step_id": context.parent_step_id,
                    "step_path": context.path,
                    "kind": context.kind,
                    "event": event,
                    **fields,
                }
                with (directory / "events.jsonl").open("a", encoding="utf-8") as stream:
                    encoded = json.dumps(_value(payload), ensure_ascii=False, allow_nan=False)
                    if len(encoded.encode("utf-8")) > 65536:
                        payload["data"] = {
                            "truncated": True,
                            "preview": str(payload.get("data"))[:8000],
                        }
                        encoded = json.dumps(_value(payload), ensure_ascii=False, allow_nan=False)
                    stream.write(encoded + "\n")
        except Exception:
            run.disabled = True
            self._warning()

    @asynccontextmanager
    async def operation(
        self,
        site: str,
        operation: str,
        session: str,
        *,
        operation_id: str | None = None,
    ) -> AsyncIterator[Step]:
        if not self.enabled:
            token = _current.set(None)
            try:
                yield Step()
            finally:
                _current.reset(token)
            return
        parent = _current.get()
        run = (
            parent.run
            if parent is not None and parent.run.logger is self
            else _Run(self, uuid.uuid4().hex)
        )
        identifier = operation_id or uuid.uuid4().hex
        try:
            async with _scope(
                f"{site}.{operation}",
                kind="operation",
                run=run,
                site=site,
                operation=operation,
                session=session,
                operation_id=identifier,
            ) as scope:
                yield scope
        finally:
            # Summaries are a cache. Inspection can reconstruct interrupted runs.
            if parent is None or parent.run is not run:
                try:
                    assert self.directory is not None
                    summary = inspect_run(self.directory, run.id)
                    (self.directory / run.id / "summary.json").write_text(
                        json.dumps(summary, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                except Exception:
                    pass


@asynccontextmanager
async def _scope(
    name: str,
    *,
    kind: str = "action",
    evidence: Evidence | None = None,
    run: _Run | None = None,
    site: str = "",
    operation: str = "",
    session: str = "",
    operation_id: str = "",
    data: Mapping[str, object] | None = None,
    timeout: float | None = None,
    idle_timeout: float | None = None,
) -> AsyncIterator[Step]:
    parent = _current.get()
    state = Step()
    state.observe(**dict(data or {}))
    if run is None and parent is None:
        async with enforce_step_timeout(
            name, timeout=timeout, idle_timeout=idle_timeout, inherit=kind == "action"
        ):
            yield state
        return
    selected = run if run is not None else parent.run  # type: ignore[union-attr]
    if parent is not None and parent.run is not selected:
        parent = None
    context = _Context(
        selected,
        site or (parent.site if parent else ""),
        operation or (parent.operation if parent else ""),
        session or (parent.session if parent else ""),
        operation_id or (parent.operation_id if parent else ""),
        uuid.uuid4().hex,
        parent.step_id if parent and parent.run is selected else None,
        name if kind == "operation" else f"{parent.path}.{name}" if parent else name,
        kind,
        state,
        asyncio.current_task(),
        evidence or (parent.evidence if parent else None),
        asyncio.current_task() if evidence else parent.evidence_owner if parent else None,
    )
    token = _current.set(context)
    began = time.monotonic()
    prefix = "operation" if kind == "operation" else "step"
    selected.logger._emit(context, prefix + ".started", data=state.data)
    error: BaseException | None = None
    artifacts: list[str] = []
    try:
        async with enforce_step_timeout(
            name, timeout=timeout, idle_timeout=idle_timeout, inherit=kind == "action"
        ):
            yield state
    except GeneratorExit:
        state.observe(closed_early=True)
        raise
    except BaseException as exc:
        error = exc
        state.status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        if kind != "operation":
            artifacts = await _capture(context, exc)
        raise
    finally:
        fields: dict[str, object] = {
            "status": state.status,
            "duration_ms": round((time.monotonic() - began) * 1000, 3),
            "data": state.data,
        }
        if error is not None:
            failure: dict[str, object] = {
                "type": type(error).__name__,
                "message": str(error),
                "code": getattr(error, "code", type(error).__name__),
                "outcome": getattr(error, "outcome", "unknown"),
                "stack": "".join(traceback.format_exception(error))[-24000:],
            }
            if isinstance(error, StepTimeoutError):
                failure["details"] = error.details
            fields["error"] = failure
        if artifacts:
            fields["artifacts"] = artifacts
        selected.logger._emit(context, prefix + "." + state.status, **fields)
        _current.reset(token)


async def _capture(context: _Context, error: BaseException) -> list[str]:
    if (
        context.run.disabled
        or context.evidence is None
        or context.evidence_owner is not asyncio.current_task()
        or isinstance(error, asyncio.CancelledError)
        or id(error) in context.run.captured
    ):
        return []
    context.run.captured.add(id(error))
    logger = context.run.logger
    try:
        async with asyncio.timeout(2):
            value = await context.evidence()
        value = getattr(value, "text", value)
        assert logger.directory is not None
        relative = f"artifacts/{context.step_id}.txt"
        path = logger.directory / context.run.id / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(value)[:1048576], encoding="utf-8")
        return [relative]
    except Exception as exc:
        logger._emit(context, "evidence.failed", error={"type": type(exc).__name__})
        return []


class _Steps:
    @property
    def enabled(self) -> bool:
        context = _current.get()
        return context is not None and not context.run.disabled

    def section(self, name: str, **data: object) -> AbstractAsyncContextManager[Step]:
        return _scope(name, kind="section", data=data)

    def action(
        self,
        name: str,
        *,
        evidence: Evidence | None = None,
        timeout: float | None = None,
        idle_timeout: float | None = None,
        **data: object,
    ) -> AbstractAsyncContextManager[Step]:
        return _scope(
            name, evidence=evidence, data=data, timeout=timeout, idle_timeout=idle_timeout
        )

    def progress(self, completed: int) -> None:
        """Report confirmed work completed by the current timed action."""
        report_step_progress(completed)

    def observe(self, **data: object) -> None:
        context = _current.get()
        if context is not None and context.owner is asyncio.current_task():
            context.state.observe(**data)

    def event(self, name: str, **data: object) -> None:
        context = _current.get()
        if context is not None:
            context.run.logger._emit(context, name, data=data)

    def skipped(self, name: str, reason: str) -> None:
        self.event("step.skipped", step_name=name, reason=reason)

    def skip(self, reason: str) -> None:
        context = _current.get()
        if context is not None and context.owner is asyncio.current_task():
            context.state.skip(reason)

    @contextmanager
    def evidence(self, callback: Evidence) -> Iterator[None]:
        context = _current.get()
        if context is None:
            yield
            return
        token = _current.set(
            replace(context, evidence=callback, evidence_owner=asyncio.current_task())
        )
        try:
            yield
        finally:
            _current.reset(token)

    async def capture_failure(self, error: BaseException) -> None:
        context = _current.get()
        if context is not None:
            artifacts = await _capture(context, error)
            if artifacts:
                context.run.logger._emit(context, "evidence.saved", artifacts=artifacts)


steps = _Steps()


def logged_step(
    name: str,
    *,
    section: bool = False,
    include: tuple[str, ...] = (),
    capture: Callable[..., Awaitable[object]] | None = None,
    timeout: float | Callable[..., float | None] | None = None,
    idle_timeout: float | None = None,
) -> Callable[[Callable[P, Coroutine[Any, Any, R]]], Callable[P, Coroutine[Any, Any, R]]]:
    """Name an async helper without changing its signature or retry semantics."""

    def decorate(
        function: Callable[P, Coroutine[Any, Any, R]],
    ) -> Callable[P, Coroutine[Any, Any, R]]:
        source = {
            "file": inspect.getsourcefile(function),
            "function": function.__qualname__,
            "line": getattr(getattr(function, "__code__", None), "co_firstlineno", None),
        }
        signature = inspect.signature(function)

        @wraps(function)
        async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            data: dict[str, object] = {}
            callback = None
            if steps.enabled:
                data["source"] = source
                if include:
                    bound = signature.bind(*args, **kwargs)
                    data.update(
                        {key: bound.arguments[key] for key in include if key in bound.arguments}
                    )
                callback = (lambda: capture(*args, **kwargs)) if capture is not None else None
            budget = timeout(*args, **kwargs) if callable(timeout) else timeout
            async with _scope(
                name,
                kind="section" if section else "action",
                evidence=callback,
                data=data,
                timeout=budget,
                idle_timeout=idle_timeout,
            ):
                return await function(*args, **kwargs)

        return wrapped

    return decorate


@contextmanager
def run_logging_scope(logger: RunLogger) -> Iterator[None]:
    token = _configured.set(logger)
    try:
        yield
    finally:
        _configured.reset(token)


def current_run_logger() -> RunLogger:
    context = _current.get()
    return context.run.logger if context is not None else _configured.get() or RunLogger()


def _run_path(directory: Path | str, run_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise OperationError("INVALID_INPUT", "Invalid run ID")
    root = Path(directory).resolve()
    target = (root / run_id).resolve()
    if target.parent != root:
        raise OperationError("INVALID_INPUT", "Run path escapes log directory")
    if not (target / "events.jsonl").is_file():
        raise OperationError("RUN_NOT_FOUND", "Run log does not exist")
    return target


def _events(directory: Path | str, run_id: str) -> Iterator[dict[str, Any]]:
    with (_run_path(directory, run_id) / "events.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            try:
                row = json.loads(line)
                if isinstance(row, dict) and isinstance(row.get("sequence"), int):
                    yield row
            except (ValueError, UnicodeError):
                continue


def read_events(
    directory: Path | str,
    run_id: str,
    *,
    after: int = 0,
    limit: int = 100,
    step: str | None = None,
) -> dict[str, Any]:
    if after < 0 or not 1 <= limit <= 1000:
        raise OperationError("INVALID_INPUT", "Use a nonnegative cursor and limit 1–1000")
    rows: list[dict[str, Any]] = []
    has_more = False
    cursor = after
    size = 0
    for row in _events(directory, run_id):
        if row["sequence"] <= after:
            continue
        if step is not None and step not in (row.get("step_id"), row.get("step_path")):
            cursor = row["sequence"]
            continue
        row_size = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        if len(rows) == limit or (rows and size + row_size > 128000):
            has_more = True
            break
        rows.append(row)
        size += row_size
        cursor = row["sequence"]
    return {"run_id": run_id, "events": rows, "next_cursor": cursor, "has_more": has_more}


def inspect_run(directory: Path | str, run_id: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "run_id": run_id,
        "status": "incomplete",
        "failure": None,
        "last_successful_step": None,
        "last_progress_at": None,
        "events": 0,
    }
    failure: dict[str, Any] | None = None
    active: dict[str, dict[str, object]] = {}
    for row in _events(directory, run_id):
        result["events"] += 1
        result["last_sequence"] = row["sequence"]
        result["last_event_at"] = row.get("timestamp")
        if result["events"] == 1:
            for name in ("site", "operation", "session", "timestamp"):
                result[name] = row.get(name)
        event = row.get("event", "")
        if event.endswith(".started"):
            active[row.get("step_id", "")] = {
                key: row.get(key) for key in ("step_id", "step_path", "kind", "session")
            }
        elif event.split(".")[-1] in ("completed", "failed", "cancelled", "skipped"):
            active.pop(row.get("step_id", ""), None)
        if event.split(".")[-1] in ("started", "completed", "failed", "cancelled", "skipped"):
            result["last_progress_at"] = row.get("timestamp")
        if event == "step.completed" and row.get("kind") == "action":
            result["last_successful_step"] = row.get("step_path")
        if event in ("step.failed", "operation.failed", "step.cancelled"):
            path = row.get("step_path", "")
            if failure is None or not failure.get("step_path", "").startswith(path + "."):
                failure = row
        if row.get("parent_step_id") is None and event in (
            "operation.completed",
            "operation.failed",
            "operation.cancelled",
        ):
            result["status"] = row.get("status", event.split(".")[-1])
    result["failure"] = failure
    result["active_steps"] = list(active.values())[-20:]
    return result


def list_runs(directory: Path | str, *, limit: int = 20) -> list[dict[str, Any]]:
    if not 1 <= limit <= 100:
        raise OperationError("INVALID_INPUT", "Use a run limit between 1 and 100")
    root = Path(directory)
    if not root.is_dir():
        return []
    paths = sorted(
        (path for path in root.iterdir() if path.is_dir() and (path / "events.jsonl").is_file()),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    results = []
    for path in paths[:limit]:
        summary = inspect_run(root, path.name)
        results.append(
            {
                key: summary.get(key)
                for key in (
                    "run_id",
                    "status",
                    "site",
                    "operation",
                    "session",
                    "last_event_at",
                )
            }
        )
    return results
