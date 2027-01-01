#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
#  bili_audio_hub 服务器端部署脚本
#  在服务器上运行：git pull → 检查配置 → 智能构建 → 重启 → 健康检查
#
#  用法（SSH 登录服务器后）：
#    cd /root/bili_audio_hub
#    bash scripts/deploy/git-server-deploy.sh
# ═══════════════════════════════════════════════════════════════

set -euo pipefail

SERVER_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${SERVER_PATH}"

# ─── 检测 docker compose 命令（优先 v2）───
if docker compose version >/dev/null 2>&1; then
    DC="docker compose"
elif docker-compose version >/dev/null 2>&1; then
    DC="docker-compose"
else
    echo "  [x] 未找到 docker compose 命令，请安装 Docker"
    exit 1
fi

COMPOSE_FILE="docker-compose.prod.yml"
ENV_FILE="config/.env.local"

echo "═══════════════════════════════════════════════════════════"
echo "  bili_audio_hub 部署开始 — $(date '+%Y-%m-%d %H:%M:%S')"
echo "  路径: ${SERVER_PATH}"
echo "═══════════════════════════════════════════════════════════"

# ─── 1. 拉取最新代码 ───
if [ -d .git ]; then
    echo "[1/3] git pull..."
    OLD_SCRIPT_HASH=$(md5sum "${BASH_SOURCE[0]}" 2>/dev/null | awk '{print $1}' || echo "")
    git pull --ff-only || git pull
    echo "  当前版本: $(git rev-parse --short HEAD)"
    NEW_SCRIPT_HASH=$(md5sum "${BASH_SOURCE[0]}" 2>/dev/null | awk '{print $1}' || echo "")
    if [ "$OLD_SCRIPT_HASH" != "$NEW_SCRIPT_HASH" ] && [ -z "${DEPLOY_SCRIPT_REEXECED:-}" ]; then
        echo "  > 部署脚本自身有更新，自动重新执行新版本..."
        export DEPLOY_SCRIPT_REEXECED=1
        exec bash "${BASH_SOURCE[0]}" "$@"
    fi
else
    echo "[1/3] 非 git 工作目录，跳过 git pull"
fi
echo ""

# ─── 2. 检查 / 首次生成配置 ───
echo "[2/3] 检查 ${ENV_FILE}..."
FIRST_RUN=false
if [ ! -f "$ENV_FILE" ]; then
    FIRST_RUN=true
    mkdir -p config
    cp config/.env.example "$ENV_FILE"
    rand_hex() { python3 -c "import secrets;print(secrets.token_hex($1))"; }
    DB_PW=$(rand_hex 16)
    ADMIN_KEY=$(rand_hex 16)
    BOOT_KEY=$(rand_hex 16)
    sed -i "s|^HUB_DB_PASSWORD=.*|HUB_DB_PASSWORD=${DB_PW}|" "$ENV_FILE"
    sed -i "s|^HUB_DSN=.*|HUB_DSN=postgresql://hub_app:${DB_PW}@postgres:5432/bili_hub|" "$ENV_FILE"
    sed -i "s|^HUB_ADMIN_KEY=.*|HUB_ADMIN_KEY=${ADMIN_KEY}|" "$ENV_FILE"
    sed -i "s|^HUB_WORKER_BOOTSTRAP_KEY=.*|HUB_WORKER_BOOTSTRAP_KEY=${BOOT_KEY}|" "$ENV_FILE"
    echo "  > 已生成 ${ENV_FILE}（随机数据库口令 / 管理密钥 / 引导密钥）"
    echo "  > 请按需在文件中补填 TG_CHAT_ID / TG_BOT_TOKENS / HF_AUDIO_TOKEN（也可稍后在管理台配置中心填写）"
else
    echo "  ${ENV_FILE} 已存在"
fi
chmod 600 "$ENV_FILE" 2>/dev/null || true
echo ""

# ─── 3. 智能构建与重启 ───
echo "[3/3] Docker 构建与重启..."
NEED_BUILD=false

