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
    print(f"错误：{msg}", file=sys.stderr)


def is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def prompt_text(label: str, *, default: str = "", allow_empty: bool = False) -> str:
    suffix = f" [默认: {default}]" if default else ""
    while True:
        val = input(f"{label}{suffix}: ").strip()
        if not val:
            if default:
                return default
            if allow_empty:
                return ""
            print("  输入不能为空，请重新输入。")
            continue
        return val


def prompt_secret(label: str, *, allow_empty: bool = False) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            while True:
                val = getpass.getpass(f"{label}: ").strip()
                if not val and not allow_empty:
                    print("  输入不能为空，请重新输入。")
                    continue
                return val
        except getpass.GetPassWarning as exc:
            raise DswPilotError("当前终端无法安全隐藏敏感输入，已取消操作。") from exc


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
        print("  请输入 y 或 n。")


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
        raw = input(f"{label} [1-{max_num}，默认 {default_num}]: ").strip()
        if not raw:
            choice = default_num
        elif raw.isdecimal():
            choice = int(raw)
        else:
            print(f"  请输入 1 到 {max_num} 之间的数字。")
            continue
        if custom_num is not None and choice == custom_num:
            return -1, ""
        if 1 <= choice <= len(items):
            return choice - 1, items[choice - 1]
        print(f"  请输入 1 到 {max_num} 之间的数字。")


def parse_multi_selection(raw: str, total: int, default_indices: Sequence[int]) -> list[int]:
    """Parse flexible multi-choice input (`1`, `1,3`, `1 2`, `1-3`, `all`) into 0-based indices."""
    text = raw.strip().lower()
    if not text:
        return [i for i in default_indices if 0 <= i < total]
    if text in ("all", "a", "*"):
        return list(range(total))

    tokens = [tok for tok in text.replace("，", ",").replace(",", " ").split() if tok]
    if not tokens:
        raise ValueError("未输入有效编号。")

    selected: list[int] = []
    seen: set[int] = set()
    for tok in tokens:
        if "-" in tok:
            parts = tok.split("-")
            if len(parts) != 2 or not parts[0].isdecimal() or not parts[1].isdecimal():
                raise ValueError(f"无法识别的范围 {tok!r}，示例：1-3")
            start, end = int(parts[0]), int(parts[1])
            if start < 1 or end > total or start > end:
                raise ValueError(f"范围 {tok!r} 超出可选区间 1-{total}")
            for num in range(start, end + 1):
                idx = num - 1
                if idx not in seen:
                    seen.add(idx)
                    selected.append(idx)
        elif tok.isdecimal():
            num = int(tok)
            if not (1 <= num <= total):
                raise ValueError(f"编号 {num} 超出可选区间 1-{total}")
            idx = num - 1
            if idx not in seen:
                seen.add(idx)
                selected.append(idx)
        else:
            raise ValueError(f"无法识别的输入 {tok!r}，请输入编号（如 1,2 或 1-3 或 all）")

    if not selected:
        raise ValueError("至少需要选择一项。")
    return selected


def prompt_multi_choice(
    label: str,
    items: Sequence[str],
    *,
    default_indices: Sequence[int] = (0,),
) -> list[int]:
    """Display a numbered menu supporting single or multiple selections (`1,2`, `1-3`, `all`)."""
    valid_defaults = [i for i in default_indices if 0 <= i < len(items)] or ([0] if items else [])
    default_set = set(valid_defaults)
    for idx, text in enumerate(items, start=1):
        marker = cyan("*") if (idx - 1) in default_set else " "
        print(f"  {marker} [{idx}] {text}")

    default_hint = ",".join(str(i + 1) for i in valid_defaults)
    prompt_str = f"{label}（支持多选，如 1,2 / 1-3 / all，默认 {default_hint}）: "
    while True:
        raw = input(prompt_str)
        try:
            chosen = parse_multi_selection(raw, len(items), valid_defaults)
        except ValueError as exc:
            print(f"  {exc}")
            continue
        return chosen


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
