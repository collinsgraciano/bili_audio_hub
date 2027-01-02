"""Hub 配置：环境变量 + 项目根目录 .env.local（阶段一本地测试用）。"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env_file(path: str | os.PathLike | None = None) -> dict:
    """把 KEY=VALUE 文件读入 os.environ（不覆盖已有环境变量）。返回读到的键值。"""
    p = Path(path) if path else (ROOT / ".env.local")
    out: dict[str, str] = {}
    if not p.exists():
        return out
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if v[:1] in ("'", '"') and v[-1:] == v[:1] and len(v) >= 2:
            v = v[1:-1]
        out[k] = v
        os.environ.setdefault(k, v)
    return out


ENV_FILE = os.environ.get("HUB_ENV_FILE", "")
load_env_file(ENV_FILE or None)


def env(key: str, default: str = "") -> str:
    return (os.environ.get(key) or "").strip() or default


def env_int(key: str, default: int) -> int:
    try:
        return int(env(key, "") or default)
    except ValueError:
        return default


def env_float(key: str, default: float) -> float:
    try:
        return float(env(key, "") or default)
    except ValueError:
        return default


def env_bool(key: str, default: bool) -> bool:
    v = env(key, "").lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


# ── 数据库（独立库 bili_hub，与当前项目 audiobook 库无关）──
DSN = env("HUB_DSN", "")
DB_POOL_MIN = env_int("HUB_DB_POOL_MIN", 1)
DB_POOL_MAX = env_int("HUB_DB_POOL_MAX", 12)

# ── 鉴权（阶段一：管理端 X-Admin-Key；Worker X-Worker-Key + 引导密钥）──
ADMIN_KEY = env("HUB_ADMIN_KEY", "local-admin-key-2027")
BOOTSTRAP_KEY = env("HUB_WORKER_BOOTSTRAP_KEY", "")
HOST = env("HUB_HOST", "127.0.0.1")
PORT = env_int("HUB_PORT", 8000)
# uvicorn keep-alive 超时（秒）：默认仅 5s，比 Worker 心跳(30s)/DF 估算进度(约16s)间隔还短，
# 会关掉空闲连接导致 Worker 复用旧连接时报 RemoteDisconnected；调大到 75s（仍兼容短连接客户端）。
KEEPALIVE_SECONDS = env_int("HUB_KEEPALIVE_SECONDS", 75)

# ── 调度与租约 ──
LEASE_SECONDS = env_int("LEASE_SECONDS", 180)
HEARTBEAT_SECONDS = env_int("HEARTBEAT_SECONDS", 30)
WORKER_OFFLINE_SECONDS = env_int("WORKER_OFFLINE_SECONDS", 120)
# 离线 Worker 自动清理：status='offline' 且 last_seen_at 超过该时长（默认 1 小时）的行由看门狗删除；0 = 不删除
WORKER_PURGE_AFTER_SECONDS = env_int("WORKER_PURGE_AFTER_SECONDS", 3600)
# 日志保留期（天）：看门狗按小时节流分批删除超过保留期的 hub_job_logs / hub_audit_logs；0 = 不清理
JOB_LOG_RETENTION_DAYS = env_int("JOB_LOG_RETENTION_DAYS", 7)
AUDIT_RETENTION_DAYS = env_int("AUDIT_RETENTION_DAYS", 10)
WATCHDOG_INTERVAL_SECONDS = env_int("WATCHDOG_INTERVAL_SECONDS", 15)
MAX_ATTEMPTS = env_int("MAX_ATTEMPTS", 4)
MAX_SPLIT_SEGMENTS = 9

# ── 命名与分类（§3）──
CATEGORY = env("HUB_CATEGORY", "B站有声书")
TAG_PREFIX = env("HUB_TAG_PREFIX", "bilibili")
BOOK_ID_PREFIX = "bili_"
SOURCE = "bilibili"
SOURCE_TAG = "bilibili"

# ── 扫描 ──
SCAN_PAGE_SIZE = env_int("SCAN_PAGE_SIZE", 50)
SCAN_MAX_PAGES = env_int("SCAN_MAX_PAGES", 200)
SCAN_PAGE_DELAY_MIN = env_float("SCAN_PAGE_DELAY_MIN", 1.2)
SCAN_PAGE_DELAY_MAX = env_float("SCAN_PAGE_DELAY_MAX", 2.6)
BILI_PROXY = env("BILI_PROXY", "")
BILI_COOKIE = env("BILI_COOKIE", "")

# ── 音频 / 切片 / 上传（经 /config 下发给 Worker；本地模式 Worker 也可直接读环境变量）──
AUDIO_BITRATE = env("AUDIO_BITRATE", "64k")
SEG_TARGET_SECONDS = env_int("SEG_TARGET_SECONDS", 3600)
TG_SPLIT_THRESHOLD_MB = env_int("TG_SPLIT_THRESHOLD_MB", 45)
TG_SPLIT_THRESHOLD_SECONDS = env_int("TG_SPLIT_THRESHOLD_SECONDS", 5400)
DF_REQUIRED = env_bool("DF_REQUIRED", True)
# 单章降噪（DeepFilter）超时：一章 ~6600s 音频在 Colab 上可能要降噪几十分钟，必须明显大于 1800s；
# 同时应小于 JOB_TIMEOUT_SECONDS（DF 超时会按 retryable 重试）
DF_TIMEOUT_SECONDS = env_int("DF_TIMEOUT_SECONDS", 5400)
JOB_TIMEOUT_SECONDS = env_int("JOB_TIMEOUT_SECONDS", 7200)
MAX_DOWNLOAD_MB = env_int("MAX_DOWNLOAD_MB", 4096)

TG_CHAT_ID = env("TG_CHAT_ID", "")
TG_BOT_TOKENS = env("TG_BOT_TOKENS", "")
TG_API_BASE = env("TG_API_BASE", "https://api.telegram.org")
TG_MIN_INTERVAL = env_float("TG_MIN_INTERVAL", 3.0)
TG_MAX_RETRIES = env_int("TG_MAX_RETRIES", 5)

HF_AUDIO_REPO = env("HF_AUDIO_REPO", "PeterllTaylor/tg-aduio")
HF_AUDIO_TOKEN = env("HF_AUDIO_TOKEN", "")
HF_REVISION = env("HF_REVISION", "main")

# ── 自动探测入队（discovered → 探测 view → 建章 + 建 ingest_chapter 任务）──
PROBE_ENABLED = env_bool("PROBE_ENABLED", True)
PROBE_INTERVAL_SECONDS = env_int("PROBE_INTERVAL_SECONDS", 30)
PROBE_BATCH_SIZE = env_int("PROBE_BATCH_SIZE", 3)
PROBE_RETRY_BACKOFF_SECONDS = env_int("PROBE_RETRY_BACKOFF_SECONDS", 600)
PROBE_STALE_SECONDS = env_int("PROBE_STALE_SECONDS", 300)

# ── 阶段三同步（阶段一不启用）──
SYNC_ENABLED = env_bool("SYNC_ENABLED", False)
CURRENT_APP_DSN = env("CURRENT_APP_DSN", "")


def worker_config() -> dict:
    """Worker /config 下发内容（§9.3）。字段名与 PLAN 对齐。"""
    tokens = [t.strip() for t in TG_BOT_TOKENS.replace("\n", ",").split(",") if t.strip()]
    return {
        "tg": {
            "chat_id": TG_CHAT_ID,
            "bot_tokens": tokens,
            "api_base": TG_API_BASE,
            "min_interval": TG_MIN_INTERVAL,
            "max_retries": TG_MAX_RETRIES,
        },
        "hf": {
            "repo": HF_AUDIO_REPO,
            "token": HF_AUDIO_TOKEN,
            "revision": HF_REVISION,
        },
        "limits": {
            "split_threshold_mb": TG_SPLIT_THRESHOLD_MB,
            "split_threshold_seconds": TG_SPLIT_THRESHOLD_SECONDS,
            "seg_target_seconds": SEG_TARGET_SECONDS,
            "max_download_mb": MAX_DOWNLOAD_MB,
            "bitrate": AUDIO_BITRATE,
            "df_required": DF_REQUIRED,
            "df_timeout_seconds": DF_TIMEOUT_SECONDS,
            "job_timeout_seconds": JOB_TIMEOUT_SECONDS,
            "max_split_segments": MAX_SPLIT_SEGMENTS,
        },
        "lease_seconds": LEASE_SECONDS,
        "heartbeat_seconds": HEARTBEAT_SECONDS,
        "max_attempts": MAX_ATTEMPTS,
    }
