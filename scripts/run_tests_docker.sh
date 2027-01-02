#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
# 在服务器上跑测试（快）：复用生产镜像（已装 pytest/httpx），把仓库源码挂到 /app，
# 用临时容器对着独立的测试库（默认 bili_hub_test）跑；不碰线上库 bili_hub，跑完默认删测试库。
#
# 用法（服务器上）：
#   bash scripts/run_tests_docker.sh                       # 全量
#   bash scripts/run_tests_docker.sh tests/test_probe_scheduler.py -q
# 环境变量：HUB_TEST_DB（默认 bili_hub_test）、KEEP_TEST_DB=1（保留测试库）、HUB_TEST_IMAGE
# ═══════════════════════════════════════════════════════════════
set -euo pipefail

SERVER_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$SERVER_PATH"

ENV_FILE="config/.env.local"
[ -f "$ENV_FILE" ] || { echo "[x] 缺少 $ENV_FILE"; exit 1; }
DSN="$(grep -E '^HUB_DSN=' "$ENV_FILE" | tail -1 | cut -d= -f2-)"
[ -n "$DSN" ] || { echo "[x] $ENV_FILE 里没有 HUB_DSN"; exit 1; }
ADMIN_DSN="${DSN%/*}/postgres"          # 同实例换到 postgres 维护库，用于建/删测试库
TEST_DB="${HUB_TEST_DB:-bili_hub_test}"
IMAGE="${HUB_TEST_IMAGE:-bili_audio_hub-hub:latest}"

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "[x] 本地没有镜像 $IMAGE；先执行 bash scripts/deploy/git-server-deploy.sh，或设置 HUB_TEST_IMAGE"
    exit 1
fi

NETWORK="$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}' bili_hub_api 2>/dev/null || true)"
[ -n "$NETWORK" ] || NETWORK="bili_audio_hub_default"

# 只清理由本变量控制的测试库，绝不碰线上库 bili_hub
[ "$TEST_DB" != "bili_hub" ] || { echo "[x] HUB_TEST_DB 不能是线上库 bili_hub"; exit 1; }

cleanup() {
    if [ "${KEEP_TEST_DB:-0}" != "1" ]; then
        docker exec bili_hub_pg psql -U hub_app -d postgres -q \
            -c "DROP DATABASE IF EXISTS \"${TEST_DB}\" WITH (FORCE)" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

echo "[test] image=${IMAGE} network=${NETWORK} db=${TEST_DB} args=${*:-tests -q}"
set +e
docker run --rm --network "$NETWORK" -v "${SERVER_PATH}":/app -w /app \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -e HUB_PG_ADMIN_DSN="${ADMIN_DSN}" \
    -e HUB_TEST_DB="${TEST_DB}" \
    -e HUB_DB_USER="hub_app" \
    -e WATCHDOG_INTERVAL_SECONDS=86400 \
    -e PROBE_INTERVAL_SECONDS=86400 \
    "$IMAGE" python -m pytest -p no:cacheprovider "$@"
rc=$?
set -e
exit $rc
