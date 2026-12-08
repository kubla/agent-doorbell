"""Configuration loading and file permission checks."""

import os
import tomllib
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .model import ChannelRef, Config, DataType, Secret, UserId


class ConfigError(ValueError):
    pass


def load_config(path: Path | None, env: Mapping[str, str]) -> Config:
    if path is None:
        path = Path(env.get("DOORBELL_CONFIG", "~/.config/doorbell/config.toml"))

    try:
        with path.expanduser().open("rb") as config_file:
            if os.fstat(config_file.fileno()).st_mode & 0o077:
                raise ConfigError("Config file permissions must deny group and world access")
            config = tomllib.load(config_file)
    except OSError:
        raise ConfigError("Cannot read config file") from None
    except (tomllib.TOMLDecodeError, UnicodeError):
        raise ConfigError("Invalid TOML config") from None

    wake = config.get("wake", {})
    wake_url = env.get("DOORBELL_WAKE_URL", wake.get("url", ""))
    try:
        url = urlsplit(wake_url) if isinstance(wake_url, str) else None
    except ValueError:
        url = None
    if not url or not url.hostname or (
        url.scheme != "https" and not (
            url.scheme == "http" and env.get("DOORBELL_TESTING") == "1"
        )
    ):
        raise ConfigError("Wake URL must be an HTTPS URL")

    auth = wake.get("auth", "github-hmac")
    if auth not in ("github-hmac", "bearer"):
        raise ConfigError("Unknown wake auth")

    secret = env.get(wake.get("secret_env", "DOORBELL_WAKE_SECRET"), "")
    if not 24 <= len(secret) <= 256:
        raise ConfigError("Wake secret must contain 24 to 256 characters")

    agent_names = config.get("agent_names", [])
    if not isinstance(agent_names, list) or not agent_names or not all(
        isinstance(name, str) for name in agent_names
    ):
        raise ConfigError("agent_names must be a nonempty list of strings")

    return Config(
        wake_url=wake_url,
        auth=auth,
        secret=Secret(secret),
        agent_names=tuple(agent_names),
        pins=frozenset(
            ChannelRef(UserId(peer["fulcra_userid"]), DataType(peer["data_type"]))
            for peer in config.get("peers", [])
        ),
        fulcra_cmd=tuple(config.get("fulcra", {}).get("cmd", ["uvx", "fulcra-api@0.1.62"])),
        state_dir=Path(env.get(
            "DOORBELL_STATE_DIR", config.get("state_dir", "~/.local/state/doorbell")
        )).expanduser(),
    )