REQ_HASH_FILE=".cache_req_hash"
CUR_REQ_HASH=$(md5sum requirements.txt 2>/dev/null | awk '{print $1}' || echo "none")
LAST_REQ_HASH=$(cat "$REQ_HASH_FILE" 2>/dev/null || echo "")
if [ "$CUR_REQ_HASH" != "$LAST_REQ_HASH" ]; then
    NEED_BUILD=true
    echo "  > requirements.txt 有变更"
fi

DOCKER_HASH_FILE=".cache_docker_hash"
CUR_DOCKER_HASH=$(cat docker/Dockerfile.hub docker-compose.prod.yml 2>/dev/null | md5sum | awk '{print $1}' || echo "none")
LAST_DOCKER_HASH=$(cat "$DOCKER_HASH_FILE" 2>/dev/null || echo "")
if [ "$CUR_DOCKER_HASH" != "$LAST_DOCKER_HASH" ]; then
    NEED_BUILD=true
    echo "  > Dockerfile / compose 有变更"
fi

SRC_HASH_FILE=".cache_src_hash"
CUR_SRC_HASH=$(find hub/ hub_worker/ migrations/ scripts/ -type f \( -name '*.py' -o -name '*.html' -o -name '*.sql' -o -name '*.sh' \) 2>/dev/null | sort | xargs cat 2>/dev/null | md5sum | awk '{print $1}' || echo "none")
LAST_SRC_HASH=$(cat "$SRC_HASH_FILE" 2>/dev/null || echo "")
if [ "$CUR_SRC_HASH" != "$LAST_SRC_HASH" ]; then
    NEED_BUILD=true
    echo "  > 源代码有变更"
fi

if [ "$NEED_BUILD" = true ]; then
    echo "  正在构建镜像..."
    $DC --env-file "$ENV_FILE" -f "$COMPOSE_FILE" build
    echo "$CUR_REQ_HASH" > "$REQ_HASH_FILE"
    echo "$CUR_DOCKER_HASH" > "$DOCKER_HASH_FILE"
    echo "$CUR_SRC_HASH" > "$SRC_HASH_FILE"
else
    echo "  依赖与源码均未变更，跳过构建"
fi

echo "  重启服务..."
# 先 down 再 up：避免容器重建时同名冲突；down 不带 -v，pgdata 命名卷数据保留
$DC --env-file "$ENV_FILE" -f "$COMPOSE_FILE" down --remove-orphans
$DC --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d
echo ""

# ─── 4. 健康检查 ───
echo "[4/4] 等待服务就绪..."
sleep 2
for i in $(seq 1 30); do
    if curl -sf http://127.0.0.1:8000/health >/dev/null 2>&1; then
        echo "  ✓ Hub /health 就绪"
        break
    fi
    if [ $i -eq 30 ]; then
        echo "  [!] Hub 未就绪，查看日志:"
        $DC --env-file "$ENV_FILE" -f "$COMPOSE_FILE" logs --tail 30 hub
        exit 1
    fi
    sleep 2
done

ADMIN_HTTP=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/admin || true)
if [ "$ADMIN_HTTP" = "200" ]; then
    echo "  ✓ 管理台页面 /admin 就绪"
else
    echo "  [!] 管理台页面异常 HTTP ${ADMIN_HTTP}"
fi

echo ""
echo "─── 服务状态 ───"
$DC --env-file "$ENV_FILE" -f "$COMPOSE_FILE" ps

echo ""
echo "═══════════════════════════════════════════════════════════"
echo "  部署完成 — $(date '+%H:%M:%S')"
echo "  管理台:   http://$(hostname -I | awk '{print $1}'):8000/admin"
echo "  健康检查: http://$(hostname -I | awk '{print $1}'):8000/health"
if [ "$FIRST_RUN" = true ]; then
    echo "  管理密钥: $(grep -E '^HUB_ADMIN_KEY=' "$ENV_FILE" | head -1 | cut -d= -f2-)"
    echo "  引导密钥: $(grep -E '^HUB_WORKER_BOOTSTRAP_KEY=' "$ENV_FILE" | head -1 | cut -d= -f2-)"
fi
echo "═══════════════════════════════════════════════════════════"
