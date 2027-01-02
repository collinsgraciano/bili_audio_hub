"""任务队列：认领 / 心跳 / 进度 / 日志 / 切片 / 回报（fencing + 单调指针 + 事务聚合）/ 看门狗。

对应 PLAN §6.3~§6.5 / §7 / §9.3。
"""
from __future__ import annotations

import json
import re
import time

from psycopg2.extras import execute_values

from .. import db, settings
from ..errors import ApiError
from . import books as books_svc
from . import meta
from .audit import add_audit

TERMINAL_JOB = ("done", "dead", "failed", "cancelled")
ACTIVE_JOB = ("queued", "leased", "running")

# 日志保留期清理：看门狗每 15s 跑一次，但清理最多每小时执行一次；单批 5000 行、单次最多 40 批，
# 避免一次性删百万行造成长事务/长锁（剩余的下个小时继续删）。
LOG_PURGE_INTERVAL_SECONDS = 3600
LOG_PURGE_BATCH = 5000
LOG_PURGE_MAX_BATCHES = 40
_last_log_purge_at: float = 0.0


def _backoff(attempt: int, code: str = "") -> int:
    base = 30 * (2 ** max(int(attempt) - 1, 0))
    if code in ("TG_TOO_LARGE", "DF_FAILED", "AUDIO_INVALID"):
        base = max(base, 120)
    return int(min(1800, base))


# ────────────────────────────── 视图组装 ──────────────────────────────

def _assemble(r: dict, ch: dict) -> dict:
    """由 hub_jobs 行 + 章节行（含 _book_name）组装 Worker 任务描述。"""
    p = r.get("payload") or {}
    page = int(p.get("page") or ch["page"] or 1)
    seg_no = int(p.get("seg_no") or ch["seg_no"] or 1)
    seg_count = int(p.get("seg_count") or 1)
    return {
        "job_id": int(r["job_id"]),
        "attempt": int(r["attempt"]),
        "max_attempts": int(r.get("max_attempts") or settings.MAX_ATTEMPTS),
        "book_id": r["book_id"],
        "chapter_id": r["chapter_id"],
        "bvid": r["bvid"],
        "page": page,
        "seg_no": seg_no,
        "seg_count": seg_count,
        "cid": p.get("cid"),
        "part_title": p.get("part_title") or "",
        "chapter_name": ch["chapter_name"],
        "book_name": ch.get("_book_name") or p.get("book_name") or "",
        "duration": int(p.get("duration") or ch.get("duration_seconds") or 0),
        "page_count": int(p.get("page_count") or 0),
        "done": {
            "tg": ch["upload_status"] == "uploaded",
            "hf": ch["hf_status"] == "uploaded",
        },
        "tg": ({"file_id": ch["telegram_file_id"], "message_id": ch["telegram_message_id"],
                "bot_id": ch["telegram_bot_id"], "bot_user_id": ch["telegram_bot_user_id"]}
               if ch["telegram_file_id"] else None),
        "hf": ({"url": ch["hf_url"], "size": ch["size_bytes"], "sha256": ch["content_sha256"]}
               if ch["hf_url"] else None),
    }


_VIEW_SQL = """
    SELECT c.*, b.book_name AS _book_name
    FROM public.audiobook_chapters c
    LEFT JOIN public.books b ON b.book_id = c.book_id
"""


def _job_view(cur, r: dict) -> dict:
    """把 hub_jobs 行组装成下发给 Worker 的任务描述（含 done 续跑标记与已有指针）。"""
    cur.execute(_VIEW_SQL + " WHERE c.book_id = %s AND c.chapter_id = %s", (r["book_id"], r["chapter_id"]))
    ch = cur.fetchone()
    if not ch:
        raise ApiError(409, "CHAPTER_MISSING", f"章节行缺失 {r['book_id']}/{r['chapter_id']}")
    return _assemble(r, dict(ch))


def _job_views(cur, rows: list[dict]) -> list[dict]:
    """批量组装（1 次查询取全部章节，避免逐任务往返）。"""
    if not rows:
        return []
    keys = tuple((r["book_id"], r["chapter_id"]) for r in rows)
    cur.execute(_VIEW_SQL + " WHERE (c.book_id, c.chapter_id) IN %s", (keys,))
    chmap = {(x["book_id"], x["chapter_id"]): dict(x) for x in cur.fetchall()}
    out = []
    for r in rows:
        ch = chmap.get((r["book_id"], r["chapter_id"]))
        if not ch:
            raise ApiError(409, "CHAPTER_MISSING", f"章节行缺失 {r['book_id']}/{r['chapter_id']}")
        out.append(_assemble(r, ch))
    return out


# ────────────────────────────── 认领 ──────────────────────────────

