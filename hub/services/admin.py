"""管理端只读查询：视频/详情/统计/审计/任务列表。"""
from __future__ import annotations

from .. import db, settings


def list_videos(status: str | None = None, mid: int | None = None, q: str | None = None,
                source: str | None = None, limit: int = 50, offset: int = 0) -> dict:
    where, params = ["1=1"], []
    if status:
        where.append("v.status = %s")
        params.append(status)
    if mid:
        where.append("v.mid = %s")
        params.append(int(mid))
    if q:
        where.append("(v.title ILIKE %s OR v.bvid ILIKE %s OR b.book_name ILIKE %s)")
        params += [f"%{q}%", f"%{q}%", f"%{q}%"]
    if source:
        where.append("b.source = %s")
        params.append(source)
    cond = " AND ".join(where)
    total = db.fetchone(f"SELECT COUNT(*) AS n FROM public.hub_videos v LEFT JOIN public.books b ON b.book_id = v.book_id WHERE {cond}", params)["n"]
    items = db.fetchall(f"""
        SELECT v.id, v.bvid, v.book_id, v.title, v.owner_name, v.mid, v.status, v.page_count,
               v.chapter_count, v.duration_seconds, v.pubdate, v.cover_url, v.source_url,
               v.discover_source, v.skip_reason, v.error_code, v.updated_at, v.probed_at, v.done_at,
               b.book_name, b.author, b.book_status, b.total_chapters, b.category, b.tags, b.source,
               (SELECT COUNT(*) FROM public.audiobook_chapters c WHERE c.book_id = v.book_id
                 AND c.upload_status = 'uploaded' AND c.hf_status = 'uploaded') AS chapters_done,
               (SELECT COUNT(*) FROM public.hub_jobs j WHERE j.job_type = 'ingest_chapter'
                 AND j.book_id = v.book_id AND j.status IN ('queued','leased','running')) AS jobs_active,
               (SELECT COUNT(*) FROM public.hub_jobs j WHERE j.job_type = 'ingest_chapter'
                 AND j.book_id = v.book_id AND j.status IN ('dead','failed')) AS jobs_dead
        FROM public.hub_videos v LEFT JOIN public.books b ON b.book_id = v.book_id
        WHERE {cond}
        ORDER BY v.id DESC LIMIT %s OFFSET %s
    """, params + [int(limit), int(offset)])
    return {"total": int(total), "limit": int(limit), "offset": int(offset), "items": db.jsonable(items)}


def video_detail(bvid: str) -> dict | None:
    v = db.fetchone("SELECT * FROM public.hub_videos WHERE bvid = %s", (bvid,))
    if not v:
        return None
    book = db.fetchone("SELECT * FROM public.books WHERE book_id = %s", (v["book_id"],))
    parts = db.fetchall("SELECT * FROM public.hub_parts WHERE bvid = %s ORDER BY page", (bvid,))
    chapters = db.fetchall("""
        SELECT * FROM public.audiobook_chapters WHERE book_id = %s
        ORDER BY page ASC, seg_no ASC, chapter_id ASC
    """, (v["book_id"],))
    jobs = db.fetchall("""
        SELECT job_id, job_type, book_id, chapter_id, bvid, status, priority, attempt, max_attempts,
               worker_id, claimed_at, heartbeat_at, lease_expires_at, next_run_at,
               error_stage, error_code, error_message, finished_at, created_at, updated_at
        FROM public.hub_jobs WHERE book_id = %s ORDER BY job_id
    """, (v["book_id"],))
    logs = db.fetchall("""
        SELECT l.* FROM public.hub_job_logs l
        JOIN public.hub_jobs j ON j.job_id = l.job_id
        WHERE j.book_id = %s ORDER BY l.id DESC LIMIT 100
    """, (v["book_id"],))
    return db.jsonable({"video": v, "book": book, "parts": parts, "chapters": chapters,
                        "jobs": jobs, "logs": logs})


