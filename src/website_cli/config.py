import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .errors import OperationError


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_source: str = "supplied"
    proxy_source: str = "supplied"
    proxy: str | None = None
    route_intent: Literal["inherit", "direct", "proxy"] = "inherit"
    browser_backend: str = "zendriver"
    browser_kind: Literal["chrome", "camoufox"] = "chrome"
    headless: bool = True
    timeout: float = Field(default=120.0, ge=0.001, le=86400, allow_inf_nan=False)
    step_timeout: float | None = Field(default=None, ge=0.001, le=86400, allow_inf_nan=False)
    resource_lifetime: Literal["operation", "browser"] = "operation"
    concurrency: int = Field(default=1, ge=1)


class Configuration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    defaults: Settings = Field(default_factory=Settings)
    sites: dict[str, dict[str, object]] = Field(default_factory=dict)
    providers: dict[str, dict[str, object]] = Field(default_factory=dict)


def load_config(path: Path, *, required: bool = False) -> Configuration:
    if not path.exists() and not required:
        return Configuration()
    try:
        return Configuration.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, ValidationError) as exc:
        raise OperationError("INVALID_INPUT", "Invalid configuration or schema version") from exc


def resolve_settings(
    config: Configuration,
    site: str,
    *,
    explicit: Mapping[str, object] | None = None,
    environment: Mapping[str, str] | None = None,
    session: Mapping[str, object] | None = None,
) -> Settings:
    values = config.defaults.model_dump()
    values.update(
        {k: v for k, v in config.sites.get(site, {}).items() if k in Settings.model_fields}
    )
    values.update(session or {})
    for key in Settings.model_fields:
        value = (environment or {}).get("WEBSITE_CLI_" + key.upper())
        if value is not None:
            values[key] = value
    values.update({k: v for k, v in (explicit or {}).items() if v is not None})
    try:
        settings = Settings.model_validate(values)
    except ValidationError as exc:
        raise OperationError("INVALID_INPUT", "Invalid execution settings") from exc
    if session:
        for key in ("proxy", "browser_kind", "browser_backend"):
            if key in session and getattr(settings, key) != session[key]:
                raise OperationError("REBIND_REQUIRED", "Changing a bound browser requires rebind")
    return settings