def claim(worker_id: str, limit: int = 1) -> list[dict]:
    """认领任务。

    锁顺序约定（避免与 report/heartbeat 互锁）：hub_jobs → audiobook_chapters
    → hub_videos/books → hub_workers。这里对 worker 行只做普通查询，不在事务开头
    先锁 worker 行；worker 状态更新放到事务最后（叶子资源，取锁后不再申请其它锁）。
    """
    limit = max(1, min(int(limit or 1), 20))
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("SELECT status FROM public.hub_workers WHERE worker_id = %s", (worker_id,))
        w = cur.fetchone()
        if not w:
            raise ApiError(401, "WORKER_UNKNOWN", "worker 未注册")
        if w["status"] in ("disabled", "revoked"):
            raise ApiError(401, "WORKER_DISABLED", "worker 已禁用")
        cur.execute("""
            WITH candidate AS (
              SELECT j.job_id
              FROM public.hub_jobs j
              WHERE j.job_type = 'ingest_chapter'
                AND j.attempt < j.max_attempts
                AND (
                  (j.status = 'queued' AND j.next_run_at <= now())
                  OR (j.status IN ('leased', 'running') AND j.lease_expires_at < now())
                )
              ORDER BY j.priority ASC, j.job_id ASC
              LIMIT %s
              FOR UPDATE SKIP LOCKED
            )
            UPDATE public.hub_jobs j
            SET status = 'leased', worker_id = %s, attempt = j.attempt + 1,
                claimed_at = now(), heartbeat_at = now(),
                lease_expires_at = now() + make_interval(secs => %s),
                next_run_at = now(), error_stage = NULL, error_code = NULL, error_message = NULL,
                updated_at = now()
            FROM candidate c WHERE j.job_id = c.job_id
            RETURNING j.job_id, j.book_id, j.chapter_id, j.bvid, j.attempt, j.payload, j.max_attempts
        """, (limit, worker_id, settings.LEASE_SECONDS))
        rows = [dict(r) for r in cur.fetchall()]
        jobs = _job_views(cur, rows)
        books_touched = []
        if rows:
            if len(rows) > 1:
                # 一次认领多行时按 (book_id, chapter_id) 固定顺序先锁章节行，避免多行 UPDATE 取锁顺序不确定
                keys = tuple(sorted((r["book_id"], r["chapter_id"]) for r in rows))
                cur.execute("""SELECT book_id, chapter_id FROM public.audiobook_chapters
                               WHERE (book_id, chapter_id) IN %s
                               ORDER BY book_id, chapter_id FOR UPDATE""", (keys,))
            execute_values(cur, """
                UPDATE public.audiobook_chapters c
                SET upload_status = CASE WHEN c.upload_status = 'pending' THEN 'processing' ELSE c.upload_status END,
                    stage = CASE WHEN c.upload_status = 'uploaded' AND c.hf_status = 'uploaded'
                                 THEN c.stage ELSE 'claimed' END,
                    worker_id = v.worker_id, claimed_at = now(),
                    attempt_count = GREATEST(c.attempt_count, v.attempt), updated_at = now()
                FROM (VALUES %s) AS v(book_id, chapter_id, worker_id, attempt)
                WHERE c.book_id = v.book_id AND c.chapter_id = v.chapter_id
            """, [(r["book_id"], r["chapter_id"], worker_id, int(r["attempt"])) for r in rows])
            execute_values(cur, """
                INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message)
                VALUES %s
            """, [(int(r["job_id"]), worker_id, int(r["attempt"]), "INFO", "claim",
                   f"claimed attempt={r['attempt']}/{r.get('max_attempts') or settings.MAX_ATTEMPTS}")
                  for r in rows])
            for r in rows:
                if r["book_id"] not in books_touched:
                    books_touched.append(r["book_id"])
        for book_id in books_touched:
            books_svc.refresh_video_status(cur, book_id)
        # worker 行最后更新（叶子锁，避免「持 worker 行等 job/chapter」的环）
        cur.execute("""UPDATE public.hub_workers SET last_seen_at = now(), status = 'online',
                       last_job_at = CASE WHEN %s > 0 THEN now() ELSE last_job_at END, updated_at = now()
                       WHERE worker_id = %s""", (len(jobs), worker_id))
    return jobs


# ────────────────────────────── 心跳 / 进度 / 日志 ──────────────────────────────

def heartbeat(worker_id: str, running: list[dict] | None, stats: dict | None = None) -> dict:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("SELECT status FROM public.hub_workers WHERE worker_id = %s", (worker_id,))
        w = cur.fetchone()
        if not w:
            raise ApiError(401, "WORKER_UNKNOWN", "worker 未注册")
        if w["status"] in ("disabled", "revoked"):
            raise ApiError(401, "WORKER_DISABLED", "worker 已禁用")
        active: list[int] = []
        for item in (running or []):
            try:
                jid, att = int(item.get("job_id")), int(item.get("attempt") or 0)
            except (TypeError, ValueError):
                continue
            cur.execute("""
                UPDATE public.hub_jobs
                SET heartbeat_at = now(), lease_expires_at = now() + make_interval(secs => %s),
                    status = CASE WHEN status = 'leased' THEN 'running' ELSE status END, updated_at = now()
                WHERE job_id = %s AND worker_id = %s AND attempt = %s AND status IN ('leased', 'running')
                RETURNING job_id, book_id, chapter_id
            """, (settings.LEASE_SECONDS, jid, worker_id, att))
            r = cur.fetchone()
            if r:
                active.append(int(r["job_id"]))
                stage = item.get("stage")
                if stage:
                    cur.execute("""
                        UPDATE public.audiobook_chapters SET stage = %s, updated_at = now()
                        WHERE book_id = %s AND chapter_id = %s
                    """, (str(stage)[:20], r["book_id"], r["chapter_id"]))
        # worker 行最后更新（叶子锁）
        cur.execute("""UPDATE public.hub_workers SET last_seen_at = now(), status = 'online', updated_at = now()
                       WHERE worker_id = %s""", (worker_id,))
        if stats:
            cur.execute("""
                UPDATE public.hub_workers SET
                    total_jobs = COALESCE(%s, total_jobs),
                    success_jobs = COALESCE(%s, success_jobs),
                    failed_jobs = COALESCE(%s, failed_jobs)
                WHERE worker_id = %s
            """, (stats.get("total_jobs"), stats.get("success_jobs"), stats.get("failed_jobs"), worker_id))
    return {"active_job_ids": active, "drain": False}


