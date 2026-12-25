"""Safe, idempotent ~/.ssh/config management with fenced blocks and backups."""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from dswpilot.errors import SshError
from dswpilot.paths import known_hosts_file, ssh_config_file
from dswpilot.proxyclient import build_proxy_command

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_INSTANCE_ID_RE = re.compile(r"^dsw-[A-Za-z0-9]+$")
_BEGIN_PREFIX = "# >>> dswpilot managed: "
_BEGIN_SUFFIX = " >>>"
_END_PREFIX = "# <<< dswpilot managed: "
_END_SUFFIX = " <<<"


@dataclass(frozen=True)
class SshHostEntry:
    alias: str
    instance_id: str
    region: str
    proxyclient_bin: Path
    cred_path: Path
    identity_file: Path | None = None
    user: str = "root"
    bypass_env_proxy: bool = True
    known_hosts: Path | None = None


def validate_alias(alias: str) -> str:
    clean = alias.strip()
    if not _ALIAS_RE.fullmatch(clean):
        raise SshError(
            f"Invalid SSH alias {alias!r}: use 1-64 characters of [A-Za-z0-9._-] without spaces or wildcards."
        )
    return clean


def suggest_alias(instance_name: str, instance_id: str) -> str:
    """Generate a clean lowercase SSH alias (avoids OpenSSH Host case-sensitivity pitfalls)."""
    raw = (instance_name or instance_id).strip().lower()
    normalized = re.sub(r"[^a-z0-9._-]+", "-", raw).strip("-._")
    if normalized and _ALIAS_RE.fullmatch(normalized):
        return normalized
    return instance_id.lower()


def _format_ssh_option_path(path: Path) -> str:
    text = str(path.expanduser().resolve())
    if any(ch in text for ch in ("\n", "\r", "\0", '"')):
        raise SshError(f"Unsafe characters in path for ~/.ssh/config: {text!r}")
    escaped = text.replace("%", "%%")
    if any(ch.isspace() for ch in escaped):
        return f'"{escaped}"'
    return escaped


def render_managed_block(entry: SshHostEntry) -> str:
    alias = validate_alias(entry.alias)
    if not _USER_RE.fullmatch(entry.user):
        raise SshError(f"Invalid SSH user {entry.user!r}")
    if not _INSTANCE_ID_RE.fullmatch(entry.instance_id):
        raise SshError(f"Invalid DSW InstanceId {entry.instance_id!r}")
    kh = entry.known_hosts or known_hosts_file()
    proxy_cmd = build_proxy_command(
        proxyclient_bin=entry.proxyclient_bin,
        region=entry.region,
        instance_id=entry.instance_id,
        cred_path=entry.cred_path,
        bypass_env_proxy=entry.bypass_env_proxy,
    )
    lines = [
        f"{_BEGIN_PREFIX}{alias}{_BEGIN_SUFFIX}",
        f"Host {alias}",
        f"    HostName {entry.instance_id}",
        f"    User {entry.user}",
    ]
    if entry.identity_file is not None:
        lines.append(f"    IdentityFile {_format_ssh_option_path(entry.identity_file)}")
        lines.append("    IdentitiesOnly yes")
    lines.extend(
        [
            f"    HostKeyAlias {entry.instance_id}",
            f"    UserKnownHostsFile {_format_ssh_option_path(kh)}",
            "    ServerAliveInterval 30",
            "    ServerAliveCountMax 3",
            "    UpdateHostKeys no",
            f"    ProxyCommand {proxy_cmd}",
            f"{_END_PREFIX}{alias}{_END_SUFFIX}",
        ]
    )
    return "\n".join(lines)


def _block_pattern(alias: str) -> re.Pattern[str]:
    esc = re.escape(alias)
    return re.compile(
        rf"(?m)^{re.escape(_BEGIN_PREFIX)}{esc}{re.escape(_BEGIN_SUFFIX)}\n.*?"
        rf"^{re.escape(_END_PREFIX)}{esc}{re.escape(_END_SUFFIX)}\n?",
        re.DOTALL,
    )


