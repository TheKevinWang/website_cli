import dataclasses
import enum
import json
from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path

from .secrets import EnvSecret, SecretValue


def serialize(value: object) -> object:
    if isinstance(value, (SecretValue, EnvSecret)):
        return "<redacted>"
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: serialize(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(k): serialize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [serialize(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, enum.Enum):
        return serialize(value.value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"No serializer for {type(value).__name__}")


def dumps(value: object) -> str:
    return json.dumps(serialize(value), ensure_ascii=False, allow_nan=False)
