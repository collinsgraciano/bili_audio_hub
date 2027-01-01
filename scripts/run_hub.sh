#!/usr/bin/env bash
# 本地启动 Hub（读取项目根目录 .env.local；HUB_DSN 指向独立库 bili_hub）
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f .env.local ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env.local
  set +a
fi
PY="${PYTHON_BIN:-python}"
exec "$PY" -u -m hub "$@"