def _fence(cur, job_id: int, worker_id: str, attempt: int):
    cur.execute("SELECT * FROM public.hub_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
    job = cur.fetchone()
    if not job:
        raise ApiError(404, "JOB_NOT_FOUND", f"job {job_id} 不存在")
    if (job["worker_id"] != worker_id or int(job["attempt"]) != int(attempt)
            or job["status"] not in ("leased", "running")):
        raise ApiError(409, "LEASE_LOST",
                       f"job {job_id} 租约已丢失（status={job['status']} worker={job['worker_id']} attempt={job['attempt']}）")
    return dict(job)


def progress(job_id: int, worker_id: str, attempt: int, stage: str | None, percent=None, note: str | None = None) -> dict:
    with db.tx() as conn, db.cursor(conn) as cur:
        job = _fence(cur, job_id, worker_id, attempt)
        cur.execute("""
            UPDATE public.hub_jobs SET status = 'running', heartbeat_at = now(),
                lease_expires_at = now() + make_interval(secs => %s), updated_at = now()
            WHERE job_id = %s
        """, (settings.LEASE_SECONDS, job_id))
        if stage:
            cur.execute("""UPDATE public.audiobook_chapters SET stage = %s, updated_at = now()
                           WHERE book_id = %s AND chapter_id = %s""",
                        (str(stage)[:20], job["book_id"], job["chapter_id"]))
        if note:
            cur.execute("""
                INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message)
                VALUES (%s, %s, %s, 'INFO', %s, %s)
            """, (job_id, worker_id, int(attempt), (str(stage) if stage else None), str(note)[:500]))
    return {"ok": True}


def log(job_id: int, worker_id: str | None, attempt: int | None, level: str, stage: str | None, message: str) -> dict:
    msg = re.sub(r"(bot\d+:)[A-Za-z0-9_\-]+", r"\1***", str(message or ""))[:500]
    lv = str(level or "INFO").upper()[:8]
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (int(job_id), worker_id, int(attempt) if attempt is not None else None,
                     lv, (str(stage)[:20] if stage else None), msg))
    return {"ok": True}


# ────────────────────────────── 切片 ──────────────────────────────

