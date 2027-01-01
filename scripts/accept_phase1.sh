#!/usr/bin/env bash
# 阶段一验收包装：加载 .env.local 后运行 scripts/accept_phase1.py
# 用法：scripts/accept_phase1.sh [--hub http://127.0.0.1:8000] [--offline]
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f .env.local ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env.local
  set +a
fi
PY="${PYTHON_BIN:-python}"
exec "$PY" -u scripts/accept_phase1.py "$@"
