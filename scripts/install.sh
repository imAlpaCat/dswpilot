#!/usr/bin/env bash
# Standalone installer for dswpilot (single-file zero-dependency .pyz executable).
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/imAlpaCat/dswpilot/main/scripts/install.sh | bash
#
# Environment overrides:
#   DSWPILOT_REPO         GitHub repo slug (default: imAlpaCat/dswpilot)
#   DSWPILOT_VERSION      Release tag (default: latest)
#   DSWPILOT_INSTALL_DIR  Destination bin directory (default: ~/.local/bin)
set -euo pipefail

REPO="${DSWPILOT_REPO:-imAlpaCat/dswpilot}"
VERSION="${DSWPILOT_VERSION:-latest}"
INSTALL_DIR="${DSWPILOT_INSTALL_DIR:-$HOME/.local/bin}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 (>= 3.10) is required to run dswpilot." >&2
  exit 1
fi

python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    sys.stderr.write(
        f"error: Python 3.10+ is required (found {sys.version.split()[0]}).\n"
    )
    sys.exit(1)
PY

if [ "$VERSION" = "latest" ]; then
  BASE_URL="https://github.com/${REPO}/releases/latest/download"
else
  BASE_URL="https://github.com/${REPO}/releases/download/${VERSION}"
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "Downloading dswpilot (${VERSION}) from ${BASE_URL}..."
curl -fsSL "${BASE_URL}/dswpilot.pyz" -o "${TMP_DIR}/dswpilot.pyz"

if curl -fsSL "${BASE_URL}/dswpilot.pyz.sha256" -o "${TMP_DIR}/dswpilot.pyz.sha256" 2>/dev/null; then
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$TMP_DIR" && sha256sum -c dswpilot.pyz.sha256)
  elif command -v shasum >/dev/null 2>&1; then
    (cd "$TMP_DIR" && shasum -a 256 -c dswpilot.pyz.sha256)
  else
    echo "warning: neither sha256sum nor shasum found; skipped SHA-256 verification." >&2
  fi
else
  echo "warning: checksum file dswpilot.pyz.sha256 not available; skipped SHA-256 verification." >&2
fi

mkdir -p "$INSTALL_DIR"
install -m 0755 "${TMP_DIR}/dswpilot.pyz" "${INSTALL_DIR}/dswpilot"

echo "Installed: $("${INSTALL_DIR}/dswpilot" --version) -> ${INSTALL_DIR}/dswpilot"

case ":${PATH}:" in
  *":${INSTALL_DIR}:"*) ;;
  *)
    echo "Hint: add ${INSTALL_DIR} to your PATH:"
    echo "  export PATH=\"${INSTALL_DIR}:\$PATH\""
    ;;
esac

echo "Next step: run 'dswpilot connect' to set up your account, SSH keys, and instance."
