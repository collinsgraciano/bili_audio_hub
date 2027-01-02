"""配置中心：管理台可查看/修改的配置项 schema、写回 .env.local、运行时热应用与审计。

- 仅允许白名单内的键（见 GROUPS），其余键一律拒绝。
- 敏感项（token / cookie / 密钥）永不返回明文，只返回 is_set / hint；提交空值表示「不修改」。
- 写入 .env.local 时保留注释与原顺序，原子替换；同时更新 os.environ 与 hub.settings 模块属性，
  使 Hub 立即生效（Worker 侧在下一次启动 / 重新拉取 /config 后生效）。
- 审计 detail 只记录被修改的键名与生效范围，不记录任何值。
"""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path

from .. import settings
from ..errors import ApiError
from .audit import add_audit

_LOCK = threading.Lock()

# type: str | int | float | bool | secret
# scope: hub = Hub 立即生效；worker = 写入配置，Worker 重启/重新拉取后生效（Hub 进程也同步更新）
GROUPS: list[dict] = [
    {
        "id": "hub", "title": "基础与命名", "note": "书籍的分类/标签前缀；修改只影响之后新建的书。",
        "items": [
            {"key": "HUB_CATEGORY", "attr": "CATEGORY", "label": "分类名", "type": "str",
             "default": "B站有声书", "scope": "hub", "help": "写入 books.category，用于与当前项目原有书籍区分"},
            {"key": "HUB_TAG_PREFIX", "attr": "TAG_PREFIX", "label": "标签前缀", "type": "str",
             "default": "bilibili", "scope": "hub", "help": "书籍 tags 首项（另含 up_<mid>）"},
        ],
    },
    {
        "id": "scheduler", "title": "调度、租约与重试", "note": "影响任务认领 / 租约回收 / 重试退避；Hub 立即生效。",
        "items": [
            {"key": "LEASE_SECONDS", "attr": "LEASE_SECONDS", "label": "任务租约（秒）", "type": "int",
             "default": 180, "min": 30, "max": 3600, "scope": "worker", "help": "Worker 认领后无心跳超过该时长，看门狗回收任务"},
            {"key": "HEARTBEAT_SECONDS", "attr": "HEARTBEAT_SECONDS", "label": "心跳间隔（秒）", "type": "int",
             "default": 30, "min": 5, "max": 600, "scope": "worker", "help": "应明显小于租约时长"},
            {"key": "WORKER_OFFLINE_SECONDS", "attr": "WORKER_OFFLINE_SECONDS", "label": "Worker 离线判定（秒）",
             "type": "int", "default": 120, "min": 30, "max": 3600, "scope": "hub",
             "help": "超过该时长无心跳标记 offline"},
            {"key": "WORKER_PURGE_AFTER_SECONDS", "attr": "WORKER_PURGE_AFTER_SECONDS",
             "label": "离线 Worker 自动删除（秒）", "type": "int", "default": 3600, "min": 0, "max": 2592000,
             "scope": "hub", "help": "状态为 offline 且超过该时长无心跳的 Worker 由看门狗从 Worker 列表删除；0 = 不自动删除（禁用/吊销的不删）"},
            {"key": "WATCHDOG_INTERVAL_SECONDS", "attr": "WATCHDOG_INTERVAL_SECONDS", "label": "看门狗周期（秒）",
             "type": "int", "default": 15, "min": 5, "max": 600, "scope": "hub", "help": "回收过期租约 / 离线 Worker"},
            {"key": "JOB_LOG_RETENTION_DAYS", "attr": "JOB_LOG_RETENTION_DAYS", "label": "任务日志保留天数",
             "type": "int", "default": 7, "min": 0, "max": 365, "scope": "hub",
             "help": "看门狗每小时清理超过该天数的任务日志（hub_job_logs）；0 = 不清理"},
            {"key": "AUDIT_RETENTION_DAYS", "attr": "AUDIT_RETENTION_DAYS", "label": "审计日志保留天数",
             "type": "int", "default": 10, "min": 0, "max": 3650, "scope": "hub",
             "help": "看门狗每小时清理超过该天数的审计日志（hub_audit_logs）；0 = 不清理"},
            {"key": "MAX_ATTEMPTS", "attr": "MAX_ATTEMPTS", "label": "最大尝试次数", "type": "int",
             "default": 4, "min": 1, "max": 20, "scope": "worker", "help": "达到次数仍未成功则任务转 dead、章节 failed"},
            {"key": "PROBE_ENABLED", "attr": "PROBE_ENABLED", "label": "自动探测入队", "type": "bool",
             "default": True, "scope": "hub", "help": "开启后定期把 discovered 视频探测建章并入队；关闭则需手动提交视频入库"},
            {"key": "PROBE_INTERVAL_SECONDS", "attr": "PROBE_INTERVAL_SECONDS", "label": "探测调度周期（秒）", "type": "int",
             "default": 30, "min": 5, "max": 3600, "scope": "hub", "help": "每隔该时长探测一批 discovered 视频"},
            {"key": "PROBE_BATCH_SIZE", "attr": "PROBE_BATCH_SIZE", "label": "每批探测视频数", "type": "int",
             "default": 3, "min": 1, "max": 50, "scope": "hub", "help": "每批最多探测多少个视频（每个视频一次 B 站 view 请求）"},
            {"key": "PROBE_RETRY_BACKOFF_SECONDS", "attr": "PROBE_RETRY_BACKOFF_SECONDS", "label": "探测失败退避（秒）",
             "type": "int", "default": 600, "min": 30, "max": 86400, "scope": "hub",
             "help": "探测失败（风控/网络）的视频在该时长内不再重试"},
        ],
    },
    {
        "id": "scan", "title": "频道扫描与 B 站访问", "note": "扫描翻页参数；B 站请求默认直连，遇风控再配置 Cookie。",
        "items": [
            {"key": "SCAN_PAGE_SIZE", "attr": "SCAN_PAGE_SIZE", "label": "每页投稿数", "type": "int",
             "default": 50, "min": 1, "max": 50, "scope": "hub"},
            {"key": "SCAN_MAX_PAGES", "attr": "SCAN_MAX_PAGES", "label": "最大翻页数", "type": "int",
             "default": 200, "min": 1, "max": 2000, "scope": "hub", "help": "全量扫描上限保护"},
            {"key": "SCAN_PAGE_DELAY_MIN", "attr": "SCAN_PAGE_DELAY_MIN", "label": "翻页最小间隔（秒）", "type": "float",
             "default": 1.2, "min": 0, "max": 30, "scope": "hub"},
            {"key": "SCAN_PAGE_DELAY_MAX", "attr": "SCAN_PAGE_DELAY_MAX", "label": "翻页最大间隔（秒）", "type": "float",
             "default": 2.6, "min": 0, "max": 60, "scope": "hub"},
            {"key": "BILI_PROXY", "attr": "BILI_PROXY", "label": "B 站代理", "type": "str",
             "default": "", "scope": "worker", "placeholder": "留空 = 直连（推荐）",
             "help": "如 socks5h://127.0.0.1:1089；经 VPS 出口易触发 412 风控，默认直连"},
            {"key": "BILI_COOKIE", "attr": "BILI_COOKIE", "label": "B 站 Cookie", "type": "secret",
             "scope": "worker", "help": "可选：风控时填测试账号 Cookie；敏感，留空表示不修改"},
        ],
    },
    {
        "id": "audio", "title": "音频处理与切片", "note": "下载后音频格式、DeepFilter 降噪与超限切片阈值。",
        "items": [
            {"key": "AUDIO_BITRATE", "attr": "AUDIO_BITRATE", "label": "mp3 码率", "type": "str",
             "default": "64k", "scope": "worker", "placeholder": "64k"},
            {"key": "DF_REQUIRED", "attr": "DF_REQUIRED", "label": "强制 DeepFilter 降噪", "type": "bool",
             "default": True, "scope": "worker", "help": "开启后 DF 失败视为任务失败（可重试）"},
            {"key": "SEG_TARGET_SECONDS", "attr": "SEG_TARGET_SECONDS", "label": "切片目标时长（秒）", "type": "int",
             "default": 3600, "min": 60, "max": 21600, "scope": "worker", "help": "超限时每段约该时长"},
            {"key": "TG_SPLIT_THRESHOLD_MB", "attr": "TG_SPLIT_THRESHOLD_MB", "label": "切片大小阈值（MB）", "type": "int",
             "default": 45, "min": 1, "max": 1900, "scope": "worker", "help": "单文件超过即切片，留足 TG 单文件余量"},
            {"key": "TG_SPLIT_THRESHOLD_SECONDS", "attr": "TG_SPLIT_THRESHOLD_SECONDS", "label": "切片时长阈值（秒）",
             "type": "int", "default": 5400, "min": 60, "max": 86400, "scope": "worker"},
            {"key": "JOB_TIMEOUT_SECONDS", "attr": "JOB_TIMEOUT_SECONDS", "label": "单任务超时（秒）", "type": "int",
             "default": 7200, "min": 60, "max": 86400, "scope": "worker",
             "help": "单章 下载+降噪+上传 总时长上限；应大于 单章降噪超时"},
            {"key": "DF_TIMEOUT_SECONDS", "attr": "DF_TIMEOUT_SECONDS", "label": "单章降噪超时（秒）", "type": "int",
             "default": 5400, "min": 60, "max": 86400, "scope": "worker",
             "help": "DeepFilter 处理单章的最长时长，超时按可重试失败处理；应小于单任务超时"},
            {"key": "MAX_DOWNLOAD_MB", "attr": "MAX_DOWNLOAD_MB", "label": "下载大小上限（MB）", "type": "int",
             "default": 4096, "min": 1, "max": 65536, "scope": "hub"},
        ],
    },
    {
        "id": "tg", "title": "Telegram 上传", "note": "Bot Token 支持多个轮换（逗号或换行分隔），敏感项留空表示不修改。",
        "items": [
            {"key": "TG_CHAT_ID", "attr": "TG_CHAT_ID", "label": "目标会话 Chat ID", "type": "str",
             "default": "", "scope": "worker", "placeholder": "-100xxxxxxxxxx"},
            {"key": "TG_BOT_TOKENS", "attr": "TG_BOT_TOKENS", "label": "Bot Token 列表", "type": "secret",
             "scope": "worker", "multiline": True, "secret_kind": "tg_tokens",
             "placeholder": "123456789:AA...（多个用逗号或换行分隔）",
             "help": "格式 id:token；保存时自动规整为逗号分隔单行。留空表示不修改"},
            {"key": "TG_MIN_INTERVAL", "attr": "TG_MIN_INTERVAL", "label": "Bot 最小发送间隔（秒）", "type": "float",
             "default": 3.0, "min": 0, "max": 120, "scope": "worker"},
            {"key": "TG_MAX_RETRIES", "attr": "TG_MAX_RETRIES", "label": "TG 最大重试次数", "type": "int",
             "default": 5, "min": 0, "max": 20, "scope": "worker"},
            {"key": "TG_API_BASE", "attr": "TG_API_BASE", "label": "TG API 地址", "type": "str",
             "default": "https://api.telegram.org", "scope": "worker", "advanced": True},
        ],
    },
    {
        "id": "hf", "title": "Hugging Face 上传", "note": "对象键固定为 audio/<book_id>/<chapter_id>.mp3。",
        "items": [
            {"key": "HF_AUDIO_REPO", "attr": "HF_AUDIO_REPO", "label": "数据集仓库", "type": "str",
             "default": "PeterllTaylor/tg-aduio", "scope": "worker", "placeholder": "owner/repo"},
            {"key": "HF_AUDIO_TOKEN", "attr": "HF_AUDIO_TOKEN", "label": "写权限 Token", "type": "secret",
             "scope": "worker", "placeholder": "hf_xxx（留空表示不修改）"},
            {"key": "HF_REVISION", "attr": "HF_REVISION", "label": "分支 / 版本", "type": "str",
             "default": "main", "scope": "worker"},
        ],
    },
    {
        "id": "worker", "title": "Worker 启动参数（本机 local 模式）", "note": "写入 .env.local，下次启动 Worker 时生效。",
        "items": [
            {"key": "WORKER_SLOTS", "attr": None, "label": "默认并发槽数", "type": "int",
             "default": 2, "min": 1, "max": 16, "scope": "worker",
             "help": "scripts/run_worker.sh 未显式传 --slots 时使用"},
            {"key": "DF_BIN", "attr": None, "label": "DeepFilter 可执行文件", "type": "str",
             "default": "C:/tools/deep-filter/deep-filter.exe", "scope": "worker"},
        ],
    },
    {
        "id": "security", "title": "安全密钥", "note": "引导密钥立即生效；管理密钥只读（防止把自己锁在门外，需手工改 .env.local 后重启 Hub）。",
        "items": [
            {"key": "HUB_WORKER_BOOTSTRAP_KEY", "attr": "BOOTSTRAP_KEY", "label": "Worker 引导密钥", "type": "secret",
             "scope": "hub", "placeholder": "留空表示不修改",
             "help": "新 Worker 注册时使用；修改后旧引导密钥立即失效（已注册 Worker 不受影响）"},
        ],
    },
]

