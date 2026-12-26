"""Unit tests for CJK-aware tables, status badges, key decoding, and progress bars."""
from __future__ import annotations

from dswpilot import ui


def test_display_width_cjk_and_ansi() -> None:
    assert ui.display_width("abc") == 3
    assert ui.display_width("实例名") == 6
    assert ui.display_width("实例A") == 5
    colored = "\033[32mRunning\033[0m"
    assert ui.strip_ansi(colored) == "Running"
    assert ui.display_width(colored) == 7
    assert ui.display_width(ui.pad_right("实例", 8)) == 8


def test_render_table_aligns_cjk_and_ansi_consistently() -> None:
    table = ui.render_table(
        ["实例名", "状态", "连接命令"],
        [
            ["gpu-a", "\033[32mRunning\033[0m", "ssh gpu-a"],
            ["测试机", "\033[33mQueuing\033[0m", "ssh test-node"],
        ],
    )
    lines = table.splitlines()
    assert len(lines) == 4
    widths = [ui.display_width(line) for line in lines]
    assert len(set(widths)) == 1


def test_decode_key_sequence_variants() -> None:
    assert ui.decode_key_sequence("\x1b[A") == "up"
    assert ui.decode_key_sequence("\x1bOA") == "up"
    assert ui.decode_key_sequence("k") == "up"
    assert ui.decode_key_sequence("\x1b[B") == "down"
    assert ui.decode_key_sequence("\x1bOB") == "down"
    assert ui.decode_key_sequence("j") == "down"
    assert ui.decode_key_sequence(" ") == "space"
    assert ui.decode_key_sequence("a") == "toggle_all"
    assert ui.decode_key_sequence("\r") == "enter"
    assert ui.decode_key_sequence("\x03") == "interrupt"


def test_render_progress_bar() -> None:
    half = ui.render_progress_bar(5 * 1024 * 1024, 10 * 1024 * 1024, width=10)
    assert "50%" in half
    assert "█████░░░░░" in half
    assert "5.0 / 10.0 MB" in half

    unknown = ui.render_progress_bar(3 * 1024 * 1024, None)
    assert "3.0 MB" in unknown


def test_raw_multi_menu_in_real_pty() -> None:
    """End-to-end PTY test verifying arrow keys, space checkbox toggle, and cursor restoration."""
    import os
    import pty
    import select
    import subprocess
    import sys

    master_fd, slave_fd = pty.openpty()
    script = (
        "import json, os, sys\n"
        "from dswpilot.ui import prompt_multi_choice\n"
        "res = prompt_multi_choice('选择实例', ['node-a', 'node-b', 'node-c'], default_indices=[0])\n"
        "print('RESULT=' + json.dumps(res))\n"
    )
    env = dict(os.environ, TERM="xterm-256color", PYTHONPATH="src")
    env.pop("DSWPILOT_PLAIN_UI", None)
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)

    try:
        output = bytearray()
        # Wait deterministically until the initial menu is fully rendered in raw mode.
        for _ in range(60):
            ready, _, _ = select.select([master_fd], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if chunk:
                    output.extend(chunk)
                    if b"node-c" in output:
                        break

        # Press Down, Down, Space (check index 2), Enter.
        for step_bytes in (b"\x1b[B", b"\x1b[B", b" ", b"\r"):
            os.write(master_fd, step_bytes)
            for _ in range(10):
                ready, _, _ = select.select([master_fd], [], [], 0.05)
                if not ready:
                    break
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output.extend(chunk)
        proc.wait(timeout=5)
        while True:
            ready, _, _ = select.select([master_fd], [], [], 0.05)
            if not ready:
                break
            try:
                chunk = os.read(master_fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
    finally:
        os.close(master_fd)

    text = output.decode("utf-8", errors="replace")
    assert proc.returncode == 0, text
    assert "RESULT=[0, 2]" in text
    assert "\033[?25h" in text  # cursor always restored
