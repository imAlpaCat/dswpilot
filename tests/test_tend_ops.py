"""Unit tests for `tend` companion integration (install, control, snapshot parsing, TUI)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from dswpilot.errors import SshError
from dswpilot.tend_ops import (
    DEFAULT_TEND_MIRROR,
    build_remote_tend_install_cmd,
    build_remote_tend_mode_cmd,
    build_remote_tend_up_cmd,
    build_tend_tui_ssh_argv,
    parse_tend_action_output,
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


def test_parse_tend_action_output_distinguishes_idempotent_states() -> None:
    already_out = (
        "DSWPILOT_TEND_INSTALL=existing\n"
        "DSWPILOT_TEND_DAEMON=already_running\n"
        "DSWPILOT_TEND_STATUS_BEGIN\n"
        '{"version":"0.1.1","state":"IDLE_WATCH","idle":{"risk_level":"SAFE"},"pulse":{"mode":"minimal_cpu"}}\n'
        "DSWPILOT_TEND_STATUS_END\n"
    )
    res_already = parse_tend_action_output(already_out)
    assert res_already.install_state == "existing"
    assert res_already.daemon_state == "already_running"
    assert res_already.status is not None and res_already.status.mode == "minimal_cpu"
    assert "未做改动" in res_already.describe()

    started_out = (
        "DSWPILOT_TEND_INSTALL=existing\n"
        "tend 0.1.1 started in background (PID 999).\n"
        "DSWPILOT_TEND_DAEMON=started\n"
    )
    res_started = parse_tend_action_output(started_out)
    assert "此前未运行" in res_started.describe()

    installed_out = (
        "DSWPILOT_TEND_INSTALL=installed\n"
        "tend 0.1.1 started in background (PID 1000).\n"
        "DSWPILOT_TEND_DAEMON=started\n"
    )
    res_installed = parse_tend_action_output(installed_out)
    assert "全新安装" in res_installed.describe()


def test_remote_tend_up_script_executes_idempotently_in_posix_sh(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    fake_tend = bin_dir / "tend"
    state_file = fake_home / "running_mode"

    fake_tend.write_text(
        f"""#!/bin/sh
STATE_FILE="{state_file}"
case "$1" in
  status)
    if [ -f "$STATE_FILE" ]; then
      MODE=$(cat "$STATE_FILE")
      echo '{{"version":"0.1.1","state":"IDLE_WATCH","idle":{{"risk_level":"SAFE","elapsed_secs":10,"remaining_secs":100,"window_secs":110}},"pulse":{{"mode":"'"$MODE"'","pulses_today":1,"total_pulses":2}}}}'
      exit 0
    else
      echo '{{"running":false}}'
      exit 3
    fi
    ;;
  up)
    MODE="minimal_cpu"
    shift
    while [ $# -gt 0 ]; do
      if [ "$1" = "--mode" ]; then MODE="$2"; shift 2; else shift; fi
    done
    printf '%s' "$MODE" > "$STATE_FILE"
    echo "tend 0.1.1 started in background (PID 1234)."
    exit 0
    ;;
  mode)
    printf '%s' "$2" > "$STATE_FILE"
    echo "mode switched to $2"
    exit 0
    ;;
esac
""",
        encoding="utf-8",
    )
    fake_tend.chmod(0o755)
    env = dict(os.environ, HOME=str(fake_home))

    cmd_default = build_remote_tend_up_cmd(initial_pulse=True, auto_install=True)
    r1 = subprocess.run(["sh", "-c", cmd_default], env=env, capture_output=True, text=True, check=True)
    res1 = parse_tend_action_output(r1.stdout)
    assert res1.install_state == "existing"
    assert res1.daemon_state == "started"

    # Second run: already running -> idempotent no-op with live status.
    r2 = subprocess.run(["sh", "-c", cmd_default], env=env, capture_output=True, text=True, check=True)
    res2 = parse_tend_action_output(r2.stdout)
    assert res2.install_state == "existing"
    assert res2.daemon_state == "already_running"
    assert res2.status is not None and res2.status.mode == "minimal_cpu"

    # Same mode requested while running -> idempotent no-op.
    cmd_same = build_remote_tend_up_cmd(mode="minimal_cpu", initial_pulse=True, auto_install=True)
    r3 = subprocess.run(["sh", "-c", cmd_same], env=env, capture_output=True, text=True, check=True)
    assert parse_tend_action_output(r3.stdout).daemon_state == "already_running"

    # Different mode requested while running -> switches mode cleanly.
    cmd_switch = build_remote_tend_up_cmd(mode="gpu_pulse", initial_pulse=True, auto_install=True)
    r4 = subprocess.run(["sh", "-c", cmd_switch], env=env, capture_output=True, text=True, check=True)
    assert parse_tend_action_output(r4.stdout).daemon_state == "mode_updated"
    assert state_file.read_text(encoding="utf-8") == "gpu_pulse"
