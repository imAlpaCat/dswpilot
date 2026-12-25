# Contributing to dswpilot

Thanks for your interest in improving `dswpilot`!

## Guiding Principles

- **Zero runtime dependencies**: `src/dswpilot/` must rely solely on the Python 3.10+ standard library so standalone `.pyz` distribution stays instant and portable on bare Linux/macOS machines.
- **Safety first**: Never log or print raw AccessKeys, STS tokens, or private keys. Always preserve `0600` permissions on credential files and back up `~/.ssh/config` before editing.
- **Explicit errors**: Fail loudly on auth, ownership, or state mismatches rather than silently falling back.

## Local Development

```bash
# Run offline unit tests (no Alibaba Cloud credentials required)
PYTHONPATH=src python3 -m pytest

# Build standalone executable
python3 scripts/build_pyz.py
./dist/dswpilot.pyz --version
```

## Pull Requests

1. Add or update unit tests under `tests/` for every behavioral change.
2. Keep commits focused and descriptive.
3. Ensure `pytest`, `ruff check`, `mypy src`, and `scripts/build_pyz.py` all pass cleanly.
