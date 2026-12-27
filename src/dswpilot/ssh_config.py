"""Safe, idempotent ~/.ssh/config management with fenced blocks, diffs, and backups."""
from __future__ import annotations

import difflib
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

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
_BEGIN_LINE_RE = re.compile(
    rf"^{re.escape(_BEGIN_PREFIX)}([A-Za-z0-9._-]+){re.escape(_BEGIN_SUFFIX)}$"
)
_END_LINE_RE = re.compile(
    rf"^{re.escape(_END_PREFIX)}([A-Za-z0-9._-]+){re.escape(_END_SUFFIX)}$"
)
_HOST_LINE_RE = re.compile(r"(?i)^\s*Host(?:\s+|=)(.+?)\s*$")
_MATCH_LINE_RE = re.compile(r"(?i)^\s*Match(?:\s+|=)(.+?)\s*$")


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
    host_aliases: tuple[str, ...] = ()

    def resolved_aliases(self) -> tuple[str, ...]:
        raw_list = self.host_aliases if self.host_aliases else (self.alias,)
        seen: set[str] = set()
        out: list[str] = []
        for tok in raw_list:
            clean = validate_alias(tok)
            if clean not in seen:
                seen.add(clean)
                out.append(clean)
        return tuple(out)


@dataclass(frozen=True)
class HostBlockMatch:
    managed: bool
    managed_key: str
    tokens: tuple[str, ...]
    matched_tokens: tuple[str, ...]
    start_line: int
    end_line: int
    start_offset: int
    end_offset: int
    raw_text: str


@dataclass(frozen=True)
class SshConfigPlan:
    action: Literal["unchanged", "created", "updated", "replaced"]
    block_key: str
    host_aliases: tuple[str, ...]
    new_text: str
    diff_lines: list[str]
    managed_matches: tuple[HostBlockMatch, ...]
    unmanaged_matches: tuple[HostBlockMatch, ...]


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


def suggest_aliases(instance_name: str, instance_id: str) -> tuple[str, ...]:
    """Return deduplicated (original-case, lowercase) SSH host aliases for an instance."""
    raw = (instance_name or instance_id).strip()
    orig = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-._")
    if not orig or not _ALIAS_RE.fullmatch(orig):
        orig = instance_id
    lower = orig.lower()
    if orig != lower:
        return (orig, lower)
    return (lower,)


def parse_aliases_input(raw: str, *, include_lowercase: bool = True) -> tuple[str, ...]:
    """Validate space-separated SSH host aliases, optionally appending lowercase variants."""
    tokens = [tok for tok in raw.strip().split() if tok]
    if not tokens:
        raise SshError("SSH 别名不能为空。")
    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        clean = validate_alias(tok)
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    if include_lowercase:
        for tok in list(out):
            low = tok.lower()
            if low not in seen:
                seen.add(low)
                out.append(low)
    return tuple(out)


def _format_ssh_option_path(path: Path) -> str:
    text = str(path.expanduser().resolve())
    if any(ch in text for ch in ("\n", "\r", "\0", '"')):
        raise SshError(f"Unsafe characters in path for ~/.ssh/config: {text!r}")
    escaped = text.replace("%", "%%")
    if any(ch.isspace() for ch in escaped):
        return f'"{escaped}"'
    return escaped


def render_managed_block(entry: SshHostEntry) -> str:
    block_key = validate_alias(entry.alias)
    aliases = entry.resolved_aliases()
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
    host_line = " ".join(aliases)
    lines = [
        f"{_BEGIN_PREFIX}{block_key}{_BEGIN_SUFFIX}",
        f"Host {host_line}",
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
            f"{_END_PREFIX}{block_key}{_END_SUFFIX}",
        ]
    )
    return "\n".join(lines)


def _extract_directive(block_body: str, directive: str) -> str:
    m = re.search(rf"(?im)^\s*{re.escape(directive)}\s+(.+?)\s*$", block_body)
    return m.group(1).strip() if m else ""


