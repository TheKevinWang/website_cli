import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

from .accounts import SuppliedAccount, validate_accounts
from .errors import OperationError
from .jobs import DefaultJobRunner, JobRunner, WorkerContext
from .sessions.models import SessionKey

T = TypeVar("T")


@dataclass(frozen=True)
class AccountResult(Generic[T]):
    key: str
    session: SessionKey
    status: Literal["completed", "failed", "skipped"]
    data: T | None = None
    error: dict[str, object] | None = None


@dataclass(frozen=True)
class BatchResult(Generic[T]):
    accounts: list[AccountResult[T]]

    @property
    def ok(self) -> bool:
        return all(row.status == "completed" for row in self.accounts)


async def run_many(
    accounts: Sequence[SuppliedAccount],
    site: str,
    method: Callable[[SuppliedAccount], Awaitable[T]],
    *,
    concurrency: int = 1,
    stop_on_error: bool = False,
    prepare_account: Callable[[SuppliedAccount], Awaitable[object]] | None = None,
    environment: Mapping[str, str] | None = None,
    runner: JobRunner | None = None,
) -> BatchResult[T]:
    if concurrency < 1:
        raise OperationError("INVALID_INPUT", "Concurrency must be positive")
    inputs = validate_accounts(accounts, site)
    inputs = [
        account.resolve(os.environ if environment is None else environment) for account in inputs
    ]

    async def process(account: SuppliedAccount, worker: WorkerContext[None]) -> T:
        if prepare_account:
            await prepare_account(account)
        return await method(account)

    def classify(exc: Exception) -> OperationError:
        return (
            exc
            if isinstance(exc, OperationError)
            else OperationError("INTERNAL", "Account operation failed", outcome="unknown")
        )

    result = await (runner or DefaultJobRunner()).run(
        inputs,
        process,
        concurrency=concurrency,
        stop_on_error=stop_on_error,
        error_classifier=classify,
    )
    return BatchResult(
        [
            AccountResult(
                inputs[row.index].key,
                SessionKey(site, inputs[row.index].session or "default"),
                "completed"
                if row.status == "completed"
                else ("failed" if row.status == "failed" else "skipped"),
                row.data,
                row.error.as_dict() if row.error else None,
            )
            for row in result.results
        ]
    )


