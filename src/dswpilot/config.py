"""Profile configuration and synchronized 0600 proxyclient credential storage."""
from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from dswpilot.errors import ConfigError
from dswpilot.paths import (
    config_dir,
    config_file,
    proxyclient_cred_file,
    validate_profile_name,
)

DEFAULT_PROFILE = "default"
CONFIG_SCHEMA_VERSION = 1

COMMON_REGIONS: tuple[tuple[str, str], ...] = (
    ("cn-beijing", "华北2（北京）"),
    ("cn-shanghai", "华东2（上海）"),
    ("cn-hangzhou", "华东1（杭州）"),
    ("cn-shenzhen", "华南1（深圳）"),
    ("cn-wulanchabu", "华北6（乌兰察布）"),
    ("cn-hongkong", "中国香港"),
    ("ap-southeast-1", "新加坡"),
)


@dataclass
class ProfileConfig:
    name: str
    region: str
    access_key_id: str
    access_key_secret: str
    workspace_id: str = ""
    workspace_name: str = ""
    sts_token: str = ""
    proxy: str = ""
    default_identity_file: str = ""
    proxyclient_path: str = ""

    def effective_proxy(self) -> str:
        env_proxy = (os.environ.get("DSWPILOT_PROXY") or "").strip()
        return env_proxy or self.proxy.strip()

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, object]) -> ProfileConfig:
        region = str(raw.get("region") or "").strip()
        ak = str(raw.get("access_key_id") or "").strip()
        sk = str(raw.get("access_key_secret") or "").strip()
        if not region or not ak or not sk:
            raise ConfigError(
                f"Profile {name!r} is incomplete (requires region, access_key_id, access_key_secret)."
            )
        return cls(
            name=name,
            region=region,
            access_key_id=ak,
            access_key_secret=sk,
            workspace_id=str(raw.get("workspace_id") or "").strip(),
            workspace_name=str(raw.get("workspace_name") or "").strip(),
            sts_token=str(raw.get("sts_token") or "").strip(),
            proxy=str(raw.get("proxy") or "").strip(),
            default_identity_file=str(raw.get("default_identity_file") or "").strip(),
            proxyclient_path=str(raw.get("proxyclient_path") or "").strip(),
        )


def mask_access_key(access_key_id: str) -> str:
    ak = access_key_id.strip()
    if len(ak) <= 8:
        return "*" * len(ak)
    return f"{ak[:4]}****{ak[-4:]}"


def write_secret_text_atomic(path: Path, content: str) -> None:
    """Atomically write sensitive text with strict 0700 parent dir and 0600 file permissions."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def write_secret_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    """Atomically write JSON with strict 0700 parent dir and 0600 file permissions."""
    write_secret_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def verify_secret_file(path: Path) -> None:
    """Verify a credential file is a regular file owned by current user with 0600 mode."""
    if not path.exists():
        raise ConfigError(f"Configuration file not found: {path}. Run `dswpilot init` first.")
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"Configuration path must be a regular file: {path}")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise ConfigError(f"Configuration file is not owned by the current user: {path}")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        raise ConfigError(
            f"Insecure permissions ({oct(mode)}) on {path}. Fix with: chmod 600 {path}"
        )


def _read_store_raw() -> dict[str, object]:
    path = config_file()
    verify_secret_file(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Failed to parse configuration file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Malformed configuration file: {path}")
    return data


def config_exists() -> bool:
    return config_file().exists()


def list_profiles() -> tuple[str, list[str]]:
    if not config_exists():
        return DEFAULT_PROFILE, []
    data = _read_store_raw()
    current = str(data.get("current") or DEFAULT_PROFILE)
    profiles = data.get("profiles")
    if not isinstance(profiles, dict):
        return current, []
    return current, sorted(str(k) for k in profiles)


def format_proxyclient_toml(profile: ProfileConfig) -> str:
    """Render official Aliyun `proxyclient connect` TOML credential format.

    Note: `proxyclient connect -c <file>` always parses the credential file as TOML
    regardless of filename extension. `json.dumps` produces valid TOML basic strings.
    """
    return (
        f"accesskeyid = {json.dumps(profile.access_key_id)}\n"
        f"accesskeysecret = {json.dumps(profile.access_key_secret)}\n"
        f"regionid = {json.dumps(profile.region)}\n"
        f"ststoken = {json.dumps(profile.sts_token)}\n"
    )


def sync_proxyclient_credentials(profile: ProfileConfig) -> Path:
    """Write official Aliyun proxyclient TOML credential file with strict 0600 permissions.

    Unlike `proxyclient config` (which defaults to 0644), dswpilot enforces 0600.
    Also updates any legacy `proxyclient.<profile>.json` file in-place with TOML so
    existing `~/.ssh/config` entries written by v0.1.x–v0.2.0 work immediately.
    """
    cred_path = proxyclient_cred_file(profile.name)
    toml_text = format_proxyclient_toml(profile)
    write_secret_text_atomic(cred_path, toml_text)

    legacy_path = cred_path.with_suffix(".json")
    if legacy_path.is_file():
        write_secret_text_atomic(legacy_path, toml_text)

    return cred_path


def load_profile(profile_name: str | None = None) -> ProfileConfig:
    data = _read_store_raw()
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ConfigError("No saved profiles found. Run `dswpilot init` first.")

    selected = (
        profile_name
        or (os.environ.get("DSWPILOT_PROFILE") or "").strip()
        or str(data.get("current") or DEFAULT_PROFILE)
    )
    validate_profile_name(selected)
    raw_profile = profiles.get(selected)
    if not isinstance(raw_profile, dict):
        available = ", ".join(sorted(str(k) for k in profiles))
        raise ConfigError(f"Profile {selected!r} not found. Available profiles: {available}")
    return ProfileConfig.from_dict(selected, raw_profile)


def save_profile(profile: ProfileConfig, *, set_current: bool = True) -> tuple[Path, Path]:
    """Persist a profile into config.json and sync its proxyclient credential file."""
    validate_profile_name(profile.name)
    cdir = config_dir()
    cdir.mkdir(mode=0o700, parents=True, exist_ok=True)

    if config_exists():
        data = _read_store_raw()
    else:
        data = {"version": CONFIG_SCHEMA_VERSION, "current": profile.name, "profiles": {}}

    profiles = data.get("profiles")
    if not isinstance(profiles, dict):
        profiles = {}
        data["profiles"] = profiles

    stored = profile.to_dict()
    stored.pop("name", None)
    profiles[profile.name] = stored
    data["version"] = CONFIG_SCHEMA_VERSION
    if set_current or not data.get("current"):
        data["current"] = profile.name

    cfg_path = config_file()
    write_secret_json_atomic(cfg_path, data)
    cred_path = sync_proxyclient_credentials(profile)
    return cfg_path, cred_path
