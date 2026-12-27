"""First-class companion integration with `tend` (https://github.com/imAlpaCat/tend).

Provides remote installation (with automatic China-friendly mirror fallback),
concurrent multi-node status inspection, lifecycle control, TUI attachment,
and post-queue auto-keep-warm hooks — with zero third-party Python dependencies.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dswpilot.errors import SshError
from dswpilot.proxyclient import build_ssh_argv

TEND_REPO = "imAlpaCat/tend"
TEND_REPO_URL = f"https://github.com/{TEND_REPO}"
TEND_RAW_INSTALLER_URL = f"https://raw.githubusercontent.com/{TEND_REPO}/main/scripts/install.sh"
DEFAULT_TEND_MIRROR = "https://gh-proxy.org/"
VALID_TEND_MODES: tuple[str, ...] = ("minimal_cpu", "gpu_pulse", "notify_only")

_MIRROR_URL_RE = re.compile(r"^https://[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]+$")
_FIND_TEND_SNIPPET = (
    'TEND_BIN=""; '
    'if [ -x "$HOME/.local/bin/tend" ]; then TEND_BIN="$HOME/.local/bin/tend"; '
    'elif command -v tend >/dev/null 2>&1; then TEND_BIN=$(command -v tend); fi'
)


@dataclass(frozen=True)
class TendStatusInfo:
    version: str
    state: str
    risk_level: str
    mode: str
    elapsed_secs: int
    remaining_secs: int
    window_secs: int
    pulses_today: int
    total_pulses: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "state": self.state,
            "risk_level": self.risk_level,
            "mode": self.mode,
            "elapsed_secs": self.elapsed_secs,
            "remaining_secs": self.remaining_secs,
            "window_secs": self.window_secs,
            "pulses_today": self.pulses_today,
            "total_pulses": self.total_pulses,
        }


@dataclass(frozen=True)
class TendNodeReport:
    instance_name: str
    instance_id: str
    status: TendStatusInfo | None
    installed: bool = True
    running: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.instance_name,
            "instance_id": self.instance_id,
            "installed": self.installed,
            "running": self.running,
            "error": self.error or None,
            "tend": self.status.to_dict() if self.status else None,
        }


@dataclass(frozen=True)
class TendActionResult:
    install_state: str  # 'existing' | 'installed' | 'unknown'
    daemon_state: str   # 'already_running' | 'started' | 'mode_updated' | 'unknown'
    status: TendStatusInfo | None = None
    detail: str = ""

    def describe(self) -> str:
        status_tail = ""
        if self.status is not None:
            ver_part = f"，v{self.status.version}" if self.status.version else ""
            status_tail = f"（状态={self.status.state}，模式={self.status.mode}{ver_part}）"
        if self.daemon_state == "already_running":
            return f"已检测到远端 tend 已安装且正在运行{status_tail}，未做改动（幂等跳过）"
        if self.daemon_state == "mode_updated":
            detail_part = f"：{self.detail}" if self.detail else ""
            return f"已检测到远端 tend 已在运行，已更新保活模式{detail_part}"
        if self.daemon_state == "started":
            if self.install_state == "installed":
                return "已全新安装 tend 并启动保活守护进程"
            if self.install_state == "existing":
                return "已检测到远端已安装 tend（此前未运行），本次已启动守护进程"
            return "已启动 tend 保活守护进程"
        return self.detail or "tend 已就绪"


def validate_tend_mode(mode: str) -> str:
    clean = mode.strip()
    if clean not in VALID_TEND_MODES:
        allowed = ", ".join(VALID_TEND_MODES)
        raise SshError(f"不支持的 tend 保活模式 {mode!r}，可选：{allowed}")
    return clean


def validate_tend_mirror(mirror: str) -> str:
    clean = mirror.strip()
    if not clean:
        return ""
    if not _MIRROR_URL_RE.fullmatch(clean):
        raise SshError(
            f"无效的镜像前缀 {mirror!r}：必须为不含空白或引号的 https:// URL（例如 {DEFAULT_TEND_MIRROR}）。"
        )
    return clean if clean.endswith("/") else f"{clean}/"


def build_remote_tend_install_cmd(mirror: str | None = None) -> str:
    """Build a POSIX shell command to install `tend` on a remote Linux DSW container.

    If `mirror` is omitted, tries direct GitHub first (short 8s connect timeout) and
    automatically falls back to `DEFAULT_TEND_MIRROR` for mainland China DSW instances.
    """
    if mirror:
        m = validate_tend_mirror(mirror)
        mirrored_url = f"{m}{TEND_RAW_INSTALLER_URL}"
        return (
            f"curl -fsSL --connect-timeout 15 --max-time 60 {shlex.quote(mirrored_url)} "
            f"| TEND_GITHUB_MIRROR={shlex.quote(m)} sh"
        )

    fallback_url = f"{DEFAULT_TEND_MIRROR}{TEND_RAW_INSTALLER_URL}"
    return (
        f"(curl -fsSL --connect-timeout 8 --max-time 30 {shlex.quote(TEND_RAW_INSTALLER_URL)} | sh) "
        f"|| (curl -fsSL --connect-timeout 15 --max-time 60 {shlex.quote(fallback_url)} "
        f"| TEND_GITHUB_MIRROR={shlex.quote(DEFAULT_TEND_MIRROR)} sh)"
    )


def build_remote_tend_up_cmd(
    *,
    mode: str | None = None,
    initial_pulse: bool = True,
    auto_install: bool = False,
    mirror: str | None = None,
) -> str:
    """Build an idempotent remote command to check, install (optional), and start `tend`.

    Emits structured `DSWPILOT_TEND_*` markers so the caller can report accurately
    whether tend was already installed / already running (no-op) vs newly started.
    """
    clean_mode = validate_tend_mode(mode) if mode else None
    up_args = ["up"]
    if clean_mode:
        up_args.extend(["--mode", clean_mode])
    if initial_pulse:
        up_args.append("--initial-pulse")
    up_tail = " ".join(shlex.quote(a) for a in up_args)

    if auto_install:
        install_cmd = build_remote_tend_install_cmd(mirror)
        locate_block = (
            f"{_FIND_TEND_SNIPPET}; "
            'if [ -n "$TEND_BIN" ]; then echo DSWPILOT_TEND_INSTALL=existing; '
            f'else ({install_cmd}) && {_FIND_TEND_SNIPPET} && echo DSWPILOT_TEND_INSTALL=installed; fi; '
            'if [ -z "$TEND_BIN" ]; then echo "tend install failed" >&2; exit 127; fi'
        )
    else:
        locate_block = (
            f"{_FIND_TEND_SNIPPET}; "
            'if [ -z "$TEND_BIN" ]; then exit 127; fi; '
            "echo DSWPILOT_TEND_INSTALL=existing"
        )

    if clean_mode:
        mode_pat = shlex.quote(f'"mode"[[:space:]]*:[[:space:]]*"{clean_mode}"')
        already_branch = (
            f'if printf \'%s\' "$STATUS_JSON" | grep -Eq {mode_pat}; then '
            "echo DSWPILOT_TEND_DAEMON=already_running; "
            "echo DSWPILOT_TEND_STATUS_BEGIN; printf '%s\\n' \"$STATUS_JSON\"; echo DSWPILOT_TEND_STATUS_END; "
            "else "
            f'"$TEND_BIN" mode {shlex.quote(clean_mode)} && echo DSWPILOT_TEND_DAEMON=mode_updated; '
            "fi"
        )
    else:
        already_branch = (
            "echo DSWPILOT_TEND_DAEMON=already_running; "
            "echo DSWPILOT_TEND_STATUS_BEGIN; printf '%s\\n' \"$STATUS_JSON\"; echo DSWPILOT_TEND_STATUS_END"
        )

    return (
        f"{locate_block}; "
        'if STATUS_JSON=$("$TEND_BIN" status --json 2>/dev/null); then '
        f"{already_branch}; "
        "else "
        f'"$TEND_BIN" {up_tail} && echo DSWPILOT_TEND_DAEMON=started; '
        "fi"
    )


def parse_tend_action_output(stdout: str) -> TendActionResult:
    """Parse structured `DSWPILOT_TEND_*` markers from `build_remote_tend_up_cmd` output."""
    install_state = "unknown"
    daemon_state = "unknown"
    status_info: TendStatusInfo | None = None
    in_status = False
    status_buf: list[str] = []
    plain_lines: list[str] = []

    for raw in stdout.splitlines():
        line = raw.strip()
        if line == "DSWPILOT_TEND_STATUS_BEGIN":
            in_status = True
            status_buf = []
            continue
        if line == "DSWPILOT_TEND_STATUS_END":
            in_status = False
            if status_buf:
                try:
                    status_info = parse_tend_status_json("\n".join(status_buf))
                except (ValueError, TypeError):
                    status_info = None
            continue
        if in_status:
            status_buf.append(raw)
            continue
        if line.startswith("DSWPILOT_TEND_INSTALL="):
            install_state = line.split("=", 1)[1].strip() or "unknown"
            continue
        if line.startswith("DSWPILOT_TEND_DAEMON="):
            daemon_state = line.split("=", 1)[1].strip() or "unknown"
            continue
        if line:
            plain_lines.append(line)

    detail = plain_lines[-1] if plain_lines else ""
    return TendActionResult(
        install_state=install_state,
        daemon_state=daemon_state,
        status=status_info,
        detail=detail,
    )


def build_remote_tend_stop_cmd() -> str:
    return (
        f"{_FIND_TEND_SNIPPET}; "
        'if [ -z "$TEND_BIN" ]; then exit 127; fi; '
        '"$TEND_BIN" stop'
    )


def build_remote_tend_mode_cmd(mode: str, *, temporary: bool = False) -> str:
    clean_mode = validate_tend_mode(mode)
    extra = " --temporary" if temporary else ""
    return (
        f"{_FIND_TEND_SNIPPET}; "
        'if [ -z "$TEND_BIN" ]; then exit 127; fi; '
        f'"$TEND_BIN" mode {shlex.quote(clean_mode)}{extra}'
    )


def build_remote_tend_status_cmd() -> str:
    return (
        f"{_FIND_TEND_SNIPPET}; "
        'if [ -z "$TEND_BIN" ]; then exit 127; fi; '
        '"$TEND_BIN" status --json'
    )


def parse_tend_status_json(stdout: str) -> TendStatusInfo:
    """Parse JSON output of `tend status --json` (DaemonSnapshot schema)."""
    text = stdout.strip()
    if not text:
        raise ValueError("empty tend status output")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("unexpected tend status JSON root")

    raw_idle = data.get("idle")
    idle: dict[str, Any] = raw_idle if isinstance(raw_idle, dict) else {}
    raw_pulse = data.get("pulse")
    pulse: dict[str, Any] = raw_pulse if isinstance(raw_pulse, dict) else {}

    return TendStatusInfo(
        version=str(data.get("version") or ""),
        state=str(data.get("state") or "UNKNOWN"),
        risk_level=str(idle.get("risk_level") or "UNKNOWN"),
        mode=str(pulse.get("mode") or "-"),
        elapsed_secs=int(idle.get("elapsed_secs") or 0),
        remaining_secs=int(idle.get("remaining_secs") or 0),
        window_secs=int(idle.get("window_secs") or 0),
        pulses_today=int(pulse.get("pulses_today") or 0),
        total_pulses=int(pulse.get("total_pulses") or 0),
    )


def run_remote_tend_command(
    *,
    instance_id: str,
    region: str,
    proxyclient_bin: Path,
    cred_path: Path,
    remote_cmd: str,
    identity_file: Path | None = None,
    user: str = "root",
    timeout: int = 90,
) -> tuple[int, str, str]:
    argv = build_ssh_argv(
        proxyclient_bin=proxyclient_bin,
        region=region,
        instance_id=instance_id,
        cred_path=cred_path,
        identity_file=identity_file,
        user=user,
        batch=True,
        strict_host_key="accept-new",
        connect_timeout=15,
        remote_cmd=remote_cmd,
    )
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"SSH 执行超时（>{timeout}s）"
    except OSError as exc:
        return 1, "", f"执行 ssh 失败：{exc}"
    return res.returncode, res.stdout, res.stderr


def probe_single_instance_tend(
    *,
    instance_name: str,
    instance_id: str,
    region: str,
    proxyclient_bin: Path,
    cred_path: Path,
    identity_file: Path | None = None,
    user: str = "root",
    timeout: int = 18,
) -> TendNodeReport:
    rc, stdout, stderr = run_remote_tend_command(
        instance_id=instance_id,
        region=region,
        proxyclient_bin=proxyclient_bin,
        cred_path=cred_path,
        remote_cmd=build_remote_tend_status_cmd(),
        identity_file=identity_file,
        user=user,
        timeout=timeout,
    )
    if rc == 127:
        return TendNodeReport(
            instance_name=instance_name,
            instance_id=instance_id,
            status=None,
            installed=False,
            running=False,
            error="未安装 tend（运行 dswpilot tend setup 一键部署）",
        )
    if rc != 0:
        detail = (stderr or stdout or "").strip()
        lower = detail.lower()
        if "permission denied" in lower:
            err = "SSH 免密未就绪（请先运行 dswpilot connect）"
        elif rc == 3 or '"running":false' in lower or any(
            tok in lower for tok in ("not running", "no such file", "connection refused", "socket")
        ):
            return TendNodeReport(
                instance_name=instance_name,
                instance_id=instance_id,
                status=None,
                installed=True,
                running=False,
                error="已安装但未启动（运行 dswpilot tend up 启动）",
            )
        else:
            last = detail.splitlines()[-1] if detail else f"exit code {rc}"
            err = last[:120]
        return TendNodeReport(
            instance_name=instance_name,
            instance_id=instance_id,
            status=None,
            installed=True,
            running=False,
            error=err,
        )

    try:
        info = parse_tend_status_json(stdout)
    except (ValueError, TypeError) as exc:
        return TendNodeReport(
            instance_name=instance_name,
            instance_id=instance_id,
            status=None,
            installed=True,
            running=False,
            error=f"无法解析 tend status 输出：{exc}",
        )
    return TendNodeReport(
        instance_name=instance_name,
        instance_id=instance_id,
        status=info,
        installed=True,
        running=True,
    )


def probe_instances_tend_concurrent(
    instances: list[dict[str, Any]],
    *,
    region: str,
    proxyclient_bin: Path,
    cred_path: Path,
    identity_file: Path | None = None,
    user: str = "root",
    timeout: int = 18,
) -> list[TendNodeReport]:
    if not instances:
        return []
    workers = min(8, len(instances))

    def _run(info: dict[str, Any]) -> TendNodeReport:
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        return probe_single_instance_tend(
            instance_name=name,
            instance_id=iid,
            region=region,
            proxyclient_bin=proxyclient_bin,
            cred_path=cred_path,
            identity_file=identity_file,
            user=user,
            timeout=timeout,
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_run, instances))


def build_tend_tui_ssh_argv(
    *,
    proxyclient_bin: Path,
    region: str,
    instance_id: str,
    cred_path: Path,
    identity_file: Path | None = None,
    user: str = "root",
) -> list[str]:
    remote_cmd = (
        f"{_FIND_TEND_SNIPPET}; "
        'if [ -z "$TEND_BIN" ]; then '
        'echo "远端未安装 tend，请先在本机运行: dswpilot tend setup" >&2; exit 127; fi; '
        'exec "$TEND_BIN"'
    )
    base = build_ssh_argv(
        proxyclient_bin=proxyclient_bin,
        region=region,
        instance_id=instance_id,
        cred_path=cred_path,
        identity_file=identity_file,
        user=user,
        remote_cmd=remote_cmd,
    )
    sep_idx = base.index("--")
    return [*base[:sep_idx], "-t", *base[sep_idx:]]
