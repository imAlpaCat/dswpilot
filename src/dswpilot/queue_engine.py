"""Unattended auto-queue state machine, native daemon launcher, and notifications."""
from __future__ import annotations

import fcntl
import http.client
import json
import os
import random
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
import zipimport
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from dswpilot import __version__
from dswpilot.config import ProfileConfig, sync_proxyclient_credentials
from dswpilot.dsw_api import (
    STARTING_STATES,
    STOPPED_STATES,
    DswApiClient,
    validate_instance_id,
)
from dswpilot.errors import DswPilotError, FatalApiError, TransientApiError
from dswpilot.paths import queue_dir
from dswpilot.proxyclient import build_ssh_argv, find_proxyclient
from dswpilot.ssh_keys import (
    discover_local_keypairs,
    install_key_via_ssh,
    load_keypair_from_private,
    test_key_auth,
)
from dswpilot.tend_ops import parse_tend_action_output

RAPID_FAIL_WINDOW_SECS = 120
STABLE_QUEUE_RESET_SECS = 180
HEARTBEAT_INTERVAL_SECS = 15 * 60
BACKOFF_STEPS = (60, 120, 300, 600)
TRANSIENT_BACKOFF_STEPS = (30, 60, 120, 300)


def job_name_for(instance_id: str) -> str:
    return f"dswq-{instance_id}"


def state_path_for(instance_id: str) -> Path:
    return queue_dir() / f"{job_name_for(instance_id)}.state.json"


def lock_path_for(instance_id: str) -> Path:
    return queue_dir() / f"{job_name_for(instance_id)}.lock"


def log_path_for(instance_id: str) -> Path:
    return queue_dir() / f"{job_name_for(instance_id)}.log"


def format_timestamp(ts: float | None = None) -> str:
    now = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    local_str = now.astimezone().strftime("%H:%M:%S %Z")
    return f"{now.strftime('%Y-%m-%d %H:%M:%S UTC')} ({local_str})"


def format_duration(secs: float) -> str:
    s = max(0, int(secs))
    if s < 60:
        return f"{s}s"
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    return f"{mins}m"


def pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def lock_held_by_worker(instance_id: str) -> bool:
    """Return True iff the queue worker flock for `instance_id` is currently held."""
    lpath = lock_path_for(instance_id)
    if not lpath.is_file():
        return False
    try:
        with lpath.open("a", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def _worker_is_alive(instance_id: str, data: dict[str, object]) -> bool:
    if data.get("worker_state") != "running":
        return False
    raw_pid = data.get("pid")
    pid_val = raw_pid if isinstance(raw_pid, int) else None
    if not pid_alive(pid_val):
        return False
    if lock_path_for(instance_id).is_file():
        return lock_held_by_worker(instance_id)
    return True


def read_queue_state(instance_id: str) -> dict[str, object] | None:
    path = state_path_for(instance_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data["alive"] = _worker_is_alive(instance_id, data)
    return data


def list_all_queue_states() -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    qdir = queue_dir()
    if not qdir.is_dir():
        return out
    for p in qdir.glob("dswq-*.state.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("instance_id"), str):
            iid = data["instance_id"]
            data["alive"] = _worker_is_alive(iid, data)
            out[iid] = data
    return out


def save_state_atomic(instance_id: str, payload: dict[str, object]) -> None:
    qdir = queue_dir()
    qdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = state_path_for(instance_id)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=qdir)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def resolve_webhook_url(explicit: str | None = None) -> str | None:
    if explicit and explicit.strip():
        return explicit.strip()
    for key in ("DSWPILOT_WEBHOOK_URL", "DSW_WEBHOOK_URL"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return None


def redact_url(url: str) -> str:
    base = url.split("?", 1)[0]
    has_query = "?" in url
    parts = base.split("/")
    if len(parts) >= 4 and len(parts[-1]) >= 6:
        parts[-1] = "***"
    joined = "/".join(parts)
    return f"{joined}?***" if has_query else joined


def build_webhook_payload(url: str, event: str, instance_name: str, message: str) -> bytes:
    lower = url.lower()
    text = f"[dswpilot · {instance_name}] ({event}) {message}"
    if "feishu.cn" in lower or "larksuite.com" in lower:
        obj: dict[str, object] = {"msg_type": "text", "content": {"text": text}}
    elif "dingtalk.com" in lower:
        obj = {"msgtype": "text", "text": {"content": text}}
    elif "hooks.slack.com" in lower or "discord.com" in lower:
        obj = {"text": text, "content": text}
    else:
        obj = {
            "source": "dswpilot-queue",
            "event": event,
            "instance": instance_name,
            "message": message,
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
        }
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def send_webhook(
    event: str,
    instance_name: str,
    message: str,
    *,
    webhook_url: str | None = None,
    proxy: str = "",
) -> bool:
    url = resolve_webhook_url(webhook_url)
    if not url:
        return False
    payload = build_webhook_payload(url, event, instance_name, message)
    req = Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": f"dswpilot/{__version__}"},
        method="POST",
    )
    proxies = {"https": proxy, "http": proxy} if proxy else {}
    opener = build_opener(ProxyHandler(proxies))
    try:
        with opener.open(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except (URLError, http.client.HTTPException, OSError):
        return False


def format_queue_cell(qstate: dict[str, object] | None) -> str:
    if not qstate:
        return "-"
    if qstate.get("alive"):
        started = qstate.get("started_at")
        started_f = float(started) if isinstance(started, (int, float)) else time.time()
        elapsed = format_duration(time.time() - started_f)
        attempts = qstate.get("attempts", 0)
        return f"active (#{attempts} · {elapsed})"
    ws = qstate.get("worker_state")
    if ws == "succeeded":
        return "done"
    if ws in ("cancelled", "timeout", "failed"):
        return str(ws)
    return "stale"


@dataclass
class QueueTracker:
    """Pure decision state machine for the auto-queue loop (unit-tested offline)."""

    interval_secs: int = 60
    max_hours: float = 0.0
    started_at: float = 0.0
    attempts: int = 0
    last_start_at: float | None = None
    entered_starting_at: float | None = None
    rapid_fail_streak: int = 0
    transient_error_streak: int = 0
    last_status: str | None = None
    last_log_at: float = 0.0

    def is_expired(self, now: float) -> bool:
        return self.max_hours > 0 and (now - self.started_at) >= self.max_hours * 3600.0

    def decide_on_status(
        self, status: str, now: float
    ) -> tuple[Literal["done", "start", "wait"], int, str | None]:
        self.transient_error_streak = 0
        prev = self.last_status
        self.last_status = status

        if status == "Running":
            self.rapid_fail_streak = 0
            elapsed = format_duration(now - self.started_at)
            return "done", 0, f"Instance is Running (attempts={self.attempts}, elapsed={elapsed})"

        if status in STARTING_STATES:
            if self.entered_starting_at is None:
                self.entered_starting_at = now
            queued_for = now - self.entered_starting_at
            if queued_for >= STABLE_QUEUE_RESET_SECS and self.rapid_fail_streak > 0:
                self.rapid_fail_streak = 0

            msg = None
            if prev != status:
                msg = f"Status changed: {prev or '-'} -> {status} (attempt #{self.attempts})"
            elif (now - self.last_log_at) >= HEARTBEAT_INTERVAL_SECS:
                msg = (
                    f"Heartbeat: still {status} (in queue {format_duration(queued_for)}, "
                    f"attempt #{self.attempts}, total {format_duration(now - self.started_at)})"
                )
            if msg:
                self.last_log_at = now
            return "wait", self.interval_secs, msg

        if status == "Stopping":
            self.entered_starting_at = None
            msg = None
            if prev != status:
                msg = f"Status changed: {prev or '-'} -> Stopping; re-checking in 20s"
                self.last_log_at = now
            return "wait", 20, msg

        if status in STOPPED_STATES:
            self.entered_starting_at = None
            if self.last_start_at is not None and (now - self.last_start_at) < RAPID_FAIL_WINDOW_SECS:
                self.rapid_fail_streak += 1
                backoff = BACKOFF_STEPS[min(self.rapid_fail_streak - 1, len(BACKOFF_STEPS) - 1)]
                self.last_log_at = now
                return (
                    "wait",
                    backoff,
                    f"Rapid fallback to {status} (streak #{self.rapid_fail_streak}); backing off {backoff}s",
                )

            # Do NOT reset rapid_fail_streak here: a backoff sleep itself pushes
            # (now - last_start_at) past RAPID_FAIL_WINDOW_SECS, so resetting here
            # would prevent backoff from escalating past the first step.
            # Streak resets only after stable queuing (>= STABLE_QUEUE_RESET_SECS) or Running.
            self.attempts += 1
            self.last_start_at = now
            self.last_log_at = now
            return (
                "start",
                max(30, self.interval_secs),
                f"Status is {status}; submitting StartInstance (attempt #{self.attempts})",
            )

        msg = f"Unexpected status {status!r}; waiting {self.interval_secs}s"
        self.last_log_at = now
        return "wait", self.interval_secs, msg

    def decide_on_transient_error(self, err_msg: str, now: float) -> tuple[int, str]:
        self.transient_error_streak += 1
        backoff = TRANSIENT_BACKOFF_STEPS[
            min(self.transient_error_streak - 1, len(TRANSIENT_BACKOFF_STEPS) - 1)
        ]
        self.last_log_at = now
        return (
            backoff,
            f"Transient error (streak #{self.transient_error_streak}): {err_msg}; retrying in {backoff}s",
        )


def run_post_ready_ensure_key(
    profile: ProfileConfig,
    client: DswApiClient,
    instance_id: str,
    owner_uid: str,
    key_path: Path,
    *,
    allow_api_fallback: bool = False,
    should_stop: Callable[[], bool] = lambda: False,
) -> tuple[bool, str]:
    """Verify (and if possible provision) the target SSH key after an instance enters Running."""
    pc = find_proxyclient(profile.proxyclient_path or None)
    if not pc:
        return False, "未找到 proxyclient，跳过自动公钥校验"
    try:
        keypair = load_keypair_from_private(key_path)
    except DswPilotError as exc:
        return False, f"本地公钥加载失败：{exc}"

    cred = sync_proxyclient_credentials(profile)

    # 1. Wait for sshd to finish booting and test whether the target key already works.
    last_auth_msg = "not attempted"
    for attempt in range(6):
        if should_stop():
            return False, "任务已取消，跳过自动公钥校验"
        auth_ok, last_auth_msg = test_key_auth(
            proxyclient_bin=pc,
            region=profile.region,
            instance_id=instance_id,
            cred_path=cred,
            identity_file=keypair.private_key,
            timeout=20,
        )
        if auth_ok:
            return True, f"已检测到远端存在当前公钥（{keypair.public_key.name}），免密已就绪（未做修改）"
        if "permission denied" in last_auth_msg.lower():
            break
        if attempt < 5:
            _interruptible_sleep(10, should_stop)

    # 2. Non-destructive additive push using any other local SSH key that can already log in.
    other_keys = [
        kp for kp in discover_local_keypairs() if kp.private_key != keypair.private_key
    ]
    for bootstrap in other_keys:
        if should_stop():
            return False, "任务已取消"
        pushed, push_msg = install_key_via_ssh(
            proxyclient_bin=pc,
            region=profile.region,
            instance_id=instance_id,
            cred_path=cred,
            public_key_line=keypair.public_key_line,
            bootstrap_identity_file=bootstrap.private_key,
            interactive=False,
        )
        if pushed:
            retest_ok, _ = test_key_auth(
                proxyclient_bin=pc,
                region=profile.region,
                instance_id=instance_id,
                cred_path=cred,
                identity_file=keypair.private_key,
                timeout=20,
            )
            if retest_ok:
                if push_msg == "already_present":
                    return True, f"远端已存在当前公钥（{keypair.public_key.name}），未做修改"
                return (
                    True,
                    f"已通过本地已有密钥（{bootstrap.private_key.name}）自动无损追加公钥到远端并验证通过",
                )

    # 3. Optional explicit OpenAPI fallback (overwrites console port-22 SSHPublicKey field).
    if allow_api_fallback and not should_stop():
        try:
            info = client.get_instance_verified(instance_id, owner_uid)
            client.update_instance_ssh_public_key(
                instance_id, keypair.public_key_line, current_info=info
            )
        except DswPilotError as exc:
            return False, f"OpenAPI 兜底写入公钥失败：{exc}"
        _interruptible_sleep(3, should_stop)
        retest_ok, retest_msg = test_key_auth(
            proxyclient_bin=pc,
            region=profile.region,
            instance_id=instance_id,
            cred_path=cred,
            identity_file=keypair.private_key,
            timeout=20,
        )
        if retest_ok:
            return True, "已通过阿里云 OpenAPI（UpdateInstance）自动写入公钥并验证通过"
        return False, f"已调用 OpenAPI 写入公钥但暂未即时生效（{retest_msg}，部分实例需重启生效）"

    return (
        False,
        f"远端尚未接受公钥 {keypair.public_key.name}（{last_auth_msg}），且无可用本地引导私钥；"
        f"请运行 `dswpilot connect {instance_id}` 补写",
    )


def run_remote_on_ready_hook(
    profile: ProfileConfig,
    instance_id: str,
    remote_cmd: str,
    *,
    identity_file: Path | None = None,
) -> tuple[bool, str]:
    pc = find_proxyclient(profile.proxyclient_path or None)
    if not pc:
        return False, "proxyclient not found; skipped --on-ready hook"
    cred = sync_proxyclient_credentials(profile)
    key = identity_file or (
        Path(profile.default_identity_file).expanduser()
        if profile.default_identity_file
        else None
    )
    argv = build_ssh_argv(
        proxyclient_bin=pc,
        region=profile.region,
        instance_id=instance_id,
        cred_path=cred,
        identity_file=key,
        batch=True,
        strict_host_key="accept-new",
        remote_cmd=remote_cmd,
    )
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"on-ready hook failed: {exc}"
    if res.returncode == 0:
        if "DSWPILOT_TEND_" in res.stdout:
            return True, parse_tend_action_output(res.stdout).describe()
        out = (res.stdout or "ok").strip().splitlines()
        return True, out[-1] if out else "ok"
    err = (res.stderr or res.stdout or f"rc={res.returncode}").strip().splitlines()
    return False, f"on-ready hook exited {res.returncode}: {err[-1] if err else ''}"


def resolve_worker_launch_prefix() -> list[str]:
    """Resolve the right Python command to re-invoke dswpilot (package or renamed zipapp)."""
    loader = getattr(sys.modules.get(__name__), "__loader__", None)
    if isinstance(loader, zipimport.zipimporter) and loader.archive:
        archive = Path(loader.archive).resolve()
        if archive.is_file():
            return [sys.executable, str(archive)]
    if sys.argv:
        argv0 = Path(sys.argv[0])
        if argv0.is_file() and zipfile.is_zipfile(argv0):
            return [sys.executable, str(argv0.resolve())]
    return [sys.executable, "-m", "dswpilot"]


def _tail_log_line(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        lines = [
            ln.strip()
            for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()
            if ln.strip()
        ]
    except OSError:
        return ""
    return lines[-1] if lines else ""


def spawn_background_worker(
    *,
    profile_name: str,
    instance_id: str,
    owner_uid: str,
    name: str,
    interval_secs: int,
    max_hours: float,
    enable_webhook: bool,
    webhook_url: str | None,
    on_ready: str | None,
    on_ready_summary: str = "",
    ensure_key_path: Path | str | None = None,
    allow_api_key_fallback: bool = False,
    startup_timeout: float = 3.0,
) -> int:
    """Spawn a detached native Python daemon process and verify it starts cleanly."""
    iid = validate_instance_id(instance_id)
    qdir = queue_dir()
    qdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lpath = log_path_for(iid)

    cmd = [
        *resolve_worker_launch_prefix(),
        "--profile",
        profile_name,
        "queue",
        "_worker",
        "--instance-id",
        iid,
        "--owner-uid",
        owner_uid,
        "--name",
        name,
        "--interval",
        str(interval_secs),
        "--max-hours",
        str(max_hours),
    ]
    if enable_webhook:
        cmd.append("--webhook")
    if on_ready:
        cmd.extend(["--on-ready", on_ready])
    if on_ready_summary:
        cmd.extend(["--on-ready-summary", on_ready_summary])
    if ensure_key_path:
        cmd.extend(["--ensure-key", str(ensure_key_path)])
    if allow_api_key_fallback:
        cmd.append("--api-key-fallback")

    # Pass webhook URL via child env so secrets never appear in `ps aux` / cmdline.
    child_env = dict(os.environ)
    if webhook_url:
        child_env["DSWPILOT_WEBHOOK_URL"] = webhook_url

    with lpath.open("a", encoding="utf-8") as log_fp:
        proc = subprocess.Popen(
            cmd,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    deadline = time.monotonic() + max(0.5, startup_timeout)
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            detail = _tail_log_line(lpath)
            raise DswPilotError(
                f"Background queue worker exited immediately (rc={rc})"
                + (f": {detail}" if detail else f". Check log: {lpath}")
            )
        st = read_queue_state(iid)
        if st and st.get("alive") and st.get("pid") == proc.pid:
            return proc.pid
        time.sleep(0.1)

    rc = proc.poll()
    if rc is not None:
        detail = _tail_log_line(lpath)
        raise DswPilotError(
            f"Background queue worker exited during startup (rc={rc})"
            + (f": {detail}" if detail else f". Check log: {lpath}")
        )
    return proc.pid


def cancel_queue_worker(instance_id: str, *, wait_secs: float = 2.0) -> bool:
    """Send SIGTERM to a running background queue worker without touching the instance itself."""
    st = read_queue_state(instance_id)
    if not st or not st.get("alive"):
        return False
    pid = st.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    deadline = time.monotonic() + max(0.0, wait_secs)
    while time.monotonic() < deadline and pid_alive(pid):
        time.sleep(0.1)
    return True


def run_worker(
    profile: ProfileConfig,
    instance_id: str,
    owner_uid: str,
    initial_name: str,
    *,
    interval_secs: int = 60,
    max_hours: float = 0.0,
    enable_webhook: bool = False,
    webhook_url: str | None = None,
    on_ready: str | None = None,
    on_ready_summary: str = "",
    ensure_key_path: Path | str | None = None,
    allow_api_key_fallback: bool = False,
) -> int:
    iid = validate_instance_id(instance_id)
    qdir = queue_dir()
    qdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_file = lock_path_for(iid).open("a", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        print(f"{initial_name} ({iid}) already has an active queue worker.", file=sys.stderr)
        return 1

    stop_requested = False
    terminal_recorded = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    client = DswApiClient(profile)
    now = time.time()
    tracker = QueueTracker(
        interval_secs=max(15, interval_secs),
        max_hours=max(0.0, max_hours),
        started_at=now,
        last_log_at=now,
    )
    current_name = initial_name

    def log(msg: str) -> None:
        print(f"[{format_timestamp()}] [{current_name}] {msg}", flush=True)

    ensure_key_resolved = Path(ensure_key_path).expanduser() if ensure_key_path else None

    def persist(worker_state: str, note: str = "") -> None:
        save_state_atomic(
            iid,
            {
                "instance_id": iid,
                "name": current_name,
                "profile": profile.name,
                "pid": os.getpid(),
                "worker_state": worker_state,
                "last_status": tracker.last_status,
                "attempts": tracker.attempts,
                "started_at": tracker.started_at,
                "updated_at": time.time(),
                "interval_secs": tracker.interval_secs,
                "max_hours": tracker.max_hours,
                "webhook": enable_webhook,
                "ensure_key": str(ensure_key_resolved) if ensure_key_resolved else "",
                "api_key_fallback": bool(allow_api_key_fallback),
                "on_ready": bool(on_ready),
                "on_ready_summary": on_ready_summary or ("自定义 on-ready 命令" if on_ready else ""),
                "note": note,
            },
        )

    limit_desc = "unlimited" if max_hours <= 0 else f"{max_hours:g}h"
    log(
        f"Auto-queue worker started (id={iid}, interval={tracker.interval_secs}s, "
        f"max={limit_desc}, webhook={enable_webhook}, "
        f"ensure_key={bool(ensure_key_resolved)}, on_ready={bool(on_ready)})"
    )
    persist("running", "started")

    exit_code = 0
    try:
        while not stop_requested:
            now = time.time()
            if tracker.is_expired(now):
                msg = f"Reached max queue duration ({max_hours:g}h); stopping retries."
                log(msg)
                persist("timeout", msg)
                terminal_recorded = True
                if enable_webhook:
                    send_webhook(
                        "queue_timeout",
                        current_name,
                        msg,
                        webhook_url=webhook_url,
                        proxy=profile.effective_proxy(),
                    )
                exit_code = 0
                break

            try:
                info = client.get_instance_verified(iid, owner_uid)
                current_name = str(info.get("InstanceName") or current_name)
                status = str(info.get("Status") or "")
            except TransientApiError as exc:
                sleep_s, msg = tracker.decide_on_transient_error(str(exc), time.time())
                log(msg)
                persist("running", msg)
                _interruptible_sleep(sleep_s, lambda: stop_requested)
                continue
            except DswPilotError as exc:
                msg = f"Unrecoverable error; stopping queue worker: {exc}"
                log(msg)
                persist("failed", msg)
                terminal_recorded = True
                if enable_webhook:
                    send_webhook(
                        "queue_failed",
                        current_name,
                        msg,
                        webhook_url=webhook_url,
                        proxy=profile.effective_proxy(),
                    )
                exit_code = 2
                break

            action, base_sleep, status_msg = tracker.decide_on_status(status, time.time())
            if status_msg:
                log(status_msg)

            if action == "done":
                note = status_msg or "Running"
                if ensure_key_resolved is not None:
                    key_ok, key_msg = run_post_ready_ensure_key(
                        profile,
                        client,
                        iid,
                        owner_uid,
                        ensure_key_resolved,
                        allow_api_fallback=allow_api_key_fallback,
                        should_stop=lambda: stop_requested,
                    )
                    log(f"ensure-key {'succeeded' if key_ok else 'warning'}: {key_msg}")
                    note = f"{note}; 公钥: {key_msg}"
                if on_ready:
                    hook_ok, hook_msg = _retry_on_ready(
                        profile,
                        iid,
                        on_ready,
                        lambda: stop_requested,
                        identity_file=ensure_key_resolved,
                    )
                    log(f"on-ready hook {'succeeded' if hook_ok else 'warning'}: {hook_msg}")
                    note = f"{note}; on-ready: {hook_msg}"
                if enable_webhook:
                    sent = send_webhook(
                        "running",
                        current_name,
                        note,
                        webhook_url=webhook_url,
                        proxy=profile.effective_proxy(),
                    )
                    url = resolve_webhook_url(webhook_url)
                    if url:
                        log(f"Webhook {'sent' if sent else 'failed'} ({redact_url(url)})")
                persist("succeeded", note)
                terminal_recorded = True
                exit_code = 0
                break

            if action == "start":
                try:
                    client.start_instance(iid)
                    after = client.get_instance_verified(iid, owner_uid)
                    after_status = str(after.get("Status") or "")
                    tracker.last_status = after_status
                    if after_status in STARTING_STATES:
                        tracker.entered_starting_at = time.time()
                    log(f"StartInstance accepted; current status: {after_status}")
                except TransientApiError as exc:
                    sleep_s, err_msg = tracker.decide_on_transient_error(str(exc), time.time())
                    log(err_msg)
                    persist("running", err_msg)
                    _interruptible_sleep(sleep_s, lambda: stop_requested)
                    continue
                except (FatalApiError, DswPilotError) as exc:
                    err_msg = f"StartInstance failed permanently: {exc}"
                    log(err_msg)
                    persist("failed", err_msg)
                    terminal_recorded = True
                    if enable_webhook:
                        send_webhook(
                            "queue_failed",
                            current_name,
                            err_msg,
                            webhook_url=webhook_url,
                            proxy=profile.effective_proxy(),
                        )
                    exit_code = 2
                    break

            persist("running", f"status={tracker.last_status}")
            jitter = random.randint(-5, 5) if base_sleep >= 30 else 0
            _interruptible_sleep(max(5, base_sleep + jitter), lambda: stop_requested)

        if stop_requested and not terminal_recorded:
            log("Received stop signal; exited queue worker (instance was NOT stopped).")
            persist("cancelled", "cancelled by user")
    finally:
        lock_file.close()

    return exit_code


def _retry_on_ready(
    profile: ProfileConfig,
    instance_id: str,
    remote_cmd: str,
    should_stop: Callable[[], bool],
    *,
    identity_file: Path | None = None,
) -> tuple[bool, str]:
    last_msg = "not attempted"
    for attempt in range(4):
        if should_stop():
            return False, "cancelled before hook ran"
        ok_flag, last_msg = run_remote_on_ready_hook(
            profile, instance_id, remote_cmd, identity_file=identity_file
        )
        if ok_flag:
            return True, last_msg
        if attempt < 3:
            _interruptible_sleep(10, should_stop)
    return False, last_msg


def _interruptible_sleep(total_secs: int, should_stop: Callable[[], bool]) -> None:
    deadline = time.monotonic() + total_secs
    while time.monotonic() < deadline and not should_stop():
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))
