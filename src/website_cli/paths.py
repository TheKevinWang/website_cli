import hashlib
import os
from collections.abc import Mapping
from pathlib import Path

from platformdirs import user_config_dir, user_data_dir


def data_dir(environment: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    default = user_data_dir("website-cli-public", appauthor=False)
    return Path(env.get("WEBSITE_CLI_DATA_DIR", default))


def config_path(environment: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environment is None else environment
    return Path(
        env.get(
            "WEBSITE_CLI_CONFIG",
            str(
                Path(user_config_dir("website-cli-public", appauthor=False, roaming=True))
                / "config.toml"
            ),
        )
    )


def safe_component(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()
