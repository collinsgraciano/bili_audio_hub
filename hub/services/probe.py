"""视频探测 / 入队：view → hub_videos + hub_parts + books + audiobook_chapters + hub_jobs。

对应 PLAN §3 / §4.3 / §4.4 / §5 / §9.4（POST /api/hub/videos/import）与 F2。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .. import db, settings
from ..errors import ApiError
from . import books as books_svc
from . import meta
from .audit import add_audit


def _bili_client():
    from hub_worker.bili_api import BiliClient
    return BiliClient(proxy=settings.BILI_PROXY, cookie=settings.BILI_COOKIE)


def _job_payload(video: dict, book_name: str, page: int, page_count: int, cid, part_title: str,
                 chapter_name: str, duration: int, seg_no: int = 1, seg_count: int = 1) -> dict:
    return {
        "bvid": video["bvid"], "page": int(page), "page_count": int(page_count), "cid": cid,
        "part_title": part_title, "chapter_name": chapter_name, "book_name": book_name,
        "duration": int(duration or 0), "seg_no": int(seg_no), "seg_count": int(seg_count),
        "book_id": video["book_id"],
    }


def _insert_job(cur, video: dict, chapter_id: str, payload: dict, priority: int = 100,
                max_attempts: int | None = None) -> int | None:
    cur.execute("""
        INSERT INTO public.hub_jobs
            (job_type, book_id, chapter_id, bvid, channel_mid, payload, priority, max_attempts)
        VALUES ('ingest_chapter', %s, %s, %s, %s, %s::jsonb, %s, %s)
        ON CONFLICT (job_type, book_id, chapter_id)
            WHERE job_type = 'ingest_chapter' AND status IN ('queued', 'leased', 'running')
        DO NOTHING
        RETURNING job_id
    """, (video["book_id"], chapter_id, video["bvid"], video.get("mid"),
          json.dumps(payload, ensure_ascii=False), int(priority or 100),
          int(max_attempts or settings.MAX_ATTEMPTS)))
    r = cur.fetchone()
    return int(r["job_id"]) if r else None


def _find_idem(cur, key: str) -> dict | None:
    cur.execute("""
        SELECT detail FROM public.hub_audit_logs
        WHERE action = 'video_import' AND detail->>'idempotency_key' = %s
        ORDER BY id DESC LIMIT 1
    """, (key,))
    r = cur.fetchone()
    if not r:
        return None
    resp = (r["detail"] or {}).get("response")
    return resp if isinstance(resp, dict) else None


def _chapters_done(cur, book_id: str) -> tuple[int, int]:
    cur.execute("""
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE upload_status = 'uploaded' AND hf_status = 'uploaded') AS done
        FROM public.audiobook_chapters WHERE book_id = %s
    """, (book_id,))
    r = cur.fetchone()
    return int(r["total"]), int(r["done"])


def import_video(url_or_bvid: str, force: bool = False, idempotency_key: str | None = None,
                 actor: str = "admin", ip: str | None = None, client=None,
                 priority: int | None = None) -> dict:
    from hub_worker.bili_api import BiliClient, BiliError, extract_bvid  # noqa: F401

    bvid = extract_bvid(url_or_bvid)
    if not bvid:
        raise ApiError(400, "BAD_VIDEO_URL", f"无法从输入解析 BV 号: {url_or_bvid!r}")
    book_id = meta.book_id_for(bvid)
    prio = max(1, min(1000, int(priority))) if priority is not None else 100

    # 幂等重放（Idempotency-Key）
    if idempotency_key:
        with db.tx() as conn, db.cursor(conn) as cur:
            prev = _find_idem(cur, idempotency_key)
        if prev is not None:
            out = dict(prev)
            out["reused"] = True
            out["replayed"] = True
            return out

    # 已探测过的视频且非 force：直接走复用/补任务路径（不访问网络）
    existing = db.fetchone("SELECT * FROM public.hub_videos WHERE bvid = %s", (bvid,))
    if existing and existing.get("probed_at") and not force:
        return _reuse_existing(existing, force=False, idempotency_key=idempotency_key, actor=actor, ip=ip)

    # 探测（view 接口）
    c = client or _bili_client()
    try:
        data = c.view(bvid)
    except BiliError as e:
        if e.code == "VIDEO_NOT_FOUND":
            with db.tx() as conn, db.cursor(conn) as cur:
                cur.execute("""
                    INSERT INTO public.hub_videos
                        (bvid, book_id, mid, title, source_url, discover_source, status, skip_reason,
                         error_code, error_message, probed_at)
                    VALUES (%s, %s, NULL, '', %s, 'manual', 'skipped', 'VIDEO_NOT_FOUND', 'VIDEO_NOT_FOUND', %s, now())
                    ON CONFLICT (bvid) DO UPDATE SET status='skipped', skip_reason='VIDEO_NOT_FOUND',
                        error_code='VIDEO_NOT_FOUND', error_message=EXCLUDED.error_message,
                        probed_at=now(), updated_at=now()
                    WHERE public.hub_videos.probed_at IS NULL
                """, (bvid, book_id, f"https://www.bilibili.com/video/{bvid}/", str(e.message)[:400]))
                add_audit(cur, actor, "video_import_failed", "video", bvid, book_id=book_id,
                          detail={"error_code": "VIDEO_NOT_FOUND", "message": str(e.message)[:200]}, ip=ip)
            raise ApiError(404, "VIDEO_NOT_FOUND", f"视频不存在或不可见: {bvid} ({e.message})")
        raise ApiError(502, "BILI_PROBE_FAILED", f"探测失败: {e.code} {e.message}") from e
    except Exception as e:  # noqa: BLE001
        raise ApiError(502, "BILI_NET", f"探测网络异常: {type(e).__name__}: {str(e)[:200]}") from e

    pages = data.get("pages") or []
    owner = data.get("owner") or {}
    owner_mid = owner.get("mid") or data.get("mid")
    owner_name = str(owner.get("name") or "").strip() or f"UP_{owner_mid}"
    raw_title = str(data.get("title") or "").strip()
    book_name = meta.clean_text(raw_title, 120) or f"B站视频_{bvid}"

    with db.tx() as conn, db.cursor(conn) as cur:
        # 锁住视频行（若已有）
        cur.execute("SELECT * FROM public.hub_videos WHERE bvid = %s FOR UPDATE", (bvid,))
        vrow = cur.fetchone()
        if vrow and vrow.get("probed_at") and not force:
            resp = _reuse_existing_in_tx(cur, dict(vrow), force=False, idempotency_key=idempotency_key,
                                         actor=actor, ip=ip)
            return resp

        if not pages:
            cur.execute("""
                INSERT INTO public.hub_videos
                    (bvid, aid, book_id, mid, owner_name, title, description, cover_url, pubdate,
                     duration_seconds, tname, source_url, discover_source, status, skip_reason,
                     error_code, error_message, probed_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'manual', 'skipped', 'NO_PAGES',
                        'NO_PAGES', 'view 未返回分 P 列表', now())
                ON CONFLICT (bvid) DO UPDATE SET status='skipped', skip_reason='NO_PAGES',
                    error_code='NO_PAGES', error_message='view 未返回分 P 列表', probed_at=now(), updated_at=now()
                RETURNING *
            """, (bvid, data.get("aid"), book_id, owner_mid, owner_name, meta.clean_text(raw_title, 500),
                  str(data.get("desc") or "")[:2000], str(data.get("pic") or ""),
                  datetime.fromtimestamp(int(data["pubdate"]), tz=timezone.utc) if data.get("pubdate") else None,
                  int(data.get("duration") or 0), str(data.get("tname") or ""),
                  f"https://www.bilibili.com/video/{bvid}/"))
            add_audit(cur, actor, "video_import_failed", "video", bvid, book_id=book_id,
                      detail={"error_code": "NO_PAGES"}, ip=ip)
            return {"reused": False, "book_id": book_id, "bvid": bvid, "status": "skipped",
                    "skip_reason": "NO_PAGES", "jobs_created": 0}

        cur.execute("SELECT id FROM public.hub_channels WHERE mid = %s", (owner_mid,))
        ch = cur.fetchone()
        channel_id = ch["id"] if ch else None

        page_count = len(pages)
        desc = str(data.get("desc") or "")[:2000]
        cover = str(data.get("pic") or "")
        pubdate = (datetime.fromtimestamp(int(data["pubdate"]), tz=timezone.utc)
                   if data.get("pubdate") else None)
        total_dur = int(data.get("duration") or sum(int(p.get("duration") or 0) for p in pages))

        cur.execute("""
            INSERT INTO public.hub_videos
                (bvid, aid, book_id, channel_id, mid, owner_name, title, description, cover_url,
                 pubdate, duration_seconds, tname, source_url, discover_source, status, page_count,
                 priority, probed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'queued', %s, %s, now())
            ON CONFLICT (bvid) DO UPDATE SET
                aid = EXCLUDED.aid,
                channel_id = COALESCE(public.hub_videos.channel_id, EXCLUDED.channel_id),
                mid = EXCLUDED.mid,
                owner_name = EXCLUDED.owner_name,
                title = EXCLUDED.title,
                description = EXCLUDED.description,
                cover_url = COALESCE(NULLIF(EXCLUDED.cover_url, ''), public.hub_videos.cover_url),
                pubdate = EXCLUDED.pubdate,
                duration_seconds = EXCLUDED.duration_seconds,
                tname = EXCLUDED.tname,
                source_url = EXCLUDED.source_url,
                page_count = EXCLUDED.page_count,
                priority = EXCLUDED.priority,
                status = CASE WHEN public.hub_videos.status IN ('cancelled') THEN 'queued'
                              ELSE public.hub_videos.status END,
                skip_reason = NULL, error_code = NULL, error_message = NULL,
                probed_at = now(), updated_at = now()
            RETURNING *
        """, (bvid, data.get("aid"), book_id, channel_id, owner_mid, owner_name,
              meta.clean_text(raw_title, 500), desc, cover, pubdate, total_dur,
              str(data.get("tname") or ""), f"https://www.bilibili.com/video/{bvid}/",
              "manual" if not vrow else vrow["discover_source"], page_count, prio))
        video = dict(cur.fetchone())

        # 分 P
        parts = {}
        for i, p in enumerate(pages, start=1):
            page = int(p.get("page") or i)
            cid = p.get("cid")
            part_title = str(p.get("part") or "").strip()
            dur = int(p.get("duration") or 0)
            parts[page] = {"cid": cid, "part_title": part_title, "duration": dur}
            cur.execute("""
                INSERT INTO public.hub_parts (video_id, bvid, page, cid, part_title, duration_seconds)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (bvid, page) DO UPDATE SET
                    cid = EXCLUDED.cid, part_title = EXCLUDED.part_title,
                    duration_seconds = EXCLUDED.duration_seconds
            """, (video["id"], bvid, page, cid, part_title, dur))

        # 书（五重隔离：source/category/tags/book_id/status）
        note = meta.book_note(owner_name, page_count, total_dur, bvid)
        cur.execute("""
            INSERT INTO public.books
                (book_id, book_name, author, category, total_chapters, book_data, tags, status,
                 book_status, note, source, source_url, external_id, duration_seconds)
            VALUES (%s, %s, %s, %s, 0, '{}'::jsonb, %s::jsonb, '', 'pending', %s, %s, %s, %s, %s)
            ON CONFLICT (book_id) DO UPDATE SET
                book_name = EXCLUDED.book_name,
                author = EXCLUDED.author,
                category = EXCLUDED.category,
                note = EXCLUDED.note,
                duration_seconds = EXCLUDED.duration_seconds,
                source_url = EXCLUDED.source_url,
                updated_at = now()
        """, (book_id, book_name, owner_name, settings.CATEGORY,
              json.dumps(meta.tags_for(owner_mid), ensure_ascii=False), note, settings.SOURCE,
              f"https://www.bilibili.com/video/{bvid}/", bvid, total_dur))

        # 章节（每 P 一个上传单元，未切片 seg_no=1）与任务
        created_jobs: list[int] = []
        for page in sorted(parts):
            info = parts[page]
            cid_str = meta.chapter_id_for(page, 1)
            cname = meta.chapter_name_for(page, page_count, info["part_title"], raw_title, 1, 1)
            cur.execute("""
                INSERT INTO public.audiobook_chapters
                    (book_id, chapter_id, book_name, chapter_name, page, seg_no, duration_seconds,
                     upload_status, hf_status, stage)
                VALUES (%s, %s, %s, %s, %s, 1, %s, 'pending', 'pending', NULL)
                ON CONFLICT (book_id, chapter_id) DO NOTHING
            """, (book_id, cid_str, book_name, cname, page, info["duration"]))
            payload = _job_payload(video, book_name, page, page_count, info["cid"],
                                   info["part_title"], cname, info["duration"], 1, 1)
            jid = _insert_job(cur, video, cid_str, payload, priority=video.get("priority") or prio)
            if jid:
                created_jobs.append(jid)

        agg = books_svc.aggregate_book(cur, book_id)
        vstatus = books_svc.refresh_video_status(cur, book_id)
        books_svc.rebuild_book_data(cur, book_id)

        resp = {
            "reused": False, "book_id": book_id, "bvid": bvid, "video_id": int(video["id"]),
            "status": vstatus, "book_status": agg["book_status"], "page_count": page_count,
            "chapter_count": int(agg["total"]), "jobs_created": len(created_jobs),
            "job_ids": created_jobs, "book_name": book_name, "author": owner_name,
        }
        add_audit(cur, actor, "video_import", "video", bvid, book_id=book_id,
                  detail={"idempotency_key": idempotency_key, "force": bool(force),
                          "page_count": page_count, "jobs_created": len(created_jobs),
                          "response": resp}, ip=ip)
    return resp


def _reuse_existing(video: dict, force: bool, idempotency_key: str | None,
                    actor: str, ip: str | None) -> dict:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("SELECT * FROM public.hub_videos WHERE bvid = %s FOR UPDATE", (video["bvid"],))
        vrow = dict(cur.fetchone())
        return _reuse_existing_in_tx(cur, vrow, force=force, idempotency_key=idempotency_key,
                                     actor=actor, ip=ip)


def _reuse_existing_in_tx(cur, video: dict, force: bool, idempotency_key: str | None,
                          actor: str, ip: str | None) -> dict:
    book_id = video["book_id"]
    bvid = video["bvid"]
    cur.execute("SELECT * FROM public.books WHERE book_id = %s", (book_id,))
    book = cur.fetchone()
    if not book:
        raise ApiError(409, "VIDEO_WITHOUT_BOOK", f"视频 {bvid} 存在但书行缺失，请使用 force=true 重新探测")
    # 仅当章节缺指针且无活跃 job 时补建 job（§5）
    cur.execute("""
        SELECT c.* FROM public.audiobook_chapters c
        WHERE c.book_id = %s
          AND NOT (c.upload_status = 'uploaded' AND c.hf_status = 'uploaded')
          AND NOT EXISTS (
              SELECT 1 FROM public.hub_jobs j
              WHERE j.job_type = 'ingest_chapter' AND j.book_id = c.book_id AND j.chapter_id = c.chapter_id
                AND j.status IN ('queued', 'leased', 'running')
          )
        ORDER BY c.page, c.seg_no, c.chapter_id
    """, (book_id,))
    missing = [dict(r) for r in cur.fetchall()]
    created: list[int] = []
    for c in missing:
        cur.execute("SELECT * FROM public.hub_parts WHERE bvid = %s AND page = %s", (bvid, c["page"]))
        part = cur.fetchone() or {}
        payload = {
            "bvid": bvid, "page": int(c["page"]), "page_count": int(video.get("page_count") or 0),
            "cid": part.get("cid"), "part_title": part.get("part_title") or "",
            "chapter_name": c["chapter_name"], "book_name": c["book_name"],
            "duration": int(c.get("duration_seconds") or 0), "seg_no": int(c["seg_no"]),
            "seg_count": int(part.get("chapter_count") or 1), "book_id": book_id,
        }
        jid = _insert_job(cur, video, c["chapter_id"], payload, priority=video.get("priority") or 100)
        if jid:
            created.append(jid)
    if created:
        books_svc.refresh_video_status(cur, book_id)
    cur.execute("SELECT status FROM public.hub_videos WHERE book_id = %s", (book_id,))
    vstatus = cur.fetchone()["status"]
    total, done = _chapters_done(cur, book_id)
    cur.execute("SELECT book_status FROM public.books WHERE book_id = %s", (book_id,))
    bstatus = cur.fetchone()["book_status"]
    resp = {
        "reused": True, "book_id": book_id, "bvid": bvid, "video_id": int(video["id"]),
        "status": vstatus, "book_status": bstatus, "page_count": int(video.get("page_count") or 0),
        "chapter_count": total, "chapters_done": done, "jobs_created": len(created),
        "job_ids": created, "book_name": book["book_name"], "author": book.get("author"),
    }
    add_audit(cur, actor, "video_import", "video", bvid, book_id=book_id,
              detail={"idempotency_key": idempotency_key, "force": bool(force), "reused": True,
                      "jobs_created": len(created), "response": resp}, ip=ip)
    return resp


# ────────────────────────────── 自动探测入队（调度）──────────────────────────────

def _revert_probing(bvid: str, code: str, message: str) -> None:
    """探测失败：把已认领的 probing 行退回 discovered 并记录错误（VIDEO_NOT_FOUND 已由
    import_video 置为 skipped，不会命中这里的 WHERE status='probing'）。"""
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""
            UPDATE public.hub_videos
            SET status = 'discovered', error_code = %s, error_message = %s, updated_at = now()
            WHERE bvid = %s AND status = 'probing'
        """, (str(code)[:32], str(message)[:400], bvid))


