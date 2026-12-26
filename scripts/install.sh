#!/usr/bin/env bash
# dswpilot 单文件独立安装脚本（零外部依赖 .pyz 可执行包）。
#
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/imAlpaCat/dswpilot/main/scripts/install.sh | bash
#
# 可选环境变量：
#   DSWPILOT_REPO         GitHub 仓库（默认：imAlpaCat/dswpilot）
#   DSWPILOT_VERSION      发布版本 tag（默认：latest）
#   DSWPILOT_INSTALL_DIR  安装目录（默认：~/.local/bin）
#   DSWPILOT_GH_PROXY     可选：GitHub 下载加速/镜像前缀（如 https://ghfast.top/）
set -euo pipefail

REPO="${DSWPILOT_REPO:-imAlpaCat/dswpilot}"
VERSION="${DSWPILOT_VERSION:-latest}"
INSTALL_DIR="${DSWPILOT_INSTALL_DIR:-$HOME/.local/bin}"
GH_PROXY="${DSWPILOT_GH_PROXY:-}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "错误：运行 dswpilot 需要 python3（3.10 及以上版本）。" >&2
  exit 1
fi

python3 - <<'PY'
import sys
if sys.version_info < (3, 10):
    sys.stderr.write(
        f"错误：需要 Python 3.10 及以上版本（当前检测到 {sys.version.split()[0]}）。\n"
    )
    sys.exit(1)
PY

if [ "$VERSION" = "latest" ]; then
  RAW_BASE_URL="https://github.com/${REPO}/releases/latest/download"
else
  RAW_BASE_URL="https://github.com/${REPO}/releases/download/${VERSION}"
fi

if [ -n "$GH_PROXY" ]; then
  BASE_URL="${GH_PROXY%/}/${RAW_BASE_URL}"
else
  BASE_URL="${RAW_BASE_URL}"
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "正在从 ${BASE_URL} 下载 dswpilot (${VERSION})..."
curl -fsSL "${BASE_URL}/dswpilot.pyz" -o "${TMP_DIR}/dswpilot.pyz"

if curl -fsSL "${BASE_URL}/dswpilot.pyz.sha256" -o "${TMP_DIR}/dswpilot.pyz.sha256" 2>/dev/null; then
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$TMP_DIR" && sha256sum -c dswpilot.pyz.sha256)
  elif command -v shasum >/dev/null 2>&1; then
    (cd "$TMP_DIR" && shasum -a 256 -c dswpilot.pyz.sha256)
  else
    echo "警告：未找到 sha256sum / shasum，已跳过 SHA-256 校验。" >&2
  fi
else
  echo "警告：未获取到校验文件 dswpilot.pyz.sha256，已跳过 SHA-256 校验。" >&2
fi

mkdir -p "$INSTALL_DIR"
install -m 0755 "${TMP_DIR}/dswpilot.pyz" "${INSTALL_DIR}/dswpilot"

echo "安装成功：$("${INSTALL_DIR}/dswpilot" --version) -> ${INSTALL_DIR}/dswpilot"

case ":${PATH}:" in
  *":${INSTALL_DIR}:"*) ;;
  *)
    echo "提示：请将 ${INSTALL_DIR} 加入 PATH："
    echo "  export PATH=\"${INSTALL_DIR}:\$PATH\""
    ;;
esac

echo "下一步：运行 'dswpilot connect' 按引导完成账号登录、密钥配置与 4090 实例直连。"
