"""书级聚合、视频状态刷新、book_data 重建（全部在调用方事务内执行）。"""
from __future__ import annotations

import json

from . import meta


def aggregate_book(cur, book_id: str) -> dict:
    """§6.2 聚合 SQL：书级三态 pending/success/failed + total_chapters。"""
    cur.execute("""
        WITH agg AS (
          SELECT COUNT(*) AS total,
                 COUNT(*) FILTER (WHERE upload_status = 'uploaded' AND hf_status = 'uploaded') AS done,
                 COUNT(*) FILTER (WHERE upload_status = 'failed' OR hf_status = 'failed') AS failed,
                 COUNT(*) FILTER (WHERE upload_status <> 'uploaded' OR hf_status <> 'uploaded') AS remaining
          FROM public.audiobook_chapters WHERE book_id = %s
        )
        UPDATE public.books b
        SET book_status = CASE
              WHEN agg.total > 0 AND agg.done = agg.total THEN 'success'
              WHEN agg.failed > 0 AND agg.remaining = agg.failed THEN 'failed'
              ELSE 'pending' END,
            total_chapters = agg.total,
            updated_at = now()
        FROM agg WHERE b.book_id = %s
        RETURNING b.book_status, agg.total, agg.done, agg.failed, agg.remaining
    """, (book_id, book_id))
    r = cur.fetchone()
    return dict(r) if r else {"book_status": None, "total": 0, "done": 0, "failed": 0, "remaining": 0}


def refresh_video_status(cur, book_id: str) -> str | None:
    """由章节聚合 + 任务活跃度推导 hub_videos.status（done/queued/running/partial/failed）。

    单条 UPDATE ... FROM CTE 完成（减少远端库往返）：无视频行时返回 None。
    """
    cur.execute("""
        WITH j AS (
          SELECT COUNT(*) FILTER (WHERE status IN ('queued', 'leased', 'running')) AS active,
                 COUNT(*) FILTER (WHERE status = 'running') AS running,
                 COUNT(*) FILTER (WHERE status IN ('dead', 'failed')) AS dead
          FROM public.hub_jobs
          WHERE job_type = 'ingest_chapter' AND book_id = %s
        ), c AS (
          SELECT COUNT(*) AS total,
                 COUNT(*) FILTER (WHERE upload_status = 'uploaded' AND hf_status = 'uploaded') AS done
          FROM public.audiobook_chapters WHERE book_id = %s
        ), ns AS (
          SELECT CASE
                   WHEN v.status IN ('cancelled', 'skipped') THEN v.status
                   WHEN c.total > 0 AND c.done = c.total THEN 'done'
                   WHEN j.active > 0 THEN CASE WHEN j.running > 0 THEN 'running' ELSE 'queued' END
                   WHEN j.dead > 0 THEN CASE WHEN c.done = 0 THEN 'failed' ELSE 'partial' END
                   WHEN c.done > 0 THEN 'partial'
                   ELSE CASE WHEN v.status = 'probing' THEN 'queued' ELSE v.status END
                 END AS st,
                 c.total AS total
          FROM public.hub_videos v, c, j WHERE v.book_id = %s
        )
        UPDATE public.hub_videos v
        SET status = ns.st,
            chapter_count = ns.total,
            done_at = CASE WHEN ns.st = 'done' THEN COALESCE(v.done_at, now()) ELSE NULL END,
            updated_at = now()
        FROM ns
        WHERE v.book_id = %s
        RETURNING v.status
    """, (book_id, book_id, book_id, book_id))
    r = cur.fetchone()
    return r["status"] if r else None


def rebuild_book_data(cur, book_id: str, df_info: dict | None = None) -> dict:
    cur.execute("SELECT * FROM public.books WHERE book_id = %s", (book_id,))
    book = dict(cur.fetchone())
    cur.execute("SELECT * FROM public.hub_videos WHERE book_id = %s", (book_id,))
    v = cur.fetchone()
    video = dict(v) if v else None
    cur.execute("""
        SELECT * FROM public.audiobook_chapters WHERE book_id = %s
        ORDER BY page ASC, seg_no ASC, chapter_id ASC
    """, (book_id,))
    chapters = [dict(r) for r in cur.fetchall()]
    bd = meta.build_book_data(book, video, chapters, df_info=df_info)
    cur.execute("UPDATE public.books SET book_data = %s::jsonb, updated_at = now() WHERE book_id = %s",
                (json.dumps(bd, ensure_ascii=False, default=str), book_id))
    return bd


def refresh_book(cur, book_id: str) -> dict:
    """回报事务末尾调用：聚合书状态 → 刷新视频状态 → 重建 book_data。"""
    agg = aggregate_book(cur, book_id)
    status = refresh_video_status(cur, book_id)
    rebuild_book_data(cur, book_id)
    return {"book_status": agg["book_status"], "done": int(agg["done"]), "total": int(agg["total"]),
            "failed": int(agg["failed"]), "remaining": int(agg["remaining"]), "video_status": status}
