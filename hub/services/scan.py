"""频道管理 + 空间投稿全量扫描（WBI 翻页）。对应 PLAN §9.4 / F1。"""
from __future__ import annotations

import re
import threading
from datetime import datetime, timezone

from .. import db, settings
from ..errors import ApiError
from .audit import add_audit

_scan_locks: dict[int, threading.Lock] = {}
_scan_locks_guard = threading.Lock()

_RULE_FIELDS = {
    "name": str, "enabled": bool, "auto_scan": bool, "scan_interval_minutes": int,
    "max_videos": int, "title_include": str, "title_exclude": str,
    "min_duration_seconds": int, "auto_enqueue": bool,
}


def _lock_for(mid: int) -> threading.Lock:
    with _scan_locks_guard:
        if mid not in _scan_locks:
            _scan_locks[mid] = threading.Lock()
        return _scan_locks[mid]


def _mid_from_url(url: str) -> int:
    s = str(url or "").strip()
    m = re.search(r"space\.bilibili\.com/(\d+)", s)
    if not m and s.isdigit():
        return int(s)
    if not m:
        raise ApiError(400, "BAD_CHANNEL_URL", f"无法从链接解析 UP 主 mid: {url!r}")
    return int(m.group(1))


def _parse_length(s) -> int:
    """B 站 vlist.length 形如 '12515:04'（分:秒）或 '1:02:03'（时:分:秒）。"""
    try:
        parts = [int(x) for x in str(s or "").split(":") if x != ""]
    except ValueError:
        return 0
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return parts[0] if len(parts) == 1 else 0


def _norm_cover(pic: str) -> str:
    p = str(pic or "").strip()
    if p.startswith("//"):
        return "https:" + p
    return p


def add_channels(urls: list[str], rules: dict | None = None, actor: str = "admin", ip: str | None = None) -> list[dict]:
    rules = rules or {}
    unknown = [k for k in rules if k not in _RULE_FIELDS]
    if unknown:
        raise ApiError(400, "BAD_RULES", f"未知规则字段: {unknown}")
    out = []
    for url in urls:
        mid = _mid_from_url(url)
        with db.tx() as conn, db.cursor(conn) as cur:
            cur.execute("SELECT * FROM public.hub_channels WHERE mid = %s", (mid,))
            row = cur.fetchone()
            if row:
                out.append({"mid": mid, "created": False, "channel": db.jsonable(dict(row))})
                continue
            cur.execute("""
                INSERT INTO public.hub_channels
                    (mid, name, space_url, enabled, auto_scan, scan_interval_minutes, max_videos,
                     title_include, title_exclude, min_duration_seconds, auto_enqueue)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING *
            """, (
                mid,
                str(rules.get("name") or ""),
                f"https://space.bilibili.com/{mid}",
                bool(rules.get("enabled", True)),
                bool(rules.get("auto_scan", True)),
                int(rules.get("scan_interval_minutes", 360)),
                int(rules.get("max_videos", 0)),
                str(rules.get("title_include", "")),
                str(rules.get("title_exclude", "")),
                int(rules.get("min_duration_seconds", 0)),
                bool(rules.get("auto_enqueue", True)),
            ))
            ch = db.jsonable(dict(cur.fetchone()))
            add_audit(cur, actor, "channel_add", "channel", str(mid), detail={"url": url}, ip=ip)
            out.append({"mid": mid, "created": True, "channel": ch})
    return out


def list_channels() -> list[dict]:
    return db.jsonable(db.fetchall("""
        SELECT c.*, (SELECT COUNT(*) FROM public.hub_videos v WHERE v.channel_id = c.id) AS videos_now
        FROM public.hub_channels c ORDER BY c.id
    """))


def _skip_reason(ch: dict, title: str, duration: int) -> str | None:
    inc = (ch.get("title_include") or "").strip()
    exc = (ch.get("title_exclude") or "").strip()
    if exc:
        try:
            if re.search(exc, title or ""):
                return "TITLE_EXCLUDED"
        except re.error:
            pass
    if inc:
        try:
            if not re.search(inc, title or ""):
                return "TITLE_FILTERED"
        except re.error:
            pass
    mind = int(ch.get("min_duration_seconds") or 0)
    if mind and duration and duration < mind:
        return "TOO_SHORT"
    return None


def _bili_client():
    from hub_worker.bili_api import BiliClient  # 共用模块（纯 HTTP，无 DB / 无 Worker 依赖）
    return BiliClient(proxy=settings.BILI_PROXY, cookie=settings.BILI_COOKIE)


