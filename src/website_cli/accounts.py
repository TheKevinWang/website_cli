import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .errors import OperationError
from .secrets import EnvSecret, SecretValue, resolve_secret


@dataclass(frozen=True)
class SuppliedAccount:
    site: str
    key: str
    login: str | None = None
    session: str | None = None
    secrets: Mapping[str, EnvSecret | SecretValue] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not self.site or not self.key or self.session == "":
            raise OperationError(
                "INVALID_INPUT", "Accounts require a site and nonempty key/session"
            )
        object.__setattr__(self, "secrets", MappingProxyType(dict(self.secrets)))

    def resolve(self, environment: Mapping[str, str]) -> "SuppliedAccount":
        return replace(
            self, secrets={k: resolve_secret(v, environment) for k, v in self.secrets.items()}
        )


class _Reference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    env: str = Field(min_length=1)


class _Account(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site: str = Field(min_length=1)
    key: str = Field(min_length=1)
    login: str | None = None
    session: str | None = Field(default=None, min_length=1)
    secrets: dict[str, _Reference] = Field(default_factory=dict)


def load_accounts(path: Path) -> list[SuppliedAccount]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = raw if isinstance(raw, list) else [raw]
        if not rows:
            raise OperationError("INVALID_INPUT", "The accounts file contains no accounts")
        models = [_Account.model_validate(row) for row in rows]
    except (OSError, ValueError, ValidationError) as exc:
        # ValidationError text contains user input, potentially plaintext passwords.
        raise OperationError("INVALID_INPUT", "Invalid accounts file") from exc
    return [
        SuppliedAccount(
            a.site, a.key, a.login, a.session, {k: EnvSecret(v.env) for k, v in a.secrets.items()}
        )
        for a in models
    ]


def validate_accounts(accounts: Sequence[SuppliedAccount], site: str) -> list[SuppliedAccount]:
    result: list[SuppliedAccount] = []
    identities: set[tuple[str, str, str]] = set()
    sessions: dict[str, str] = {}
    for account in accounts:
        if account.site != site:
            raise OperationError("INVALID_INPUT", "Account belongs to another site")
        session = (
            account.session
            or "acct-" + hashlib.sha256((site + "\0" + account.key).encode()).hexdigest()[:12]
        )
        identity = (site, account.key, session)
        if identity in identities or (session in sessions and sessions[session] != account.key):
            raise OperationError("INVALID_INPUT", "Duplicate or conflicting account session")
        identities.add(identity)
        sessions[session] = account.key
        result.append(replace(account, session=session))
    return result