_ITEMS: dict[str, dict] = {it["key"]: it for g in GROUPS for it in g["items"]}

_READONLY_KEYS = ("HUB_DSN", "HUB_HOST", "HUB_PORT", "HUB_ADMIN_KEY", "HUB_ENV_FILE")


def env_file_path() -> Path:
    """当前生效的 .env.local 路径（支持 HUB_ENV_FILE 覆盖，便于测试与多环境）。"""
    p = os.environ.get("HUB_ENV_FILE") or settings.ENV_FILE
    return Path(p) if p else (Path(settings.ROOT) / ".env.local")


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] in ("'", '"') and v[-1] == v[0]:
            v = v[1:-1]
        out[k] = v
    return out


def _raw_value(key: str, item: dict) -> str:
    """当前生效的原始字符串值：优先在进程内生效的 settings 属性，其次环境变量，再次默认值。"""
    attr = item.get("attr")
    if attr and hasattr(settings, attr):
        v = getattr(settings, attr)
        if isinstance(v, bool):
            return "true" if v else "false"
        return "" if v is None else str(v)
    if os.environ.get(key) is not None:
        return str(os.environ.get(key) or "")
    return str(item.get("default", "") if item.get("default") is not None else "")


def _mask_hint(key: str, raw: str) -> str:
    if not raw:
        return "未设置"
    if key == "TG_BOT_TOKENS":
        n = len([t for t in raw.replace("\n", ",").split(",") if t.strip()])
        return f"已设置 {n} 个 Bot（明文不显示）"
    if key == "BILI_COOKIE":
        return f"已设置（长度 {len(raw)}，明文不显示）"
    return "已设置（明文不显示）"


