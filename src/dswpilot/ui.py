"""Zero-dependency terminal UI: CJK-aware tables, raw-key menus, and progress bar."""
from __future__ import annotations

import builtins
import getpass
import os
import re
import sys
import unicodedata
import warnings
from collections.abc import Callable, Sequence

from dswpilot.errors import DswPilotError

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - Windows fallback
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ORIG_INPUT = builtins.input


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


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def display_width(text: str) -> int:
    """Compute monospace terminal column width (handles CJK wide chars and ANSI escapes)."""
    plain = strip_ansi(text)
    width = 0
    for ch in plain:
        if unicodedata.combining(ch):
            continue
        eaw = unicodedata.east_asian_width(ch)
        width += 2 if eaw in ("W", "F") else 1
    return width


def pad_right(text: str, target_width: int) -> str:
    extra = max(0, target_width - display_width(text))
    return f"{text}{' ' * extra}"


def format_status(status: str) -> str:
    """Apply consistent semantic color to PAI-DSW instance states."""
    if status == "Running":
        return green(status)
    if status in (
        "Queuing",
        "Starting",
        "Creating",
        "EnvPreparing",
        "ResourceAllocating",
        "Recovering",
    ):
        return yellow(status)
    if status == "Failed":
        return red(status)
    if status in ("Stopped", "Stopping"):
        return dim(status)
    return status


def heading(title: str) -> None:
    print(f"\n{bold(cyan(f'━━ {title} ━━'))}")


def step_heading(step: int, total: int, title: str) -> None:
    badge = cyan(f"[{step}/{total}]")
    print(f"\n{bold(f'━━ {badge} {title} ━━')}")


def ok(msg: str) -> None:
    print(f"  {green('✔')} {msg}")


def info(msg: str) -> None:
    print(f"  {cyan('ℹ')} {msg}")


def warn(msg: str) -> None:
    print(f"  {yellow('!')} {msg}")


def err(msg: str) -> None:
    print(f"{red('错误：')}{msg}", file=sys.stderr)


def is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _can_use_raw_menu() -> bool:
    if os.environ.get("DSWPILOT_PLAIN_UI") == "1":
        return False
    if os.environ.get("TERM") in (None, "", "dumb"):
        return False
    if termios is None or tty is None:
        return False
    if builtins.input is not _ORIG_INPUT:
        # Respect test/script monkeypatching of `builtins.input`.
        return False
    if not is_interactive():
        return False
    try:
        termios.tcgetattr(sys.stdin.fileno())
    except (OSError, ValueError):
        return False
    return True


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


def decode_key_sequence(seq: str) -> str:
    """Translate raw terminal key bytes into semantic menu actions."""
    if seq in ("\x03",):
        return "interrupt"
    if seq in ("\r", "\n"):
        return "enter"
    if seq == " ":
        return "space"
    if seq in ("a", "A"):
        return "toggle_all"
    if seq in ("\x1b[A", "\x1bOA", "k", "K"):
        return "up"
    if seq in ("\x1b[B", "\x1bOB", "j", "J"):
        return "down"
    if seq in ("\x1b", "q", "Q"):
        return "escape"
    return "noop"


def _read_raw_key(fd: int) -> str:
    ch = os.read(fd, 1).decode("utf-8", errors="ignore")
    if ch != "\x1b":
        return ch
    # Read potential CSI/SS3 arrow key suffix without blocking forever on lone Esc.
    import select

    buf = ch
    for _ in range(2):
        ready, _, _ = select.select([fd], [], [], 0.03)
        if not ready:
            break
        buf += os.read(fd, 1).decode("utf-8", errors="ignore")
    return buf


def _clear_and_redraw(lines: Sequence[str], prev_count: int) -> int:
    out = sys.stdout
    if prev_count > 0:
        out.write(f"\033[{prev_count}A")
    for line in lines:
        out.write(f"\r\033[2K{line}\n")
    if prev_count > len(lines):
        for _ in range(prev_count - len(lines)):
            out.write("\r\033[2K\n")
        out.write(f"\033[{prev_count - len(lines)}A")
    out.flush()
    return len(lines)


def _run_raw_single_menu(
    label: str,
    options: Sequence[str],
    default_index: int,
) -> int:
    assert termios is not None and tty is not None
    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    cursor = max(0, min(default_index, len(options) - 1))
    rendered_lines = 0

    def build_lines() -> list[str]:
        rows = [bold(f"? {label}")]
        for idx, text in enumerate(options):
            if idx == cursor:
                rows.append(f"  {cyan('❯')} {bold(text)}")
            else:
                rows.append(f"    {text}")
        rows.append(dim("  ↑/↓ 移动 · Enter 确认 · Ctrl+C 取消"))
        return rows

    try:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        tty.setraw(fd)
        rendered_lines = _clear_and_redraw(build_lines(), 0)
        while True:
            action = decode_key_sequence(_read_raw_key(fd))
            if action == "interrupt":
                raise KeyboardInterrupt
            if action == "up":
                cursor = (cursor - 1) % len(options)
            elif action == "down":
                cursor = (cursor + 1) % len(options)
            elif action == "enter":
                break
            else:
                continue
            rendered_lines = _clear_and_redraw(build_lines(), rendered_lines)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

    summary = [f"{green('✔')} {bold(label)}：{cyan(strip_ansi(options[cursor]))}"]
    _clear_and_redraw(summary, rendered_lines)
    return cursor


