"""Zero-dependency terminal UI helpers with automatic TTY and NO_COLOR detection."""
from __future__ import annotations

import getpass
import os
import sys
import warnings
from collections.abc import Sequence

from dswpilot.errors import DswPilotError


def _colors_enabled() -> bool:
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    return sys.stdout.isatty()


def _style(text: str, code: str) -> str:
    if not _colors_enabled():
        return text
    return f"\033[{code}m{text}\033[0m"


def bold(text: str) -> str:
    return _style(text, "1")


def dim(text: str) -> str:
    return _style(text, "2")


def cyan(text: str) -> str:
    return _style(text, "36")


def green(text: str) -> str:
    return _style(text, "32")


def yellow(text: str) -> str:
    return _style(text, "33")


def red(text: str) -> str:
    return _style(text, "31")


def heading(title: str) -> None:
    print(f"\n{bold(cyan(f'== {title} =='))}")


def ok(msg: str) -> None:
    print(f"  {green('[OK]')} {msg}")


def info(msg: str) -> None:
    print(f"  {cyan('[INFO]')} {msg}")


def warn(msg: str) -> None:
    print(f"  {yellow('[WARN]')} {msg}")


def err(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)


def is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def prompt_text(label: str, *, default: str = "", allow_empty: bool = False) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        val = input(f"{label}{suffix}: ").strip()
        if not val:
            if default:
                return default
            if allow_empty:
                return ""
            print("  Input cannot be empty. Please try again.")
            continue
        return val


def prompt_secret(label: str, *, allow_empty: bool = False) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            while True:
                val = getpass.getpass(f"{label}: ").strip()
                if not val and not allow_empty:
                    print("  Input cannot be empty. Please try again.")
                    continue
                return val
        except getpass.GetPassWarning as exc:
            raise DswPilotError(
                "Terminal cannot hide secret input safely; aborted."
            ) from exc


def prompt_confirm(label: str, *, default: bool = True) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    while True:
        ans = input(f"{label} {hint}: ").strip().lower()
        if not ans:
            return default
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False
        print("  Please answer y or n.")


def prompt_choice(
    label: str,
    items: Sequence[str],
    *,
    default_index: int = 0,
    allow_custom: str | None = None,
) -> tuple[int, str]:
    """Display a numbered menu and return (selected_index, value).

    If `allow_custom` is given, an extra option is appended and returns (-1, custom_input).
    """
    for idx, text in enumerate(items, start=1):
        marker = cyan("*") if (idx - 1) == default_index else " "
        print(f"  {marker} [{idx}] {text}")
    custom_num: int | None = None
    if allow_custom is not None:
        custom_num = len(items) + 1
        print(f"    [{custom_num}] {allow_custom}")

    default_num = default_index + 1 if items else (custom_num or 1)
    max_num = custom_num if custom_num is not None else len(items)
    while True:
        raw = input(f"{label} [1-{max_num}, default {default_num}]: ").strip()
        if not raw:
            choice = default_num
        elif raw.isdecimal():
            choice = int(raw)
        else:
            print(f"  Enter a number between 1 and {max_num}.")
            continue
        if custom_num is not None and choice == custom_num:
            return -1, ""
        if 1 <= choice <= len(items):
            return choice - 1, items[choice - 1]
        print(f"  Enter a number between 1 and {max_num}.")


def render_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], len(cell))
    lines = ["  " + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))]
    lines.append("  " + "  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  " + "  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))
    return "\n".join(lines)