def split_job(job_id: int, worker_id: str, attempt: int, seg_count: int, segments: list[dict]) -> dict:
    k = int(seg_count or len(segments or []))
    if k < 2 or k > settings.MAX_SPLIT_SEGMENTS:
        raise ApiError(400, "BAD_SPLIT", f"seg_count 非法: {k}")
    seg_map = {int(s.get("seg_no")): s for s in (segments or []) if s.get("seg_no") is not None}
    with db.tx() as conn, db.cursor(conn) as cur:
        job = _fence(cur, job_id, worker_id, attempt)
        p = job.get("payload") or {}
        cur.execute("SELECT * FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s FOR UPDATE",
                    (job["book_id"], job["chapter_id"]))
        ch = cur.fetchone()
        if not ch:
            raise ApiError(409, "CHAPTER_MISSING", "章节行缺失")
        page = int(p.get("page") or ch["page"] or 1)
        bvid = job["bvid"]
        base_name = re.sub(r"（第\d+段）$", "", ch["chapter_name"] or "")
        seg1_name = meta.seg_chapter_name(base_name, 1, k)
        cur.execute("""UPDATE public.audiobook_chapters SET chapter_name = %s, updated_at = now()
                       WHERE book_id = %s AND chapter_id = %s""", (seg1_name, job["book_id"], ch["chapter_id"]))
        chapters_out = [{
            "chapter_id": ch["chapter_id"], "seg_no": 1, "chapter_name": seg1_name,
            "duration": int(ch.get("duration_seconds") or 0),
            "size": (seg_map.get(1) or {}).get("size"), "sha256": (seg_map.get(1) or {}).get("sha256"),
        }]
        jobs_out = []
        for seg_no in range(2, k + 1):
            s = seg_map.get(seg_no) or {}
            cid_str = meta.chapter_id_for(page, seg_no)
            cname = meta.seg_chapter_name(base_name, seg_no, k)
            dur = int(s.get("duration") or 0)
            cur.execute("""
                INSERT INTO public.audiobook_chapters
                    (book_id, chapter_id, book_name, chapter_name, page, seg_no, duration_seconds,
                     segment_start_seconds, segment_end_seconds, size_bytes, content_sha256,
                     upload_status, hf_status, stage)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', 'pending', 'leased')
                ON CONFLICT (book_id, chapter_id) DO NOTHING
            """, (job["book_id"], cid_str, ch["book_name"], cname, page, seg_no, dur,
                  s.get("start"), s.get("end"), s.get("size"), s.get("sha256")))
            p_seg = dict(p, page=page, seg_no=seg_no, seg_count=k, chapter_name=cname, duration=dur,
                         book_id=job["book_id"])
            cur.execute("""
                INSERT INTO public.hub_jobs
                    (job_type, book_id, chapter_id, bvid, channel_mid, payload, priority, max_attempts,
                     status, worker_id, attempt, claimed_at, heartbeat_at, lease_expires_at)
                VALUES ('ingest_chapter', %s, %s, %s, %s, %s::jsonb, %s, %s, 'leased', %s, 1,
                        now(), now(), now() + make_interval(secs => %s))
                ON CONFLICT (job_type, book_id, chapter_id)
                    WHERE job_type = 'ingest_chapter' AND status IN ('queued', 'leased', 'running')
                DO NOTHING
                RETURNING job_id, book_id, chapter_id, bvid, attempt, payload, max_attempts
            """, (job["book_id"], cid_str, bvid, job.get("channel_mid"), json.dumps(p_seg, ensure_ascii=False),
                  int(job.get("priority") or 100), int(job.get("max_attempts") or settings.MAX_ATTEMPTS),
                  worker_id, settings.LEASE_SECONDS))
            r = cur.fetchone()
            if r:
                view = _job_view(cur, dict(r))
                view["done"] = {"tg": False, "hf": False}
                view["tg"] = None
                view["hf"] = None
                jobs_out.append(view)
                cur.execute("UPDATE public.audiobook_chapters SET worker_id = %s, claimed_at = now(), updated_at = now() WHERE book_id = %s AND chapter_id = %s",
                            (worker_id, job["book_id"], cid_str))
                cur.execute("""INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message)
                               VALUES (%s, %s, 1, 'INFO', 'split', %s)""",
                            (r["job_id"], worker_id, f"leased by split of job {job_id} seg {seg_no}/{k}"))
            chapters_out.append({"chapter_id": cid_str, "seg_no": seg_no, "chapter_name": cname,
                                 "duration": dur, "size": s.get("size"), "sha256": s.get("sha256")})
        cur.execute("UPDATE public.hub_parts SET chapter_count = %s WHERE bvid = %s AND page = %s", (k, bvid, page))
        books_svc.aggregate_book(cur, job["book_id"])
        books_svc.refresh_video_status(cur, job["book_id"])
        books_svc.rebuild_book_data(cur, job["book_id"])
        add_audit(cur, f"worker:{worker_id}", "job_split", "job", str(job_id), book_id=job["book_id"],
                  detail={"seg_count": k, "chapters": [c["chapter_id"] for c in chapters_out]})
        return {"chapters": chapters_out, "jobs": jobs_out}


# ────────────────────────────── 回报 ──────────────────────────────