def _public_item(it: dict) -> dict:
    raw = _raw_value(it["key"], it)
    out = {k: v for k, v in it.items() if k != "attr"}
    if it["type"] == "secret":
        out["value"] = ""
        out["is_set"] = bool(raw)
        out["hint"] = _mask_hint(it["key"], raw)
    elif it["type"] == "bool":
        out["value"] = raw.strip().lower() in ("1", "true", "yes", "on")
    elif it["type"] == "int":
        try:
            out["value"] = int(raw or it.get("default") or 0)
        except ValueError:
            out["value"] = it.get("default")
    elif it["type"] == "float":
        try:
            out["value"] = float(raw or it.get("default") or 0)
        except ValueError:
            out["value"] = it.get("default")
    else:
        out["value"] = raw
    return out


def _readonly_info() -> list[dict]:
    dsn = settings.DSN or ""
    redacted = re.sub(r"://([^:/@]+):([^@]*)@", r"://\1:***@", dsn) if dsn else ""
    items = [
        {"key": "HUB_DSN", "label": "数据库连接串（Hub 库）", "value": redacted, "is_set": bool(dsn)},
        {"key": "HUB_HOST", "label": "Hub 监听地址", "value": getattr(settings, "HOST", os.environ.get("HUB_HOST", "127.0.0.1"))},
        {"key": "HUB_PORT", "label": "Hub 端口", "value": getattr(settings, "PORT", os.environ.get("HUB_PORT", 8000))},
        {"key": "HUB_ADMIN_KEY", "label": "管理密钥（X-Admin-Key）", "is_set": bool(settings.ADMIN_KEY),
         "hint": "已设置（明文不显示，修改请编辑 .env.local 后重启 Hub）"},
        {"key": "HUB_ENV_FILE", "label": "配置文件路径", "value": str(env_file_path())},
        {"key": "__version__", "label": "Hub 版本", "value": __import__("hub").__version__},
    ]
    return items


