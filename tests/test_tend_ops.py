"""Unit tests for `tend` companion integration (install, control, snapshot parsing, TUI)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from dswpilot.errors import SshError
from dswpilot.tend_ops import (
    DEFAULT_TEND_MIRROR,
    build_remote_tend_install_cmd,
    build_remote_tend_mode_cmd,
    build_remote_tend_up_cmd,
    build_tend_tui_ssh_argv,
    parse_tend_status_json,
    validate_tend_mirror,
    validate_tend_mode,
)


def test_validate_mode_and_mirror() -> None:
    assert validate_tend_mode("gpu_pulse") == "gpu_pulse"
    with pytest.raises(SshError):
        validate_tend_mode("bad_mode; rm -rf /")

    assert validate_tend_mirror("https://gh-proxy.org") == "https://gh-proxy.org/"
    with pytest.raises(SshError):
        validate_tend_mirror("http://insecure.example.com/")
    with pytest.raises(SshError):
        validate_tend_mirror("https://ok.com/; id")


def test_build_install_and_up_commands() -> None:
    default_install = build_remote_tend_install_cmd()
    assert "raw.githubusercontent.com/imAlpaCat/tend/main/scripts/install.sh" in default_install
    assert DEFAULT_TEND_MIRROR in default_install
    assert "||" in default_install

    custom_install = build_remote_tend_install_cmd("https://mirror.example.com")
    assert "TEND_GITHUB_MIRROR=https://mirror.example.com/" in custom_install
    assert "||" not in custom_install

    up_auto = build_remote_tend_up_cmd(mode="gpu_pulse", initial_pulse=True, auto_install=True)
    assert "$HOME/.local/bin/tend" in up_auto
    assert "up --mode gpu_pulse --initial-pulse" in up_auto
    assert "TEND_GITHUB_MIRROR" in up_auto

    mode_cmd = build_remote_tend_mode_cmd("minimal_cpu", temporary=True)
    assert "mode minimal_cpu --temporary" in mode_cmd


def test_parse_tend_status_json_matches_daemon_snapshot() -> None:
    snapshot = {
        "schema_version": 1,
        "version": "0.1.1",
        "hostname": "dsw-node",
        "pid": 4321,
        "uptime_secs": 3600,
        "state": "IDLE_WATCH",
        "idle": {
            "elapsed_secs": 1800,
            "remaining_secs": 27000,
            "window_secs": 28800,
            "risk_level": "SAFE",
        },
        "pulse": {
            "mode": "minimal_cpu",
            "pulses_today": 2,
            "total_pulses": 5,
        },
    }
    info = parse_tend_status_json(json.dumps(snapshot))
    assert info.version == "0.1.1"
    assert info.state == "IDLE_WATCH"
    assert info.risk_level == "SAFE"
    assert info.mode == "minimal_cpu"
    assert info.elapsed_secs == 1800
    assert info.remaining_secs == 27000
    assert info.pulses_today == 2


def test_build_tend_tui_ssh_argv_includes_pty(tmp_path: Path) -> None:
    argv = build_tend_tui_ssh_argv(
        proxyclient_bin=tmp_path / "proxyclient",
        region="cn-beijing",
        instance_id="dsw-abc123",
        cred_path=tmp_path / "proxyclient.default.toml",
        identity_file=tmp_path / "id_ed25519",
    )
    assert "-t" in argv
    assert "--" in argv
    assert argv.index("-t") < argv.index("--")
    assert 'exec "$TEND_BIN"' in argv[-1]