def _run_raw_multi_menu(
    label: str,
    options: Sequence[str],
    default_indices: Sequence[int],
) -> list[int]:
    assert termios is not None and tty is not None
    fd = sys.stdin.fileno()
    old_attrs = termios.tcgetattr(fd)
    selected: set[int] = {i for i in default_indices if 0 <= i < len(options)}
    cursor = min(selected) if selected else 0
    rendered_lines = 0
    notice = ""

    def build_lines() -> list[str]:
        rows = [bold(f"? {label}")]
        for idx, text in enumerate(options):
            pointer = cyan("❯") if idx == cursor else " "
            box = green("[✓]") if idx in selected else dim("[ ]")
            line_text = bold(text) if idx == cursor else text
            rows.append(f"  {pointer} {box} {line_text}")
        hint = f"  ↑/↓ 移动 · Space 勾选 · a 全选/清空 · Enter 确认（已选 {len(selected)} 项）"
        rows.append(yellow(f"  ! {notice}") if notice else dim(hint))
        return rows

    try:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        tty.setraw(fd)
        rendered_lines = _clear_and_redraw(build_lines(), 0)
        while True:
            action = decode_key_sequence(_read_raw_key(fd))
            notice = ""
            if action == "interrupt":
                raise KeyboardInterrupt
            if action == "up":
                cursor = (cursor - 1) % len(options)
            elif action == "down":
                cursor = (cursor + 1) % len(options)
            elif action == "space":
                if cursor in selected:
                    selected.remove(cursor)
                else:
                    selected.add(cursor)
            elif action == "toggle_all":
                if len(selected) == len(options):
                    selected.clear()
                else:
                    selected = set(range(len(options)))
            elif action == "enter":
                if not selected:
                    notice = "请至少按空格键勾选 1 项后再确认"
                else:
                    break
            else:
                continue
            rendered_lines = _clear_and_redraw(build_lines(), rendered_lines)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

    ordered = sorted(selected)
    chosen_preview = "、".join(
        strip_ansi(options[i]).split()[0] if strip_ansi(options[i]).split() else f"#{i + 1}"
        for i in ordered
    )
    summary = [f"{green('✔')} {bold(label)}：已选 {len(ordered)} 项（{cyan(chosen_preview)}）"]
    _clear_and_redraw(summary, rendered_lines)
    return ordered


def prompt_choice(
    label: str,
    items: Sequence[str],
    *,
    default_index: int = 0,
    allow_custom: str | None = None,
) -> tuple[int, str]:
    """Display an interactive single-choice menu (arrow keys in TTY, numbered fallback otherwise).

    If `allow_custom` is given, an extra option is appended and returns (-1, "").
    """
    all_options = list(items)
    if allow_custom is not None:
        all_options.append(allow_custom)

    if all_options and _can_use_raw_menu():
        idx = _run_raw_single_menu(label, all_options, default_index)
        if allow_custom is not None and idx == len(items):
            return -1, ""
        return idx, items[idx]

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
    """Display an interactive multi-choice menu (Space checkboxes in TTY, numbered fallback otherwise)."""
    valid_defaults = [i for i in default_indices if 0 <= i < len(items)] or ([0] if items else [])

    if items and _can_use_raw_menu():
        return _run_raw_multi_menu(label, items, valid_defaults)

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
    """Render an aligned table accounting for CJK wide characters and ANSI color escapes."""
    widths = [display_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], display_width(cell))

    header_line = "  " + "  ".join(bold(pad_right(h, widths[i])) for i, h in enumerate(headers))
    sep_line = "  " + dim("  ".join("─" * widths[i] for i in range(len(headers))))
    lines = [header_line, sep_line]
    for row in rows:
        lines.append("  " + "  ".join(pad_right(row[i], widths[i]) for i in range(len(headers))))
    return "\n".join(lines)


def render_unified_diff(diff_lines: Sequence[str], *, indent: str = "  ") -> str:
    """Colorize unified diff lines for readable terminal review."""
    rendered: list[str] = []
    for line in diff_lines:
        if line.startswith(("---", "+++")):
            rendered.append(f"{indent}{dim(line)}")
        elif line.startswith("@@"):
            rendered.append(f"{indent}{cyan(line)}")
        elif line.startswith("+"):
            rendered.append(f"{indent}{green(line)}")
        elif line.startswith("-"):
            rendered.append(f"{indent}{red(line)}")
        else:
            rendered.append(f"{indent}{line}")
    return "\n".join(rendered)


def render_progress_bar(downloaded: int, total: int | None, *, width: int = 24) -> str:
    """Format a compact single-line download progress bar."""
    mb_done = downloaded / (1024 * 1024)
    if total and total > 0:
        ratio = max(0.0, min(1.0, downloaded / total))
        filled = int(round(ratio * width))
        bar = "█" * filled + "░" * (width - filled)
        mb_total = total / (1024 * 1024)
        pct = int(ratio * 100)
        return f"[{bar}] {pct:3d}%  {mb_done:5.1f} / {mb_total:.1f} MB"
    return f"已下载 {mb_done:.1f} MB..."


def make_download_progress_callback(prefix: str = "  下载中 ") -> tuple[Callable[[int, int | None], None], Callable[[], None]]:
    """Create (on_progress, finish) callbacks that render an in-place TTY progress bar."""
    tty_out = sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
    printed = False

    def on_progress(downloaded: int, total: int | None) -> None:
        nonlocal printed
        if not tty_out:
            return
        bar = render_progress_bar(downloaded, total)
        sys.stdout.write(f"\r\033[2K{cyan(prefix)}{bar}")
        sys.stdout.flush()
        printed = True

    def finish() -> None:
        if printed:
            sys.stdout.write("\n")
            sys.stdout.flush()

    return on_progress, finish