def list_jobs(status: str | None = None, book_id: str | None = None, bvid: str | None = None,
              q: str | None = None, limit: int = 100, offset: int = 0) -> dict:
    where, params = ["1=1"], []
    if status:
        where.append("status = %s")
        params.append(status)
    if book_id:
        where.append("book_id = %s")
        params.append(book_id)
    if bvid:
        where.append("bvid = %s")
        params.append(bvid)
    if q:
        where.append("(bvid ILIKE %s OR book_id ILIKE %s OR chapter_id = %s OR worker_id ILIKE %s)")
        params += [f"%{q}%", f"%{q}%", str(q), f"%{q}%"]
    cond = " AND ".join(where)
    total = db.fetchone(f"SELECT COUNT(*) AS n FROM public.hub_jobs WHERE {cond}", params)["n"]
    items = db.fetchall(f"""
        SELECT job_id, job_type, book_id, chapter_id, bvid, status, priority, attempt, max_attempts,
               worker_id, claimed_at, heartbeat_at, lease_expires_at, next_run_at, error_stage,
               error_code, error_message, finished_at, created_at, updated_at
        FROM public.hub_jobs WHERE {cond} ORDER BY job_id DESC LIMIT %s OFFSET %s
    """, params + [int(limit), int(offset)])
    return {"total": int(total), "limit": int(limit), "offset": int(offset), "items": db.jsonable(items)}


def job_logs(job_id: int, limit: int = 200) -> list[dict]:
    return db.jsonable(db.fetchall(
        "SELECT * FROM public.hub_job_logs WHERE job_id = %s ORDER BY id DESC LIMIT %s", (int(job_id), int(limit))))


def stats() -> dict:
    one = lambda sql: db.fetchone(sql) or {}  # noqa: E731
    out = {
        "channels": one("SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE enabled) AS enabled FROM public.hub_channels"),
        "videos_by_status": db.fetchall("SELECT status, COUNT(*) AS n FROM public.hub_videos GROUP BY status ORDER BY status"),
        "books_by_status": db.fetchall("SELECT book_status, COUNT(*) AS n FROM public.books GROUP BY book_status ORDER BY book_status"),
        "jobs_by_status": db.fetchall("SELECT status, COUNT(*) AS n FROM public.hub_jobs GROUP BY status ORDER BY status"),
        "chapters": one("""
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE upload_status = 'uploaded') AS tg_uploaded,
                   COUNT(*) FILTER (WHERE hf_status = 'uploaded') AS hf_uploaded,
                   COUNT(*) FILTER (WHERE upload_status = 'uploaded' AND hf_status = 'uploaded') AS done,
                   COALESCE(SUM(size_bytes), 0) AS total_bytes
            FROM public.audiobook_chapters
        """),
        "workers": db.fetchall("SELECT worker_id, status, slots, success_jobs, failed_jobs, last_seen_at FROM public.hub_workers ORDER BY created_at DESC LIMIT 50"),
        "scan_runs": db.fetchall("SELECT run_id, channel_mid, trigger, status, pages_fetched, videos_seen, videos_new, videos_skipped, started_at, finished_at FROM public.hub_scan_runs ORDER BY run_id DESC LIMIT 20"),
    }
    return db.jsonable(out)


def audit(limit: int = 100) -> list[dict]:
    return db.jsonable(db.fetchall(
        "SELECT * FROM public.hub_audit_logs ORDER BY id DESC LIMIT %s", (int(limit),)))


def settings_view() -> dict:
    """只读配置视图：敏感项仅返回是否已设置/数量，绝不返回明文。"""
    secret_keys = {"HF_AUDIO_TOKEN", "TG_BOT_TOKENS", "BILI_COOKIE"}
    out = {
        "HUB_CATEGORY": settings.CATEGORY,
        "LEASE_SECONDS": settings.LEASE_SECONDS,
        "HEARTBEAT_SECONDS": settings.HEARTBEAT_SECONDS,
        "MAX_ATTEMPTS": settings.MAX_ATTEMPTS,
        "AUDIO_BITRATE": settings.AUDIO_BITRATE,
        "SEG_TARGET_SECONDS": settings.SEG_TARGET_SECONDS,
        "TG_SPLIT_THRESHOLD_MB": settings.TG_SPLIT_THRESHOLD_MB,
        "TG_SPLIT_THRESHOLD_SECONDS": settings.TG_SPLIT_THRESHOLD_SECONDS,
        "DF_REQUIRED": settings.DF_REQUIRED,
    }
    out["TG_CHAT_ID"] = settings.TG_CHAT_ID
    out["HF_AUDIO_REPO"] = settings.HF_AUDIO_REPO
    out["TG_BOT_TOKENS_COUNT"] = len([t for t in settings.TG_BOT_TOKENS.split(",") if t.strip()])
    out["HF_AUDIO_TOKEN_SET"] = bool(settings.HF_AUDIO_TOKEN)
    out["BILI_COOKIE_SET"] = bool(settings.BILI_COOKIE)
    out["secret_keys"] = sorted(secret_keys)
    return out