def _parse_host_blocks(text: str) -> list[HostBlockMatch]:
    """Parse both dswpilot-managed and unmanaged Host blocks with exact line/char spans."""
    raw_lines = text.splitlines(keepends=True)
    if not raw_lines:
        return []

    line_starts: list[int] = []
    pos = 0
    for ln in raw_lines:
        line_starts.append(pos)
        pos += len(ln)

    def _span(s_idx: int, e_idx_excl: int) -> tuple[int, int, int, int, str]:
        start_off = line_starts[s_idx]
        end_off = line_starts[e_idx_excl] if e_idx_excl < len(raw_lines) else len(text)
        return s_idx + 1, e_idx_excl, start_off, end_off, text[start_off:end_off]

    blocks: list[HostBlockMatch] = []
    i = 0
    n = len(raw_lines)
    while i < n:
        stripped = raw_lines[i].strip()
        bm = _BEGIN_LINE_RE.match(stripped)
        if bm:
            key = bm.group(1)
            end_idx = i + 1
            while end_idx < n:
                em = _END_LINE_RE.match(raw_lines[end_idx].strip())
                if em and em.group(1) == key:
                    end_idx += 1
                    break
                end_idx += 1
            sl, el, so, eo, raw_block = _span(i, end_idx)
            tokens: tuple[str, ...] = ()
            for sub in raw_lines[i:end_idx]:
                hm = _HOST_LINE_RE.match(sub.strip())
                if hm:
                    tokens = tuple(hm.group(1).split())
                    break
            blocks.append(
                HostBlockMatch(
                    managed=True,
                    managed_key=key,
                    tokens=tokens or (key,),
                    matched_tokens=(),
                    start_line=sl,
                    end_line=el,
                    start_offset=so,
                    end_offset=eo,
                    raw_text=raw_block,
                )
            )
            i = end_idx
            continue

        if stripped and not stripped.startswith("#"):
            hm = _HOST_LINE_RE.match(stripped)
            if hm:
                tokens = tuple(hm.group(1).split())
                end_idx = i + 1
                while end_idx < n:
                    nxt = raw_lines[end_idx].strip()
                    if _BEGIN_LINE_RE.match(nxt):
                        break
                    if (
                        nxt
                        and not nxt.startswith("#")
                        and (_HOST_LINE_RE.match(nxt) or _MATCH_LINE_RE.match(nxt))
                    ):
                        break
                    end_idx += 1
                # Exclude trailing blank lines or trailing comments belonging to the next block.
                trimmed_end = end_idx
                while trimmed_end > i + 1 and not raw_lines[trimmed_end - 1].strip():
                    trimmed_end -= 1
                sl, el, so, eo, raw_block = _span(i, trimmed_end)
                blocks.append(
                    HostBlockMatch(
                        managed=False,
                        managed_key="",
                        tokens=tokens,
                        matched_tokens=(),
                        start_line=sl,
                        end_line=el,
                        start_offset=so,
                        end_offset=eo,
                        raw_text=raw_block,
                    )
                )
                i = end_idx
                continue

        i += 1
    return blocks


def _is_literal_host_token(token: str) -> bool:
    return not any(ch in token for ch in ("*", "?", "!"))


def find_matching_hosts(
    aliases: Sequence[str],
    config_path: Path | None = None,
) -> list[HostBlockMatch]:
    """Find managed and unmanaged Host blocks matching any alias (case-insensitive)."""
    path = config_path or ssh_config_file()
    if not path.is_file():
        return []
    targets_lower = {a.strip().lower() for a in aliases if a.strip()}
    if not targets_lower:
        return []

    text = path.read_text(encoding="utf-8")
    matches: list[HostBlockMatch] = []
    for blk in _parse_host_blocks(text):
        hit = tuple(
            tok
            for tok in blk.tokens
            if _is_literal_host_token(tok) and tok.lower() in targets_lower
        )
        key_hit = blk.managed and blk.managed_key.lower() in targets_lower
        if hit or key_hit:
            matches.append(
                HostBlockMatch(
                    managed=blk.managed,
                    managed_key=blk.managed_key,
                    tokens=blk.tokens,
                    matched_tokens=hit or ((blk.managed_key,) if key_hit else ()),
                    start_line=blk.start_line,
                    end_line=blk.end_line,
                    start_offset=blk.start_offset,
                    end_offset=blk.end_offset,
                    raw_text=blk.raw_text,
                )
            )
    return matches


def list_managed_hosts(config_path: Path | None = None) -> list[dict[str, str]]:
    """Return metadata for all dswpilot-managed Host blocks in ~/.ssh/config."""
    path = config_path or ssh_config_file()
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    out: list[dict[str, str]] = []
    for blk in _parse_host_blocks(text):
        if not blk.managed:
            continue
        body = blk.raw_text
        host_name = _extract_directive(body, "HostName")
        identity = _extract_directive(body, "IdentityFile")
        region_m = re.search(r"\bconnect\s+-r\s+(\S+)", body)
        out.append(
            {
                "alias": blk.managed_key,
                "host_patterns": " ".join(blk.tokens),
                "instance_id": host_name,
                "region": region_m.group(1) if region_m else "",
                "identity_file": identity.strip('"'),
            }
        )
    return out


def has_unmanaged_host(alias: str, config_path: Path | None = None) -> bool:
    """Check whether `alias` exists outside dswpilot-managed blocks (case-insensitive)."""
    return any(not m.managed for m in find_matching_hosts([alias], config_path=config_path))


def _strip_tokens_from_unmanaged_block(raw_block: str, drop_lower: set[str]) -> str:
    """Remove only matching host tokens from a multi-host unmanaged block, preserving others."""
    lines = raw_block.splitlines(keepends=True)
    if not lines:
        return raw_block
    first = lines[0]
    m = re.match(r"^(\s*Host(?:\s+|=))(.+?)(\r?\n?)$", first, flags=re.IGNORECASE)
    if not m:
        return raw_block
    prefix, rest, nl = m.group(1), m.group(2), m.group(3)
    remaining = [
        tok
        for tok in rest.split()
        if not (_is_literal_host_token(tok) and tok.lower() in drop_lower)
    ]
    if not remaining:
        return ""
    lines[0] = f"{prefix}{' '.join(remaining)}{nl}"
    return "".join(lines)


