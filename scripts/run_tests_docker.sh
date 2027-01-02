#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
# 在服务器上跑测试（快）：把仓库源码挂到测试容器里，对着独立的测试库（默认 bili_hub_test）跑 pytest。
# 不碰线上库 bili_hub；跑完默认删除测试库。首次运行会自动构建测试镜像（生产镜像 + ffmpeg）。
#
# 用法（服务器上）：
#   bash scripts/run_tests_docker.sh                       # 全量
#   bash scripts/run_tests_docker.sh tests/test_probe_scheduler.py -q
# 环境变量：HUB_TEST_DB（默认 bili_hub_test）、KEEP_TEST_DB=1（保留测试库）、
#           HUB_TEST_IMAGE（默认 bili_audio_hub-test:latest）、HUB_BASE_IMAGE（默认 bili_audio_hub-hub:latest）
# ═══════════════════════════════════════════════════════════════
set -euo pipefail

SERVER_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$SERVER_PATH"

ENV_FILE="config/.env.local"
[ -f "$ENV_FILE" ] || { echo "[x] 缺少 $ENV_FILE"; exit 1; }
DSN="$(grep -E '^HUB_DSN=' "$ENV_FILE" | tail -1 | cut -d= -f2-)"
[ -n "$DSN" ] || { echo "[x] $ENV_FILE 里没有 HUB_DSN"; exit 1; }
ADMIN_DSN="${DSN%/*}/postgres"          # 同实例换到 postgres 维护库，用于建/删测试库
TEST_DB="${HUB_TEST_DB:-bili_hub_test}"
BASE_IMAGE="${HUB_BASE_IMAGE:-bili_audio_hub-hub:latest}"
IMAGE="${HUB_TEST_IMAGE:-bili_audio_hub-test:latest}"

# 只清理由本变量控制的测试库，绝不碰线上库 bili_hub
[ "$TEST_DB" != "bili_hub" ] || { echo "[x] HUB_TEST_DB 不能是线上库 bili_hub"; exit 1; }

if ! docker image inspect "$BASE_IMAGE" >/dev/null 2>&1; then
    echo "[x] 本地没有镜像 $BASE_IMAGE；先执行 bash scripts/deploy/git-server-deploy.sh"
    exit 1
fi
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "[test] 首次运行：构建测试镜像 $IMAGE（$BASE_IMAGE + ffmpeg）..."
    docker build --build-arg BASE_IMAGE="$BASE_IMAGE" -f docker/Dockerfile.test -t "$IMAGE" .
fi

NETWORK="$(docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}' bili_hub_api 2>/dev/null || true)"
[ -n "$NETWORK" ] || NETWORK="bili_audio_hub_default"

cleanup() {
    if [ "${KEEP_TEST_DB:-0}" != "1" ]; then
        docker exec bili_hub_pg psql -U hub_app -d postgres -q \
            -c "DROP DATABASE IF EXISTS \"${TEST_DB}\" WITH (FORCE)" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

echo "[test] image=${IMAGE} network=${NETWORK} db=${TEST_DB} args=${*:-tests -q}"
set +e
# 假密钥只为让「脱敏」用例有非空值可断言（绝不用于真实请求）；测试库与线上库隔离
docker run --rm --network "$NETWORK" -v "${SERVER_PATH}":/app -w /app \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -e HUB_PG_ADMIN_DSN="${ADMIN_DSN}" \
    -e HUB_TEST_DB="${TEST_DB}" \
    -e HUB_DB_USER="hub_app" \
    -e HF_AUDIO_TOKEN="hf_dummyTokenForTestOnly000000" \
    -e TG_BOT_TOKENS="123456789:AAFakeBotTokenForTestOnly" \
    -e TG_CHAT_ID="-1000000000000" \
    -e BILI_COOKIE="SESSDATA=dummyForTestOnly" \
    -e WATCHDOG_INTERVAL_SECONDS=86400 \
    -e PROBE_INTERVAL_SECONDS=86400 \
    "$IMAGE" python -m pytest -p no:cacheprovider "$@"
rc=$?
set -e
exit $rc