def get_config() -> dict:
    """返回完整配置视图（敏感项脱敏）。"""
    path = env_file_path()
    groups = []
    for g in GROUPS:
        groups.append({
            "id": g["id"], "title": g["title"], "note": g.get("note", ""),
            "items": [_public_item(it) for it in g["items"]],
        })
    return {
        "env_file": str(path),
        "env_file_exists": path.exists(),
        "groups": groups,
        "readonly": _readonly_info(),
        "worker_restart_hint": "标记「Worker」的配置已写入 .env.local，已运行的本地 Worker 需重启（或重新注册）后生效",
    }


def _coerce(key: str, item: dict, value) -> tuple[object, str]:
    """把提交值转成规范值，返回 (typed_value, env_string)。校验失败抛 ApiError(400, BAD_CONFIG)。"""
    t = item["type"]
    label = item.get("label") or key

    def bad(msg: str):
        raise ApiError(400, "BAD_CONFIG", f"{label}（{key}）{msg}")

    if t == "secret":
        if value is None:
            return None, ""
        s = str(value).strip() if not item.get("multiline") else str(value).strip()
        if "\r" in s:
            s = s.replace("\r", "")
        if key == "TG_BOT_TOKENS":
            parts = [p for p in re.split(r"[\s,]+", s) if p.strip()]
            if not parts:
                bad("不能为空（留空表示不修改，如需清空请填 -）")
            for p in parts:
                if p == "-":
                    continue
                if not re.match(r"^\d+:[A-Za-z0-9_\-]{10,}$", p):
                    bad(f"存在格式不合法的 token（应为 数字:字母数字串）：{p[:8]}...")
            if parts == ["-"]:
                return "", ""
            return ",".join(parts), ",".join(parts)
        if "\n" in s:
            bad("不允许包含换行")
        if len(s) > 8192:
            bad("长度过长")
        if s == "-":
            return "", ""
        return s, s

    if t == "bool":
        if isinstance(value, bool):
            return value, "true" if value else "false"
        v = str(value).strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True, "true"
        if v in ("0", "false", "no", "off"):
            return False, "false"
        bad("应为布尔值 true/false")

    if t == "int":
        try:
            iv = int(str(value).strip())
        except (TypeError, ValueError):
            bad("应为整数")
        lo, hi = item.get("min"), item.get("max")
        if lo is not None and iv < lo:
            bad(f"不能小于 {lo}")
        if hi is not None and iv > hi:
            bad(f"不能大于 {hi}")
        return iv, str(iv)

    if t == "float":
        try:
            fv = float(str(value).strip())
        except (TypeError, ValueError):
            bad("应为数字")
        lo, hi = item.get("min"), item.get("max")
        if lo is not None and fv < lo:
            bad(f"不能小于 {lo}")
        if hi is not None and fv > hi:
            bad(f"不能大于 {hi}")
        return fv, str(fv)

    # str
    s = "" if value is None else str(value).strip()
    if "\n" in s or "\r" in s:
        bad("不允许包含换行")
    if len(s) > 2000:
        bad("长度过长")
    return s, s


