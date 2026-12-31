#!/bin/bash
set -eu
cd "$(dirname "$0")"
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
if ! command -v node >/dev/null || ! command -v npm >/dev/null; then
  echo "请先安装 Apple Silicon 版 Node.js 22.12 或更新版本（含 npm）。"
  exit 1
fi
exec node desktop/scripts/build-macos.cjs --product-config clihub/product.json "$@"
