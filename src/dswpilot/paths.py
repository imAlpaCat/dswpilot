"""XDG-compliant local paths with environment variable overrides for testing."""
from __future__ import annotations

import os
import re
from pathlib import Path

from dswpilot.errors import ConfigError

APP_NAME = "dswpilot"
_SAFE_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_profile_name(profile: str) -> str:
    if not _SAFE_PROFILE_RE.fullmatch(profile):
        raise ConfigError(
            f"Invalid profile name {profile!r}: use 1-64 characters of [A-Za-z0-9._-]."
        )
    return profile


def config_dir() -> Path:
    override = os.environ.get("DSWPILOT_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / APP_NAME


def data_dir() -> Path:
    override = os.environ.get("DSWPILOT_DATA_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / APP_NAME


def state_dir() -> Path:
    override = os.environ.get("DSWPILOT_STATE_DIR")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / APP_NAME


def config_file() -> Path:
    return config_dir() / "config.json"


def proxyclient_cred_file(profile: str) -> Path:
    safe = validate_profile_name(profile)
    return config_dir() / f"proxyclient.{safe}.toml"


def managed_proxyclient_path() -> Path:
    return data_dir() / "bin" / "proxyclient"


def known_hosts_file() -> Path:
    return state_dir() / "known_hosts"


def queue_dir() -> Path:
    return state_dir() / "queues"


def locks_dir() -> Path:
    return state_dir() / "locks"


def ssh_dir() -> Path:
    override = os.environ.get("DSWPILOT_SSH_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".ssh"


def ssh_config_file() -> Path:
    return ssh_dir() / "config"