def _apply_runtime(key: str, item: dict, typed, raw: str):
    os.environ[key] = raw
    attr = item.get("attr")
    if attr and hasattr(settings, attr):
        setattr(settings, attr, typed)


def _write_env_file(path: Path, updates: dict[str, str]) -> None:
    """把 updates 写回 KEY=VALUE 文件：已存在的键就地替换，缺失键追加到末尾；保留注释与其他行。"""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    remaining = dict(updates)
    out: list[str] = []
    for raw in lines:
        s = raw.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in remaining:
                out.append(f"{k}={remaining.pop(k)}")
                continue
        out.append(raw)
    if remaining:
        if out and out[-1].strip():
            out.append("")
        out.append("# ── 由管理台写入 ──")
        for k in updates:
            if k in remaining:
                out.append(f"{k}={remaining.pop(k)}")
    text = "\n".join(out) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def update_config(values: dict, actor: str = "admin", ip: str | None = None) -> dict:
    """校验并保存配置（只处理传入的键）。返回 {ok, updated, pending_worker, config}。"""
    if not isinstance(values, dict) or not values:
        raise ApiError(400, "BAD_REQUEST", "需要 values: {配置键: 新值}")
    unknown = [k for k in values if k not in _ITEMS]
    if unknown:
        raise ApiError(400, "BAD_CONFIG", f"不支持修改的配置键: {', '.join(unknown)}")

    with _LOCK:
        coerced: dict[str, tuple[dict, object, str]] = {}
        for key, value in values.items():
            item = _ITEMS[key]
            if item["type"] == "secret" and (value is None or (isinstance(value, str) and value.strip() == "")):
                continue  # 留空 = 不修改
            typed, raw = _coerce(key, item, value)
            cur_raw = _raw_value(key, item)
            if raw == cur_raw:
                continue  # 无变化
            coerced[key] = (item, typed, raw)

        if not coerced:
            return {"ok": True, "updated": [], "pending_worker": [], "message": "没有需要保存的改动",
                    "config": get_config()}

        path = env_file_path()
        updates = {k: raw for k, (_it, _tv, raw) in coerced.items()}
        _write_env_file(path, updates)
        for key, (item, typed, raw) in coerced.items():
            _apply_runtime(key, item, typed, raw)

        updated = sorted(coerced)
        pending_worker = sorted(k for k, (it, _t, _r) in coerced.items() if it.get("scope") == "worker")
        from .. import db
        with db.tx() as conn, db.cursor(conn) as cur:
            add_audit(cur, actor, "config_update", "config", None,
                      detail={"keys": updated, "pending_worker": pending_worker, "env_file": str(path)}, ip=ip)

    out = {"ok": True, "updated": updated, "pending_worker": pending_worker, "env_file": str(path),
           "message": f"已保存 {len(updated)} 项"}
    out["config"] = get_config()
    return out
