#!/usr/bin/env bash
# 本地启动 Worker（阶段一本地测试：--local 直接从 .env.local 读 TG/HF 配置，不走 /config 下发）
# 用法：scripts/run_worker.sh [--slots 4] [--max-jobs 0] [--idle-exit 3] [--runtime local] [--display-name xxx]
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f .env.local ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env.local
  set +a
fi
PY="${PYTHON_BIN:-python}"
SLOTS="${WORKER_SLOTS:-2}"
exec "$PY" -u -m hub_worker \
  --hub "${HUB_URL:-http://127.0.0.1:8000}" \
  --local \
  --slots "$SLOTS" \
  "$@"
