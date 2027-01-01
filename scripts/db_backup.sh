#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
# bili_hub 数据库备份（本项目独立 PG 容器 bili_hub_pg，与 yt 项目同款 postgres:16-alpine）
# 建议在生产 VPS（117.55.234.219）上执行：
#   bash scripts/db_backup.sh                    # 备份到 /root/backups/bili_hub/，保留最近 14 份
#   bash scripts/db_backup.sh /path/to/dir       # 指定输出目录
# 恢复（示例，在生产 VPS 上）：
#   docker exec -i bili_hub_pg pg_restore -U hub_app -d bili_hub --clean --if-exists --no-owner < bili_hub_xxx.dump
# ═══════════════════════════════════════════════════════════════
set -euo pipefail

CONTAINER="${PG_CONTAINER:-bili_hub_pg}"
PG_USER="${PG_BACKUP_USER:-hub_app}"
PG_DB="${PG_BACKUP_DB:-bili_hub}"
KEEP="${KEEP:-14}"
OUT_DIR="${1:-/root/backups/bili_hub}"

mkdir -p "$OUT_DIR"
if ! docker ps --format '{{.Names}}' | grep -qx "$CONTAINER"; then
    echo "[x] 容器 ${CONTAINER} 未运行（请在部署本项目的机器上执行，或用 PG_CONTAINER 指定容器名）"
    exit 1
fi

TS=$(date +%Y%m%d_%H%M%S)
F="${OUT_DIR}/${PG_DB}_${TS}.dump"

if ! docker exec "$CONTAINER" pg_dump -U "$PG_USER" -d "$PG_DB" --no-owner --no-privileges -Fc > "$F"; then
    rm -f "$F"
    echo "[x] 备份失败，已删除不完整文件"
    exit 1
fi

echo "✓ 备份完成: ${F} ($(du -h "$F" | cut -f1))"
# 清理超出保留份数的旧备份
ls -1t "${OUT_DIR}/${PG_DB}"_*.dump 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f
echo "  保留最近 ${KEEP} 份，最新 5 份："
ls -1t "${OUT_DIR}/${PG_DB}"_*.dump 2>/dev/null | head -5
