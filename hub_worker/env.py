"""Worker 独立环境加载（不依赖 hub 包，便于阶段二打包给 Colab）。"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env_file(path: str | os.PathLike | None = None) -> dict:
    p = Path(path) if path else Path(os.environ.get("HUB_ENV_FILE") or (ROOT / ".env.local"))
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


def local_worker_config() -> dict:
    """--local 模式：从环境变量/.env.local 组装与 Hub /config 同构的配置。"""
    tokens = [t.strip() for t in env("TG_BOT_TOKENS").replace("\n", ",").split(",") if t.strip()]
    return {
        "tg": {
            "chat_id": env("TG_CHAT_ID"),
            "bot_tokens": tokens,
            "api_base": env("TG_API_BASE", "https://api.telegram.org"),
            "min_interval": env_float("TG_MIN_INTERVAL", 3.0),
            "max_retries": env_int("TG_MAX_RETRIES", 5),
        },
        "hf": {
            "repo": env("HF_AUDIO_REPO", "PeterllTaylor/tg-aduio"),
            "token": env("HF_AUDIO_TOKEN"),
            "revision": env("HF_REVISION", "main"),
        },
        "limits": {
            "split_threshold_mb": env_int("TG_SPLIT_THRESHOLD_MB", 45),
            "split_threshold_seconds": env_int("TG_SPLIT_THRESHOLD_SECONDS", 5400),
            "seg_target_seconds": env_int("SEG_TARGET_SECONDS", 3600),
            "max_download_mb": env_int("MAX_DOWNLOAD_MB", 4096),
            "bitrate": env("AUDIO_BITRATE", "64k"),
            "df_required": env_bool("DF_REQUIRED", True),
            "job_timeout_seconds": env_int("JOB_TIMEOUT_SECONDS", 3600),
            "max_split_segments": 9,
        },
        "lease_seconds": env_int("LEASE_SECONDS", 180),
        "heartbeat_seconds": env_int("HEARTBEAT_SECONDS", 30),
        "max_attempts": env_int("MAX_ATTEMPTS", 4),
    }
