"""书级聚合 / 视频状态推导 / book_data 重建（PLAN §6.2 / §4.5）。"""
from __future__ import annotations

import json

from fakes import FakeViewClient
from hub import db, settings
from hub.services import books, jobs, meta, probe, workers


def _reg() -> str:
    return workers.register(settings.BOOTSTRAP_KEY, display_name="agg-w", runtime="local", slots=8)["worker_id"]


def _ok(chapter_id: str, book_id: str) -> dict:
    return {
        "outcome": "success",
        "tg": {"file_id": f"TG-{chapter_id}", "message_id": 1, "bot_id": 2, "bot_user_id": 3},
        "hf": {"key": meta.hf_key(book_id, chapter_id), "url": meta.hf_url(book_id, chapter_id),
               "size": 100 + int(chapter_id), "sha256": "aa" * 32},
        "audio": {"duration": 60, "bitrate": "64k", "df_applied": True},
    }


def _state(book_id: str) -> tuple:
    b = db.fetchone("SELECT book_status, total_chapters FROM public.books WHERE book_id = %s", (book_id,))
    v = db.fetchone("SELECT status, chapter_count, done_at FROM public.hub_videos WHERE book_id = %s", (book_id,))
    return b["book_status"], b["total_chapters"], v["status"], v["chapter_count"], v["done_at"]


def test_book_state_machine_through_partial_failed_success():
    probe.import_video("BV1AGGR00001", client=FakeViewClient(pages=4))
    book_id = "bili_BV1AGGR00001"
    w = _reg()
    got = jobs.claim(w, 4)
    assert len(got) == 4
    by_ch = {j["chapter_id"]: j for j in got}

    # 初始：pending / queued，且 total_chapters = 4
    assert _state(book_id) == ("pending", 4, "queued", 4, None)

    # 完成 2 章 → pending / done=2
    for cid in ("1", "1001"):
        r = jobs.report(by_ch[cid]["job_id"], w, 1, _ok(cid, book_id))
        assert r["book"] == {"book_status": "pending", "done": r["book"]["done"], "total": 4}
    b = db.fetchone("SELECT book_status, total_chapters FROM public.books WHERE book_id = %s", (book_id,))
    assert (b["book_status"], b["total_chapters"]) == ("pending", 4)

    # 取消剩余 2 章任务 → 视频 partial（有完成但未全完成），书仍 pending（剩余未失败）
    for cid in ("2001", "3001"):
        jobs.cancel_job(by_ch[cid]["job_id"])
    st = _state(book_id)
    assert st[0] == "pending" and st[2] == "partial" and st[4] is None

    # 让剩余 2 章失败 → 书 failed（failed == remaining）
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""UPDATE public.audiobook_chapters SET upload_status = 'failed'
                       WHERE book_id = %s AND chapter_id IN ('2001', '3001')""", (book_id,))
        agg = books.aggregate_book(cur, book_id)
        assert (agg["total"], agg["done"], agg["failed"], agg["remaining"]) == (4, 2, 2, 2)
        assert agg["book_status"] == "failed"
        assert books.refresh_video_status(cur, book_id) == "partial"
        books.rebuild_book_data(cur, book_id)
    assert db.fetchone("SELECT book_status FROM public.books WHERE book_id = %s", (book_id,))["book_status"] == "failed"

    # 修复：重排两章并完成 → success / done
    for cid in ("2001", "3001"):
        jobs.requeue_job(by_ch[cid]["job_id"])
    w2 = _reg()
    again = jobs.claim(w2, 2)
    assert {j["chapter_id"] for j in again} == {"2001", "3001"}
    for j in again:
        r = jobs.report(j["job_id"], w2, 1, _ok(j["chapter_id"], book_id))
        assert r["ok"] is True
    st = _state(book_id)
    assert st[0] == "success" and st[1] == 4 and st[2] == "done" and st[3] == 4 and st[4] is not None

    # book_data：顺序按 page/seg，mp3Url 全部等于 audio_url，id 为整数
    book = db.fetchone("SELECT book_data FROM public.books WHERE book_id = %s", (book_id,))
    bd = book["book_data"]
    bd = json.loads(bd) if isinstance(bd, str) else bd
    ids = [x["id"] for x in bd["chapters_data"]]
    assert ids == [1, 1001, 2001, 3001]
    for item in bd["chapters_data"]:
        c = db.fetchone("SELECT * FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                        (book_id, str(item["id"])))
        assert item["mp3Url"] == c["audio_url"] == c["hf_url"]
        assert item["mp3Url"].startswith("https://huggingface.co/datasets/PeterllTaylor/tg-aduio/resolve/main/audio/bili_BV1AGGR00001/")
        assert item["title"] == c["chapter_name"]
    assert bd["bilibili"]["bvid"] == "BV1AGGR00001"
    assert bd["bilibili"]["df"]["enabled"] is True


def test_aggregate_empty_book_returns_none():
    with db.tx() as conn, db.cursor(conn) as cur:
        agg = books.aggregate_book(cur, "bili_NOPE")
    assert agg["book_status"] is None and agg["total"] == 0