def probe_batch(limit: int | None = None, actor: str = "scheduler", client=None) -> dict:
    """认领一批 discovered 视频 → import_video（view 探测 → books/chapters/hub_jobs）。

    并发安全：先 `UPDATE ... SET status='probing'` 认领（FOR UPDATE SKIP LOCKED），再逐个探测；
    失败退回 discovered 并写 error_code，调度侧按 PROBE_RETRY_BACKOFF_SECONDS 退避（updated_at）。
    只处理所属频道 auto_enqueue=true 且 enabled 的视频；未探测过（probed_at IS NULL）。
    """
    n = max(1, min(int(limit or settings.PROBE_BATCH_SIZE), 50))
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""
            WITH cand AS (
                SELECT v.id
                FROM public.hub_videos v
                LEFT JOIN public.hub_channels ch ON ch.id = v.channel_id
                WHERE v.status = 'discovered'
                  AND v.probed_at IS NULL
                  AND COALESCE(ch.auto_enqueue, true)
                  AND COALESCE(ch.enabled, true)
                  AND (v.error_code IS NULL
                       OR v.updated_at < now() - make_interval(secs => %s))
                ORDER BY v.id ASC
                LIMIT %s
                FOR UPDATE OF v SKIP LOCKED
            )
            UPDATE public.hub_videos v
            SET status = 'probing', error_code = NULL, error_message = NULL, updated_at = now()
            FROM cand WHERE v.id = cand.id
            RETURNING v.bvid
        """, (int(settings.PROBE_RETRY_BACKOFF_SECONDS), n))
        bvids = [r["bvid"] for r in cur.fetchall()]
    if not bvids:
        return {"claimed": 0, "probed": 0, "jobs_created": 0, "items": [], "failed": []}

    c = client or _bili_client()
    items: list[dict] = []
    failed: list[dict] = []
    jobs_created = 0
    for bvid in bvids:
        try:
            resp = import_video(bvid, actor=actor, client=c)
        except ApiError as e:
            failed.append({"bvid": bvid, "code": e.code, "message": str(e.message)[:200]})
            _revert_probing(bvid, e.code, e.message)
            continue
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {str(e)[:200]}"
            failed.append({"bvid": bvid, "code": "PROBE_ERROR", "message": msg})
            _revert_probing(bvid, "PROBE_ERROR", msg)
            continue
        jobs_created += int(resp.get("jobs_created") or 0)
        items.append({"bvid": bvid, "book_id": resp.get("book_id"), "status": resp.get("status"),
                      "page_count": resp.get("page_count"), "jobs_created": int(resp.get("jobs_created") or 0)})
    return {"claimed": len(bvids), "probed": len(items), "jobs_created": jobs_created,
            "items": items, "failed": failed}


def reset_stale_probing() -> int:
    """Hub 崩溃/重启导致长时间卡在 probing 的视频退回 discovered（由看门狗周期调用）。"""
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""
            UPDATE public.hub_videos
            SET status = 'discovered', updated_at = now()
            WHERE status = 'probing' AND updated_at < now() - make_interval(secs => %s)
        """, (int(settings.PROBE_STALE_SECONDS),))
        return int(cur.rowcount)