def report(job_id: int, worker_id: str, attempt: int, payload: dict) -> dict:
    outcome = str(payload.get("outcome") or "").lower()
    if outcome not in ("success", "retryable", "fatal"):
        raise ApiError(400, "BAD_OUTCOME", f"outcome 非法: {outcome!r}")
    tg = payload.get("tg") or None
    hf = payload.get("hf") or None
    audio = payload.get("audio") or {}
    error = payload.get("error") or {}
    metrics = payload.get("metrics") or {}
    job_id, attempt = int(job_id), int(attempt)

    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("SELECT * FROM public.hub_jobs WHERE job_id = %s FOR UPDATE", (job_id,))
        job = cur.fetchone()
        if not job:
            raise ApiError(404, "JOB_NOT_FOUND", f"job {job_id} 不存在")
        # 同 (job_id, worker_id, attempt) 重复上报：幂等返回首次结果（N2）
        if (job["status"] == "done" and job["worker_id"] == worker_id
                and int(job["attempt"]) == attempt and job["result"]):
            out = dict(job["result"])
            out["idempotent_replay"] = True
            return out
        if (job["worker_id"] != worker_id or int(job["attempt"]) != attempt
                or job["status"] not in ("leased", "running")):
            raise ApiError(409, "LEASE_LOST",
                           f"job {job_id} 租约已丢失（status={job['status']} worker={job['worker_id']} attempt={job['attempt']}）")
        job = dict(job)

        # ── 成功路径 ──
        if outcome == "success":
            cur.execute("SELECT * FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s FOR UPDATE",
                        (job["book_id"], job["chapter_id"]))
            ch = cur.fetchone()
            if not ch:
                raise ApiError(409, "CHAPTER_MISSING", f"章节行缺失 {job['book_id']}/{job['chapter_id']}")
            tg_file = ch["telegram_file_id"] or (tg or {}).get("file_id")
            tg_msg = ch["telegram_message_id"] or (tg or {}).get("message_id")
            tg_bot = ch["telegram_bot_id"] or (tg or {}).get("bot_id")
            tg_bot_user = ch["telegram_bot_user_id"] or (tg or {}).get("bot_user_id")
            hf_url_new = ch["hf_url"] or (hf or {}).get("url") or None
            if not hf_url_new and (hf or {}).get("key"):
                hf_url_new = meta.hf_url(job["book_id"], job["chapter_id"])
            hf_new = bool((hf or {}).get("url") or (hf or {}).get("key"))
            tg_ok = ch["upload_status"] == "uploaded" or bool(tg_file)
            hf_ok = ch["hf_status"] == "uploaded" or hf_new
            if not (tg_ok and hf_ok):
                outcome = "retryable"
                error = {"stage": "report", "code": "REPORT_INCOMPLETE",
                         "message": f"成功回报但指针不全 tg_ok={tg_ok} hf_ok={hf_ok}"}
            else:
                size_bytes = ch["size_bytes"] or (hf or {}).get("size") or audio.get("size")
                sha = ch["content_sha256"] or (hf or {}).get("sha256")
                dur = int(round(float(audio["duration"]))) if audio.get("duration") else ch["duration_seconds"]
                cur.execute("""
                    UPDATE public.audiobook_chapters SET
                        telegram_file_id = %s, telegram_message_id = %s,
                        telegram_bot_id = %s, telegram_bot_user_id = %s,
                        upload_status = 'uploaded', uploaded_at = COALESCE(uploaded_at, now()),
                        hf_url = %s, hf_status = 'uploaded', hf_uploaded_at = COALESCE(hf_uploaded_at, now()),
                        audio_url = %s, size_bytes = %s, content_sha256 = %s, duration_seconds = %s,
                        stage = 'done', worker_id = %s, error_message = NULL, updated_at = now()
                    WHERE book_id = %s AND chapter_id = %s
                """, (tg_file, tg_msg, tg_bot, tg_bot_user, hf_url_new, hf_url_new,
                      size_bytes, sha, dur, worker_id, job["book_id"], job["chapter_id"]))
                cur.execute("""
                    UPDATE public.hub_jobs SET status = 'done', finished_at = now(),
                        error_stage = NULL, error_code = NULL, error_message = NULL,
                        result = %s::jsonb, updated_at = now()
                    WHERE job_id = %s
                """, (json.dumps({"ok": True, "job": {"status": "done"}}, ensure_ascii=False), job_id))
                cur.execute("""
                    INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message)
                    VALUES (%s, %s, %s, 'INFO', 'done', %s)
                """, (job_id, worker_id, attempt,
                      f"success tg={'new' if tg else 'existing'} hf={'new' if hf else 'existing'} "
                      f"size={size_bytes} dur={dur} sec={metrics.get('seconds')}"))
                agg = books_svc.refresh_book(cur, job["book_id"])
                # worker 行最后更新（叶子锁，避免与 claim 开头锁 worker 行形成环）
                cur.execute("UPDATE public.hub_workers SET success_jobs = success_jobs + 1, last_job_at = now(), last_seen_at = now() WHERE worker_id = %s", (worker_id,))
                res = {"ok": True, "job": {"status": "done"},
                       "book": {"book_status": agg["book_status"], "done": agg["done"], "total": agg["total"]},
                       "video_status": agg["video_status"]}
                cur.execute("UPDATE public.hub_jobs SET result = %s::jsonb WHERE job_id = %s",
                            (json.dumps(res, ensure_ascii=False), job_id))
                add_audit(cur, f"worker:{worker_id}", "job_done", "job", str(job_id), book_id=job["book_id"],
                          detail={"chapter_id": job["chapter_id"], "attempt": attempt,
                                  "book_status": agg["book_status"], "video_status": agg["video_status"]})
                return res

        # ── 失败路径（retryable / fatal / 次数耗尽）──
        max_att = int(job["max_attempts"] or settings.MAX_ATTEMPTS)
        err_stage = str(error.get("stage") or "unknown")[:20]
        err_code = str(error.get("code") or ("RETRYABLE" if outcome == "retryable" else "FATAL"))[:32]
        err_msg = str(error.get("message") or "")[:1000]
        backoff = None
        if outcome == "retryable" and attempt < max_att:
            backoff = _backoff(attempt, err_code)
            cur.execute("""
                UPDATE public.hub_jobs SET status = 'queued', worker_id = NULL, claimed_at = NULL,
                    heartbeat_at = NULL, lease_expires_at = NULL,
                    next_run_at = now() + make_interval(secs => %s),
                    error_stage = %s, error_code = %s, error_message = %s,
                    result = %s::jsonb, updated_at = now()
                WHERE job_id = %s
            """, (backoff, err_stage, err_code, err_msg,
                  json.dumps({"ok": False, "outcome": outcome, "error": error}, ensure_ascii=False), job_id))
            job_status = "queued"
            cur.execute("""
                UPDATE public.audiobook_chapters SET
                    upload_status = CASE WHEN upload_status = 'uploaded' THEN 'uploaded' ELSE 'pending' END,
                    hf_status = CASE WHEN hf_status = 'uploaded' THEN 'uploaded' ELSE 'pending' END,
                    stage = NULL, worker_id = NULL, claimed_at = NULL, error_message = %s, updated_at = now()
                WHERE book_id = %s AND chapter_id = %s
            """, (f"{err_code}: {err_msg}"[:500], job["book_id"], job["chapter_id"]))
        else:
            cur.execute("""
                UPDATE public.hub_jobs SET status = 'dead', worker_id = NULL, claimed_at = NULL,
                    heartbeat_at = NULL, lease_expires_at = NULL, finished_at = now(),
                    error_stage = %s, error_code = %s, error_message = %s,
                    result = %s::jsonb, updated_at = now()
                WHERE job_id = %s
            """, (err_stage, err_code, err_msg,
                  json.dumps({"ok": False, "outcome": outcome, "error": error}, ensure_ascii=False), job_id))
            job_status = "dead"
            cur.execute("""
                UPDATE public.audiobook_chapters SET
                    upload_status = CASE WHEN upload_status = 'uploaded' THEN 'uploaded' ELSE 'failed' END,
                    hf_status = CASE WHEN hf_status = 'uploaded' THEN 'uploaded' ELSE 'failed' END,
                    stage = 'failed', worker_id = NULL, claimed_at = NULL, error_message = %s, updated_at = now()
                WHERE book_id = %s AND chapter_id = %s
            """, (f"{err_code}: {err_msg}"[:500], job["book_id"], job["chapter_id"]))
        cur.execute("""
            INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (job_id, worker_id, attempt, "ERROR" if job_status == "dead" else "WARN", err_stage,
              f"{outcome} {err_code}: {err_msg}"[:500]))
        agg = books_svc.refresh_book(cur, job["book_id"])
        if job_status == "dead":
            cur.execute("UPDATE public.hub_workers SET failed_jobs = failed_jobs + 1, last_job_at = now(), last_seen_at = now() WHERE worker_id = %s", (worker_id,))
        add_audit(cur, f"worker:{worker_id}", f"job_{job_status}", "job", str(job_id), book_id=job["book_id"],
                  detail={"chapter_id": job["chapter_id"], "attempt": attempt, "error_code": err_code,
                          "book_status": agg["book_status"], "video_status": agg["video_status"]})
        return {"ok": True, "job": {"status": job_status, "next_run_at_seconds": backoff, "error_code": err_code},
                "book": {"book_status": agg["book_status"], "done": agg["done"], "total": agg["total"]},
                "video_status": agg["video_status"]}


# ────────────────────────────── 看门狗 ──────────────────────────────

def _purge_expired_logs(cur, table: str, days: int) -> int:
    """分批删除 created_at 超过保留天数的日志行，返回删除行数；days<=0 表示不清理。

    table 仅允许调用方传入固定表名（白名单校验，防拼接注入）。分批用 (created_at, id) 索引取最老的
    LOG_PURGE_BATCH 行，删完一批再取下一批，单批一个短事务内的子语句，避免长锁。
    """
    if days <= 0:
        return 0
    if table not in ("hub_job_logs", "hub_audit_logs"):
        raise ValueError(f"unsupported log table: {table!r}")
    total = 0
    for _ in range(LOG_PURGE_MAX_BATCHES):
        cur.execute(f"""
            WITH doomed AS (
                SELECT id FROM public.{table}
                WHERE created_at < now() - make_interval(days => %s)
                ORDER BY created_at, id
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            DELETE FROM public.{table} t USING doomed d WHERE t.id = d.id
        """, (int(days), int(LOG_PURGE_BATCH)))
        n = cur.rowcount or 0
        total += n
        if n < LOG_PURGE_BATCH:
            break
    return total


def watchdog() -> dict:
    global _last_log_purge_at
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""
            WITH expired AS (
              SELECT job_id, attempt, max_attempts FROM public.hub_jobs
              WHERE status IN ('leased', 'running') AND lease_expires_at < now()
              FOR UPDATE SKIP LOCKED
            )
            UPDATE public.hub_jobs j
            SET status = CASE WHEN e.attempt >= e.max_attempts THEN 'dead' ELSE 'queued' END,
                worker_id = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
                next_run_at = now() + make_interval(secs => LEAST(1800, 30 * power(2, GREATEST(e.attempt - 1, 0)))),
                error_code = COALESCE(j.error_code, 'LEASE_EXPIRED'), error_stage = COALESCE(j.error_stage, 'lease'),
                error_message = COALESCE(j.error_message, 'worker lease expired'),
                finished_at = CASE WHEN e.attempt >= e.max_attempts THEN now() ELSE NULL END,
                updated_at = now()
            FROM expired e WHERE j.job_id = e.job_id
            RETURNING j.job_id, j.status, j.book_id, j.chapter_id, j.attempt
        """)
        expired = [dict(r) for r in cur.fetchall()]
        cur.execute("""
            WITH cand AS (
                SELECT c.book_id, c.chapter_id
                FROM public.audiobook_chapters c
                WHERE c.upload_status = 'processing'
                  AND NOT EXISTS (SELECT 1 FROM public.hub_jobs j
                                  WHERE j.job_type = 'ingest_chapter' AND j.book_id = c.book_id AND j.chapter_id = c.chapter_id
                                    AND j.status IN ('leased', 'running'))
                FOR UPDATE SKIP LOCKED
            )
            UPDATE public.audiobook_chapters c SET
                upload_status = CASE WHEN c.upload_status = 'processing' THEN 'pending' ELSE c.upload_status END,
                worker_id = NULL, claimed_at = NULL, stage = NULL, updated_at = now()
            FROM cand WHERE c.book_id = cand.book_id AND c.chapter_id = cand.chapter_id
        """)
        reset_chapters = cur.rowcount
        for r in expired:
            cur.execute("""INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message)
                           VALUES (%s, NULL, %s, 'WARN', 'lease', %s)""",
                        (r["job_id"], r["attempt"], f"lease expired -> {r['status']}"))
            if r["status"] == "dead":
                cur.execute("""
                    UPDATE public.audiobook_chapters SET
                        upload_status = CASE WHEN upload_status = 'uploaded' THEN 'uploaded' ELSE 'failed' END,
                        hf_status = CASE WHEN hf_status = 'uploaded' THEN 'uploaded' ELSE 'failed' END,
                        stage = 'failed', updated_at = now()
                    WHERE book_id = %s AND chapter_id = %s
                """, (r["book_id"], r["chapter_id"]))
        for book_id in sorted({r["book_id"] for r in expired}):
            books_svc.refresh_book(cur, book_id)
        # worker 行最后更新（叶子锁）
        cur.execute("""
            UPDATE public.hub_workers SET status = 'offline', updated_at = now()
            WHERE status = 'online' AND (last_seen_at IS NULL OR last_seen_at < now() - make_interval(secs => %s))
        """, (settings.WORKER_OFFLINE_SECONDS,))
        offline = cur.rowcount
        # 离线超过 WORKER_PURGE_AFTER_SECONDS（默认 1 小时）的 Worker 从列表自动删除；
        # 仅删 status='offline'（disabled/revoked 保留），且不删仍持有活跃租约的 Worker
        purged: list[str] = []
        purge_after = int(getattr(settings, "WORKER_PURGE_AFTER_SECONDS", 3600) or 0)
        if purge_after > 0:
            cur.execute("""
                WITH gone AS (
                    SELECT w.worker_id
                    FROM public.hub_workers w
                    WHERE w.status = 'offline'
                      AND w.last_seen_at IS NOT NULL
                      AND w.last_seen_at < now() - make_interval(secs => %s)
                      AND NOT EXISTS (SELECT 1 FROM public.hub_jobs j
                                      WHERE j.worker_id = w.worker_id
                                        AND j.status IN ('leased', 'running'))
                    FOR UPDATE OF w SKIP LOCKED
                )
                DELETE FROM public.hub_workers w
                USING gone g
                WHERE w.worker_id = g.worker_id
                RETURNING w.worker_id
            """, (purge_after,))
            purged = [r["worker_id"] for r in cur.fetchall()]
            if purged:
                add_audit(cur, "system", "worker_autopurge", "worker", None,
                          detail={"worker_ids": purged, "offline_seconds": purge_after})
        # 探测认领后卡在 probing 的视频（Hub 崩溃/重启）退回 discovered，交给探测调度重新认领
        cur.execute("""
            UPDATE public.hub_videos SET status = 'discovered', updated_at = now()
            WHERE status = 'probing' AND updated_at < now() - make_interval(secs => %s)
        """, (settings.PROBE_STALE_SECONDS,))
        reset_probing = cur.rowcount
        # 日志保留期清理：hub_job_logs 保留 JOB_LOG_RETENTION_DAYS 天、hub_audit_logs 保留
        # AUDIT_RETENTION_DAYS 天（默认 7 / 10，0 = 不清理）；最多每小时执行一次
        purged_job_logs = purged_audit_logs = 0
        now_ts = time.time()
        if now_ts - _last_log_purge_at >= LOG_PURGE_INTERVAL_SECONDS:
            purged_job_logs = _purge_expired_logs(
                cur, "hub_job_logs", int(getattr(settings, "JOB_LOG_RETENTION_DAYS", 7) or 0))
            purged_audit_logs = _purge_expired_logs(
                cur, "hub_audit_logs", int(getattr(settings, "AUDIT_RETENTION_DAYS", 10) or 0))
            _last_log_purge_at = now_ts
    return {"expired_jobs": expired, "offline_workers": int(offline), "reset_chapters": int(reset_chapters),
            "purged_workers": purged, "reset_probing": int(reset_probing),
            "purged_job_logs": int(purged_job_logs), "purged_audit_logs": int(purged_audit_logs)}


# ────────────────────────────── 管理动作 ──────────────────────────────

def requeue_job(job_id: int, actor: str = "admin") -> dict:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""
            UPDATE public.hub_jobs
            SET status = 'queued', attempt = 0, worker_id = NULL, claimed_at = NULL, heartbeat_at = NULL,
                lease_expires_at = NULL, next_run_at = now(), error_stage = NULL, error_code = NULL,
                error_message = NULL, finished_at = NULL, result = NULL, updated_at = now()
            WHERE job_id = %s AND status IN ('dead', 'failed', 'cancelled')
            RETURNING job_id, book_id, chapter_id
        """, (int(job_id),))
        r = cur.fetchone()
        if not r:
            raise ApiError(409, "JOB_NOT_REQUEUEABLE", f"job {job_id} 当前状态不可重排")
        cur.execute("""
            UPDATE public.audiobook_chapters SET
                upload_status = CASE WHEN upload_status = 'uploaded' THEN 'uploaded' ELSE 'pending' END,
                hf_status = CASE WHEN hf_status = 'uploaded' THEN 'uploaded' ELSE 'pending' END,
                stage = NULL, worker_id = NULL, claimed_at = NULL, error_message = NULL, updated_at = now()
            WHERE book_id = %s AND chapter_id = %s
        """, (r["book_id"], r["chapter_id"]))
        agg = books_svc.refresh_book(cur, r["book_id"])
        add_audit(cur, actor, "job_requeue", "job", str(job_id), book_id=r["book_id"], detail={"chapter_id": r["chapter_id"]})
    return {"ok": True, "job_id": int(job_id), "book_id": r["book_id"], "chapter_id": r["chapter_id"], "book": agg}


def abandon(job_id: int, worker_id: str, attempt: int) -> dict:
    """Worker 主动释放租约（drain / 停机 / 中断）。

    与看门狗回收不同：任务立即回到 queued 且不退避、**不消耗尝试次数**（attempt 回退 1，
    下次认领仍是原编号），章节退回 pending。被释放后旧 Worker 的 progress/report 都会 409 LEASE_LOST（fencing）。
    """
    job_id, attempt = int(job_id), int(attempt)
    with db.tx() as conn, db.cursor(conn) as cur:
        job = _fence(cur, job_id, worker_id, attempt)
        cur.execute("""
            UPDATE public.hub_jobs
            SET status = 'queued', worker_id = NULL, claimed_at = NULL, heartbeat_at = NULL,
                lease_expires_at = NULL, attempt = GREATEST(attempt - 1, 0),
                next_run_at = now(), error_stage = NULL, error_code = NULL, error_message = NULL,
                updated_at = now()
            WHERE job_id = %s
        """, (job_id,))
        cur.execute("""
            UPDATE public.audiobook_chapters SET
                upload_status = CASE WHEN upload_status = 'uploaded' THEN 'uploaded' ELSE 'pending' END,
                hf_status = CASE WHEN hf_status = 'uploaded' THEN 'uploaded' ELSE 'pending' END,
                stage = NULL, worker_id = NULL, claimed_at = NULL, updated_at = now()
            WHERE book_id = %s AND chapter_id = %s
        """, (job["book_id"], job["chapter_id"]))
        cur.execute("""
            INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message)
            VALUES (%s, %s, %s, 'INFO', 'abandon', %s)
        """, (job_id, worker_id, attempt, "worker released lease (drain) -> queued"))
        agg = books_svc.refresh_book(cur, job["book_id"])
        add_audit(cur, f"worker:{worker_id}", "job_abandon", "job", str(job_id), book_id=job["book_id"],
                  detail={"chapter_id": job["chapter_id"], "attempt": attempt})
    return {"ok": True, "job": {"status": "queued"}, "book": agg}


def cancel_job(job_id: int, actor: str = "admin") -> dict:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""
            UPDATE public.hub_jobs SET status = 'cancelled', worker_id = NULL, claimed_at = NULL,
                heartbeat_at = NULL, lease_expires_at = NULL, finished_at = now(), updated_at = now()
            WHERE job_id = %s AND status IN ('queued', 'leased', 'running')
            RETURNING job_id, book_id, chapter_id
        """, (int(job_id),))
        r = cur.fetchone()
        if not r:
            raise ApiError(409, "JOB_NOT_CANCELABLE", f"job {job_id} 当前状态不可取消")
        cur.execute("""
            UPDATE public.audiobook_chapters SET
                upload_status = CASE WHEN upload_status = 'uploaded' THEN 'uploaded' ELSE 'pending' END,
                hf_status = CASE WHEN hf_status = 'uploaded' THEN 'uploaded' ELSE 'pending' END,
                stage = NULL, worker_id = NULL, claimed_at = NULL, updated_at = now()
            WHERE book_id = %s AND chapter_id = %s
        """, (r["book_id"], r["chapter_id"]))
        agg = books_svc.refresh_book(cur, r["book_id"])
        add_audit(cur, actor, "job_cancel", "job", str(job_id), book_id=r["book_id"], detail={"chapter_id": r["chapter_id"]})
    return {"ok": True, "job_id": int(job_id), "book": agg}