def _normalize_spacing(text: str) -> str:
    cleaned = re.sub(r"\n{3,}", "\n\n", text).lstrip("\n")
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    return cleaned


def plan_ssh_host_change(
    entry: SshHostEntry,
    *,
    replace_unmanaged: bool = False,
    config_path: Path | None = None,
) -> SshConfigPlan:
    """Compute the exact ~/.ssh/config edit plan and unified diff without writing to disk."""
    block_key = validate_alias(entry.alias)
    aliases = entry.resolved_aliases()
    path = config_path or ssh_config_file()
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    block = render_managed_block(entry) + "\n"

    all_matches = find_matching_hosts((block_key, *aliases), config_path=path)
    managed_matches = tuple(m for m in all_matches if m.managed)
    unmanaged_matches = tuple(m for m in all_matches if not m.managed)

    targets_lower = {a.lower() for a in (block_key, *aliases)}
    replacements: list[tuple[int, int, str]] = []
    inserted = False
    action: Literal["unchanged", "created", "updated", "replaced"]

    if replace_unmanaged and unmanaged_matches:
        for um in unmanaged_matches:
            remaining = [
                tok
                for tok in um.tokens
                if not (_is_literal_host_token(tok) and tok.lower() in targets_lower)
            ]
            if not remaining:
                if not inserted:
                    replacements.append((um.start_offset, um.end_offset, block))
                    inserted = True
                else:
                    replacements.append((um.start_offset, um.end_offset, ""))
            else:
                shrunk = _strip_tokens_from_unmanaged_block(um.raw_text, targets_lower)
                if not inserted:
                    sep = "\n" if shrunk.endswith("\n") else "\n\n"
                    replacements.append((um.start_offset, um.end_offset, f"{shrunk}{sep}{block}"))
                    inserted = True
                else:
                    replacements.append((um.start_offset, um.end_offset, shrunk))
        for mm in managed_matches:
            replacements.append((mm.start_offset, mm.end_offset, ""))
        action = "replaced"
    elif managed_matches:
        first_mm = managed_matches[0]
        replacements.append((first_mm.start_offset, first_mm.end_offset, block))
        for extra_mm in managed_matches[1:]:
            replacements.append((extra_mm.start_offset, extra_mm.end_offset, ""))
        inserted = True
        action = "updated"
    else:
        action = "created"

    if replacements:
        new_text = existing
        for start_off, end_off, rep in sorted(replacements, key=lambda r: r[0], reverse=True):
            new_text = f"{new_text[:start_off]}{rep}{new_text[end_off:]}"
        new_text = _normalize_spacing(new_text)
    else:
        sep = (
            ""
            if (not existing or existing.endswith("\n\n"))
            else ("\n" if existing.endswith("\n") else "\n\n")
        )
        new_text = f"{existing}{sep}{block}"

    if new_text == existing:
        action = "unchanged"
        diff_lines: list[str] = []
    else:
        diff_lines = list(
            difflib.unified_diff(
                existing.splitlines(),
                new_text.splitlines(),
                fromfile=f"{path} (当前)",
                tofile=f"{path} (修改后)",
                lineterm="",
                n=3,
            )
        )

    return SshConfigPlan(
        action=action,
        block_key=block_key,
        host_aliases=aliases,
        new_text=new_text,
        diff_lines=diff_lines,
        managed_matches=managed_matches,
        unmanaged_matches=unmanaged_matches,
    )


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


def apply_ssh_config_plan(
    plan: SshConfigPlan,
    *,
    config_path: Path | None = None,
) -> tuple[str, Path | None]:
    """Write a computed SshConfigPlan atomically; no-op when action == 'unchanged'."""
    if plan.action == "unchanged":
        return "unchanged", None
    path = config_path or ssh_config_file()
    backup = _write_config_atomic(path, plan.new_text)
    return plan.action, backup


def upsert_ssh_host(
    entry: SshHostEntry,
    *,
    replace_unmanaged: bool = False,
    config_path: Path | None = None,
) -> tuple[str, Path | None]:
    """Insert, update, or replace a dswpilot-managed Host block in ~/.ssh/config.

    Returns (action: 'created' | 'updated' | 'replaced' | 'unchanged', backup_path_or_none).
    """
    plan = plan_ssh_host_change(
        entry,
        replace_unmanaged=replace_unmanaged,
        config_path=config_path,
    )
    return apply_ssh_config_plan(plan, config_path=config_path)


def remove_ssh_host(
    alias: str,
    *,
    config_path: Path | None = None,
) -> tuple[bool, Path | None]:
    """Remove a dswpilot-managed Host block (by key or host alias, case-insensitive)."""
    clean = validate_alias(alias)
    path = config_path or ssh_config_file()
    if not path.is_file():
        return False, None
    existing = path.read_text(encoding="utf-8")
    matches = [m for m in find_matching_hosts([clean], config_path=path) if m.managed]
    if not matches:
        return False, None
    target = matches[0]
    new_text = _normalize_spacing(f"{existing[:target.start_offset]}{existing[target.end_offset:]}")
    backup = _write_config_atomic(path, new_text)
    return True, backup
