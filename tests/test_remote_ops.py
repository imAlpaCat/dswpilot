"""Unit tests for `dswpilot gpu` nvidia-smi parsing and `dswpilot tunnel` helpers."""
from __future__ import annotations

import socket
from pathlib import Path

import pytest

from dswpilot.errors import SshError
from dswpilot.remote_ops import (
    PortForward,
    build_tunnel_ssh_argv,
    check_local_port_available,
    parse_nvidia_smi_csv,
    parse_port_specs,
)


def test_parse_nvidia_smi_csv_idle_and_busy() -> None:
    sample = "\n".join(
        [
            "0, NVIDIA GeForce RTX 4090, 0, 46068, 0",
            "1, NVIDIA GeForce RTX 4090, 24576, 46068, 92",
            "2, NVIDIA A100-SXM4-80GB, 320, 81920, [N/A]",
        ]
    )
    gpus = parse_nvidia_smi_csv(sample)
    assert len(gpus) == 3
    assert gpus[0].index == 0 and gpus[0].is_idle is True
    assert gpus[1].mem_used_mib == 24576 and gpus[1].util_pct == 92 and gpus[1].is_idle is False
    assert gpus[2].util_pct is None and gpus[2].is_idle is True


def test_parse_port_specs_and_validation() -> None:
    parsed = parse_port_specs(["6006", "18888:8888"])
    assert parsed == [PortForward(6006, 6006), PortForward(18888, 8888)]

    with pytest.raises(SshError, match="重复"):
        parse_port_specs(["6006", "6006:7000"])
    with pytest.raises(SshError, match="范围"):
        parse_port_specs(["70000"])
    with pytest.raises(SshError, match="无效"):
        parse_port_specs(["abc:80"])


def test_check_local_port_available_detects_occupied_socket() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        occupied_port = s.getsockname()[1]
        assert check_local_port_available("127.0.0.1", occupied_port) is False
    assert check_local_port_available("127.0.0.1", occupied_port) is True


def test_build_tunnel_ssh_argv(tmp_path: Path) -> None:
    argv = build_tunnel_ssh_argv(
        proxyclient_bin=tmp_path / "proxyclient",
        region="cn-beijing",
        instance_id="dsw-tun123",
        cred_path=tmp_path / "cred.json",
        forwards=[PortForward(6006, 6006), PortForward(18888, 8888)],
        bind_addr="127.0.0.1",
        identity_file=tmp_path / "id_ed25519",
    )
    assert "-N" in argv
    assert "ExitOnForwardFailure=yes" in argv
    assert "127.0.0.1:6006:127.0.0.1:6006" in argv
    assert "127.0.0.1:18888:127.0.0.1:8888" in argv
    assert argv[-2:] == ["--", "dsw-tun123"]
