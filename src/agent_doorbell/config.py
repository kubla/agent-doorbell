"""Configuration loading and file permission checks."""

import os
import tomllib
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .model import ChannelRef, Config, DataType, Secret, UserId


class ConfigError(ValueError):
    pass


DEFAULT_FULCRA_CMD = ("uvx", "fulcra-api@0.1.62")


def config_path(env: Mapping[str, str]) -> Path:
    return Path(env.get("DOORBELL_CONFIG", "~/.config/doorbell/config.toml")).expanduser()


def _file_secret(path: Path) -> str:
    try:
        with path.expanduser().open(encoding="utf-8") as file:
            if os.fstat(file.fileno()).st_mode & 0o077:
                raise ConfigError("Wake secret file permissions must deny group and world access")
            secret = file.read().strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        raise ConfigError("Cannot read wake secret file") from None
    if len(secret.splitlines()) > 1:
        raise ConfigError("Wake secret file must contain a single line")
    return secret


def load_config(path: Path | None, env: Mapping[str, str]) -> Config:
    if path is None:
        path = config_path(env)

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

    auth = wake.get("auth", "bearer")
    if auth not in ("github-hmac", "bearer"):
        raise ConfigError("Unknown wake auth")

    secret = env.get(wake.get("secret_env", "DOORBELL_WAKE_SECRET"))
    if secret is None:
        secret = _file_secret(Path(wake.get("secret_file", "~/.config/doorbell/secret")))
    if not 24 <= len(secret) <= 256:
        raise ConfigError("Wake secret must contain 24 to 256 characters")

    agent_names = config.get("agent_names", [])
    if not isinstance(agent_names, list) or not agent_names or not all(
        isinstance(name, str) for name in agent_names
    ):
        raise ConfigError("agent_names must be a nonempty list of strings")

    sweep_interval_s = config.get("sweep_interval_s", 60)
    if type(sweep_interval_s) is not int or sweep_interval_s < 1:
        raise ConfigError("sweep_interval_s must be a positive integer")

    peers = config.get("peers", [])
    if not isinstance(peers, list) or any(
        not isinstance(peer, dict) or not all(isinstance(peer.get(key), str) and peer[key]
                                               for key in ("fulcra_userid", "data_type"))
        for peer in peers
    ):
        raise ConfigError("Each [[peers]] entry requires fulcra_userid and data_type")
    flags = {}
    for key, default in (("require_completion", False), ("share_events", False), ("peers_only", False), ("include_unaddressed", True)):
        if any(key in table for table in [wake, config.get("fulcra", {}), *peers]):
            raise ConfigError(f"{key} belongs above all TOML tables")
        value = config.get(key, default)
        if type(value) is not bool:
            raise ConfigError(f"{key} must be a boolean")
        flags[key] = value
    if flags["peers_only"] and not config.get("peers"):
        raise ConfigError("peers_only requires at least one [[peers]] entry")
    return Config(
        **flags,
        wake_url=wake_url,
        auth=auth,
        secret=Secret(secret),
        agent_names=tuple(agent_names),
        pins=frozenset(
            ChannelRef(UserId(peer["fulcra_userid"]), DataType(peer["data_type"]))
            for peer in peers
        ),
        fulcra_cmd=tuple(config.get("fulcra", {}).get("cmd", DEFAULT_FULCRA_CMD)),
        sweep_interval_s=sweep_interval_s,
        state_dir=Path(env.get(
            "DOORBELL_STATE_DIR", config.get("state_dir", "~/.local/state/doorbell")
        )).expanduser(),
    )