def list_managed_hosts(config_path: Path | None = None) -> list[dict[str, str]]:
    """Return metadata for all dswpilot-managed Host blocks in ~/.ssh/config."""
    path = config_path or ssh_config_file()
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"(?m)^{re.escape(_BEGIN_PREFIX)}([A-Za-z0-9._-]+){re.escape(_BEGIN_SUFFIX)}\n(.*?)"
        rf"^{re.escape(_END_PREFIX)}\1{re.escape(_END_SUFFIX)}",
        re.DOTALL,
    )
    out: list[dict[str, str]] = []
    for match in pattern.finditer(text):
        alias = match.group(1)
        body = match.group(2)
        host_name = _extract_directive(body, "HostName")
        identity = _extract_directive(body, "IdentityFile")
        region_m = re.search(r"\bconnect\s+-r\s+(\S+)", body)
        out.append(
            {
                "alias": alias,
                "instance_id": host_name,
                "region": region_m.group(1) if region_m else "",
                "identity_file": identity.strip('"'),
            }
        )
    return out


def _extract_directive(block_body: str, directive: str) -> str:
    m = re.search(rf"(?im)^\s*{re.escape(directive)}\s+(.+?)\s*$", block_body)
    return m.group(1).strip() if m else ""


def has_unmanaged_host(alias: str, config_path: Path | None = None) -> bool:
    """Check whether `alias` already exists in ~/.ssh/config outside dswpilot-managed blocks."""
    path = config_path or ssh_config_file()
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    stripped = re.sub(
        rf"(?ms)^{re.escape(_BEGIN_PREFIX)}([A-Za-z0-9._-]+){re.escape(_BEGIN_SUFFIX)}\n.*?"
        rf"^{re.escape(_END_PREFIX)}\1{re.escape(_END_SUFFIX)}\n?",
        "",
        text,
    )
    for line in stripped.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"(?i)^Host(?:\s+|=)(.+)$", s)
        if m:
            tokens = m.group(1).split()
            if alias in tokens:
                return True
    return False


def _write_config_atomic(path: Path, content: str) -> Path | None:
    # Preserve symlink targets (e.g. dotfiles managers) while keeping real file atomic.
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)

    backup_path: Path | None = None
    if target.exists():
        backup_path = target.with_name(f"{target.name}.dswpilot.bak")
        bfd, btmp_name = tempfile.mkstemp(prefix=f".{backup_path.name}.", dir=target.parent)
        btmp = Path(btmp_name)
        try:
            os.fchmod(bfd, 0o600)
            with os.fdopen(bfd, "wb") as dst_fp, target.open("rb") as src_fp:
                shutil.copyfileobj(src_fp, dst_fp)
                dst_fp.flush()
            os.replace(btmp, backup_path)
            os.chmod(backup_path, 0o600)
        except Exception:
            btmp.unlink(missing_ok=True)
            raise

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return backup_path


def upsert_ssh_host(
    entry: SshHostEntry,
    *,
    config_path: Path | None = None,
) -> tuple[str, Path | None]:
    """Insert or update a dswpilot-managed Host block in ~/.ssh/config.

    Returns (action: 'created' | 'updated', backup_path_or_none).
    """
    alias = validate_alias(entry.alias)
    path = config_path or ssh_config_file()
    block = render_managed_block(entry)
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""

    pat = _block_pattern(alias)
    if pat.search(existing):
        new_text = pat.sub(lambda _m: f"{block}\n", existing, count=1)
        action = "updated"
    else:
        sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
        new_text = f"{existing}{sep}{block}\n"
        action = "created"

    backup = _write_config_atomic(path, new_text)
    return action, backup


def remove_ssh_host(
    alias: str,
    *,
    config_path: Path | None = None,
) -> tuple[bool, Path | None]:
    """Remove a dswpilot-managed Host block from ~/.ssh/config without touching user blocks."""
    clean = validate_alias(alias)
    path = config_path or ssh_config_file()
    if not path.is_file():
        return False, None
    existing = path.read_text(encoding="utf-8")
    pat = _block_pattern(clean)
    if not pat.search(existing):
        return False, None
    new_text = pat.sub("", existing, count=1)
    new_text = re.sub(r"\n{3,}", "\n\n", new_text).lstrip("\n")
    if new_text and not new_text.endswith("\n"):
        new_text += "\n"
    backup = _write_config_atomic(path, new_text)
    return True, backup
