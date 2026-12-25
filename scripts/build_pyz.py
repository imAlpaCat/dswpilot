#!/usr/bin/env python3
"""Build a standalone, zero-dependency executable zipapp (`dist/dswpilot.pyz`)."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_PKG = ROOT / "src" / "dswpilot"
DIST_DIR = ROOT / "dist"
TARGET_PYZ = DIST_DIR / "dswpilot.pyz"
TARGET_SHA = DIST_DIR / "dswpilot.pyz.sha256"


def main() -> int:
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="dswpilot-pyz-") as tmp:
        stage = Path(tmp) / "stage"
        shutil.copytree(
            SRC_PKG,
            stage / "dswpilot",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store"),
        )
        zipapp.create_archive(
            stage,
            target=TARGET_PYZ,
            interpreter="/usr/bin/env python3",
            main="dswpilot.cli:entrypoint",
            compressed=True,
        )
    os.chmod(TARGET_PYZ, 0o755)
    digest = hashlib.sha256(TARGET_PYZ.read_bytes()).hexdigest()
    TARGET_SHA.write_text(f"{digest}  {TARGET_PYZ.name}\n", encoding="utf-8")
    size_kb = TARGET_PYZ.stat().st_size / 1024
    print(f"Built {TARGET_PYZ} ({size_kb:.1f} KiB) sha256={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