def scan_channel(mid: int, trigger: str = "manual", actor: str = "admin", ip: str | None = None,
                 client=None) -> dict:
    """扫描频道全部投稿并 upsert 到 hub_videos。同步执行（阶段一本地使用足够）。"""
    mid = int(mid)
    ch = db.fetchone("SELECT * FROM public.hub_channels WHERE mid = %s", (mid,))
    if not ch:
        raise ApiError(404, "CHANNEL_NOT_FOUND", f"频道 mid={mid} 不存在")
    lock = _lock_for(mid)
    if not lock.acquire(blocking=False):
        raise ApiError(409, "SCAN_IN_PROGRESS", f"频道 mid={mid} 正在扫描中")
    logs: list[str] = []
    run_id = None
    try:
        with db.tx() as conn, db.cursor(conn) as cur:
            cur.execute("""INSERT INTO public.hub_scan_runs (channel_mid, trigger) VALUES (%s, %s)
                           RETURNING run_id""", (mid, trigger))
            run_id = int(cur.fetchone()["run_id"])
            add_audit(cur, actor, "channel_scan_start", "channel", str(mid),
                      detail={"run_id": run_id, "trigger": trigger}, ip=ip)
        c = client or _bili_client()
        t0 = datetime.now(timezone.utc)
        try:
            res = c.list_space_videos(
                mid, max_count=int(ch.get("max_videos") or 0),
                page_size=settings.SCAN_PAGE_SIZE, max_pages=settings.SCAN_MAX_PAGES,
                delay=(settings.SCAN_PAGE_DELAY_MIN, settings.SCAN_PAGE_DELAY_MAX),
                log=logs.append,
            )
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            blocked = code in (-352, -412, -403, 403, "-352", "-412")
            err_code = "BILI_RISK" if blocked else ("BILI_5XX" if code in (-500, -503, 500, 502, 503) else "BILI_NET")
            msg = f"{type(e).__name__}: {str(e)[:400]}"
            with db.tx() as conn, db.cursor(conn) as cur:
                cur.execute("""UPDATE public.hub_scan_runs
                               SET status=%s, error_code=%s, error_message=%s, finished_at=now()
                               WHERE run_id=%s""",
                            ("blocked" if blocked else "failed", err_code, msg, run_id))
                cur.execute("""UPDATE public.hub_channels
                               SET last_scan_at=now(), last_scan_status=%s, last_scan_error=%s, updated_at=now()
                               WHERE mid=%s""", ("blocked" if blocked else "failed", f"{err_code}: {msg}"[:500], mid))
                add_audit(cur, actor, "channel_scan_failed", "channel", str(mid),
                          detail={"run_id": run_id, "error_code": err_code}, ip=ip)
            return {"run_id": run_id, "mid": mid, "status": "blocked" if blocked else "failed",
                    "error_code": err_code, "error_message": msg, "logs": logs}

        seen, new, skipped = 0, 0, 0
        with db.tx() as conn, db.cursor(conn) as cur:
            for v in res["videos"]:
                bvid = str(v.get("bvid") or "").strip()
                if not bvid:
                    continue
                seen += 1
                title = str(v.get("title") or "").strip()
                duration = int(v.get("duration") or 0) or _parse_length(v.get("length"))
                reason = _skip_reason(ch, title, duration)
                pub = v.get("pubdate") or v.get("created")
                pub_dt = datetime.fromtimestamp(int(pub), tz=timezone.utc) if pub else None
                cur.execute("""
                    INSERT INTO public.hub_videos
                        (bvid, aid, book_id, channel_id, mid, owner_name, title, description,
                         cover_url, pubdate, duration_seconds, tname, source_url, discover_source,
                         status, skip_reason)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'channel', %s, %s)
                    ON CONFLICT (bvid) DO UPDATE SET
                        title = COALESCE(NULLIF(EXCLUDED.title, ''), public.hub_videos.title),
                        cover_url = COALESCE(NULLIF(EXCLUDED.cover_url, ''), public.hub_videos.cover_url),
                        duration_seconds = COALESCE(NULLIF(EXCLUDED.duration_seconds, 0), public.hub_videos.duration_seconds),
                        channel_id = COALESCE(public.hub_videos.channel_id, EXCLUDED.channel_id),
                        mid = COALESCE(public.hub_videos.mid, EXCLUDED.mid),
                        owner_name = COALESCE(NULLIF(EXCLUDED.owner_name, ''), public.hub_videos.owner_name),
                        updated_at = now()
                    RETURNING id, (xmax = 0) AS inserted
                """, (
                    bvid, v.get("aid"), f"{settings.BOOK_ID_PREFIX}{bvid}", ch["id"], mid,
                    str(v.get("author") or ""), title[:500], str(v.get("description") or "")[:2000],
                    _norm_cover(v.get("pic")), pub_dt, duration, str(v.get("tname") or ""),
                    f"https://www.bilibili.com/video/{bvid}/",
                    "skipped" if reason else "discovered", reason,
                ))
                row = cur.fetchone()
                if row["inserted"]:
                    new += 1
                    if reason:
                        skipped += 1
            cur.execute("""
                UPDATE public.hub_scan_runs
                SET status='success', pages_fetched=%s, videos_seen=%s, videos_new=%s,
                    videos_skipped=%s, finished_at=now()
                WHERE run_id=%s
            """, (int(res.get("pages_fetched") or 0), seen, new, skipped, run_id))
            cur.execute("""
                UPDATE public.hub_channels
                SET last_scan_at=now(), last_scan_status='success', last_scan_error=NULL,
                    video_total=(SELECT COUNT(*) FROM public.hub_videos v WHERE v.channel_id = public.hub_channels.id),
                    book_total=(SELECT COUNT(*) FROM public.hub_videos v
                                WHERE v.channel_id = public.hub_channels.id AND v.probed_at IS NOT NULL),
                    updated_at=now()
                WHERE mid=%s
            """, (mid,))
            add_audit(cur, actor, "channel_scan", "channel", str(mid),
                      detail={"run_id": run_id, "pages": res.get("pages_fetched"), "total": res.get("total"),
                              "seen": seen, "new": new, "skipped": skipped}, ip=ip)
        return {"run_id": run_id, "mid": mid, "status": "success", "channel_total": int(res.get("total") or 0),
                "pages_fetched": int(res.get("pages_fetched") or 0), "videos_seen": seen,
                "videos_new": new, "videos_skipped": skipped, "logs": logs}
    finally:
        lock.release()
