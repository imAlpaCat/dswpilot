"""Module entrypoint for `python -m dswpilot` and standalone `.pyz` execution."""
from __future__ import annotations

from dswpilot.cli import entrypoint

if __name__ == "__main__":
    raise SystemExit(entrypoint())
