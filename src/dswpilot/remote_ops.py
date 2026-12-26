"""Remote GPU inspection (`dswpilot gpu`) and SSH port forwarding (`dswpilot tunnel`)."""
from __future__ import annotations

import re
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dswpilot.errors import SshError
from dswpilot.proxyclient import build_ssh_argv

NVIDIA_SMI_QUERY = (
    "nvidia-smi --query-gpu=index,name,memory.used,memory.total,utilization.gpu "
    "--format=csv,noheader,nounits"
)
IDLE_MEM_THRESHOLD_MIB = 512
IDLE_UTIL_THRESHOLD_PCT = 5
_BIND_ADDR_RE = re.compile(r"^[A-Za-z0-9.:_-]+$")


@dataclass(frozen=True)
class GpuDevice:
    index: int
    name: str
    mem_used_mib: int | None
    mem_total_mib: int | None
    util_pct: int | None

    @property
    def is_idle(self) -> bool:
        if self.mem_used_mib is None:
            return False
        mem_ok = self.mem_used_mib <= IDLE_MEM_THRESHOLD_MIB
        util_ok = self.util_pct is None or self.util_pct <= IDLE_UTIL_THRESHOLD_PCT
        return mem_ok and util_ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "memory_used_mib": self.mem_used_mib,
            "memory_total_mib": self.mem_total_mib,
            "utilization_pct": self.util_pct,
            "idle": self.is_idle,
        }


@dataclass(frozen=True)
class GpuNodeReport:
    instance_name: str
    instance_id: str
    gpus: list[GpuDevice]
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.instance_name,
            "instance_id": self.instance_id,
            "error": self.error or None,
            "gpus": [g.to_dict() for g in self.gpus],
        }


@dataclass(frozen=True)
class PortForward:
    local_port: int
    remote_port: int


def _parse_optional_int(raw: str) -> int | None:
    text = raw.strip()
    if not text or text.upper() in ("[N/A]", "N/A", "[NOT SUPPORTED]"):
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def parse_nvidia_smi_csv(stdout: str) -> list[GpuDevice]:
    """Parse `nvidia-smi --query-gpu=... --format=csv,noheader,nounits` output."""
    devices: list[GpuDevice] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        idx = _parse_optional_int(parts[0])
        if idx is None:
            continue
        devices.append(
            GpuDevice(
                index=idx,
                name=parts[1],
                mem_used_mib=_parse_optional_int(parts[2]),
                mem_total_mib=_parse_optional_int(parts[3]),
                util_pct=_parse_optional_int(parts[4]),
            )
        )
    return devices


def probe_single_instance_gpu(
    *,
    instance_name: str,
    instance_id: str,
    region: str,
    proxyclient_bin: Path,
    cred_path: Path,
    identity_file: Path | None = None,
    user: str = "root",
    timeout: int = 18,
) -> GpuNodeReport:
    argv = build_ssh_argv(
        proxyclient_bin=proxyclient_bin,
        region=region,
        instance_id=instance_id,
        cred_path=cred_path,
        identity_file=identity_file,
        user=user,
        batch=True,
        strict_host_key="accept-new",
        connect_timeout=min(12, timeout),
        remote_cmd=NVIDIA_SMI_QUERY,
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
        return GpuNodeReport(instance_name, instance_id, [], error=f"SSH 探测超时（>{timeout}s）")
    except OSError as exc:
        return GpuNodeReport(instance_name, instance_id, [], error=f"执行 ssh 失败：{exc}")

    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        lower = detail.lower()
        if "permission denied" in lower:
            err = "SSH 免密未就绪（请先运行 dswpilot connect 配好公钥）"
        elif "command not found" in lower or res.returncode == 127:
            err = "远端无 nvidia-smi（可能为纯 CPU 实例）"
        else:
            last = detail.splitlines()[-1] if detail else f"exit code {res.returncode}"
            err = last[:120]
        return GpuNodeReport(instance_name, instance_id, [], error=err)

    gpus = parse_nvidia_smi_csv(res.stdout)
    if not gpus:
        return GpuNodeReport(instance_name, instance_id, [], error="未解析到 GPU 信息")
    return GpuNodeReport(instance_name, instance_id, gpus)


def probe_instances_gpus_concurrent(
    instances: list[dict[str, Any]],
    *,
    region: str,
    proxyclient_bin: Path,
    cred_path: Path,
    identity_file: Path | None = None,
    user: str = "root",
    timeout: int = 18,
) -> list[GpuNodeReport]:
    """Query `nvidia-smi` across multiple Running DSW instances in parallel."""
    if not instances:
        return []
    workers = min(8, len(instances))

    def _run(info: dict[str, Any]) -> GpuNodeReport:
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        return probe_single_instance_gpu(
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


def parse_port_spec(spec: str) -> PortForward:
    """Parse `PORT` or `LOCAL_PORT:REMOTE_PORT` into a validated PortForward."""
    raw = spec.strip()
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) != 2 or not parts[0].isdecimal() or not parts[1].isdecimal():
            raise SshError(f"无效的端口转发格式 {spec!r}，示例：6006 或 16006:6006")
        local_port, remote_port = int(parts[0]), int(parts[1])
    elif raw.isdecimal():
        local_port = remote_port = int(raw)
    else:
        raise SshError(f"无效的端口转发格式 {spec!r}，示例：6006 或 16006:6006")

    if not (1 <= local_port <= 65535) or not (1 <= remote_port <= 65535):
        raise SshError(f"端口号超出 1–65535 范围：{spec!r}")
    return PortForward(local_port=local_port, remote_port=remote_port)


def parse_port_specs(specs: list[str]) -> list[PortForward]:
    if not specs:
        raise SshError("请至少指定一个端口，例如：dswpilot tunnel <实例名> 6006")
    forwards: list[PortForward] = []
    seen_local: set[int] = set()
    for spec in specs:
        pf = parse_port_spec(spec)
        if pf.local_port in seen_local:
            raise SshError(f"本地端口 {pf.local_port} 重复，请使用 <本地端口>:<远端端口> 区分。")
        seen_local.add(pf.local_port)
        forwards.append(pf)
    return forwards


def check_local_port_available(bind_addr: str, port: int) -> bool:
    """Return True if `bind_addr:port` can be bound locally without conflict."""
    family = socket.AF_INET6 if ":" in bind_addr else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((bind_addr, port))
        except OSError:
            return False
    return True


def build_tunnel_ssh_argv(
    *,
    proxyclient_bin: Path,
    region: str,
    instance_id: str,
    cred_path: Path,
    forwards: list[PortForward],
    bind_addr: str = "127.0.0.1",
    identity_file: Path | None = None,
    user: str = "root",
) -> list[str]:
    if not _BIND_ADDR_RE.fullmatch(bind_addr):
        raise SshError(f"无效的本地监听地址：{bind_addr!r}")
    base = build_ssh_argv(
        proxyclient_bin=proxyclient_bin,
        region=region,
        instance_id=instance_id,
        cred_path=cred_path,
        identity_file=identity_file,
        user=user,
    )
    # Insert tunnel flags right before `-- <instance_id>`.
    sep_idx = base.index("--")
    tunnel_flags = ["-N", "-o", "ExitOnForwardFailure=yes"]
    for pf in forwards:
        tunnel_flags.extend(["-L", f"{bind_addr}:{pf.local_port}:127.0.0.1:{pf.remote_port}"])
    return [*base[:sep_idx], *tunnel_flags, *base[sep_idx:]]
