from collections.abc import Mapping
from dataclasses import dataclass, field

from .errors import OperationError


@dataclass(frozen=True)
class EnvSecret:
    name: str


@dataclass(frozen=True)
class SecretValue:
    value: str = field(repr=False)

    def __repr__(self) -> str:
        return "SecretValue(<redacted>)"


def resolve_secret(
    reference: EnvSecret | SecretValue, environment: Mapping[str, str]
) -> SecretValue:
    if isinstance(reference, SecretValue):
        return reference
    value = environment.get(reference.name)
    if value is None or not value:
        raise OperationError("SECRET_UNAVAILABLE", "A required secret is unavailable")
    return SecretValue(value)
