"""F2 / N2：提交链接建书建任务、重复提交复用、Idempotency-Key 重放、无效视频。"""
from __future__ import annotations

import json

import pytest

from fakes import FakeViewClient
from hub import db, settings
from hub.errors import ApiError
from hub.services import probe

URL = "https://www.bilibili.com/video/BV1PdEY6SENA/?vd_source=c305387424fe8841a3f77126f7202473"


def test_import_multipart_creates_book_chapters_jobs():
    resp = probe.import_video(URL, client=FakeViewClient(pages=20))
    assert resp["reused"] is False
    assert resp["bvid"] == "BV1PdEY6SENA" and resp["book_id"] == "bili_BV1PdEY6SENA"
    assert resp["page_count"] == 20 and resp["chapter_count"] == 20 and resp["jobs_created"] == 20
    assert resp["status"] == "queued" and resp["book_status"] == "pending"
    assert len(resp["job_ids"]) == 20 and len(set(resp["job_ids"])) == 20

    # 书：五重隔离 + 字段对齐现有项目
    book = db.fetchone("SELECT * FROM public.books WHERE book_id = 'bili_BV1PdEY6SENA'")
    assert book["category"] == settings.CATEGORY == "B站有声书"
    assert json.loads(json.dumps(book["tags"])) == ["bilibili", "up_88888"]
    assert book["source"] == "bilibili" and book["external_id"] == "BV1PdEY6SENA"
    assert book["status"] == "" and book["book_status"] == "pending"
    assert book["total_chapters"] == 20 and book["deleted_at"] is None
    assert book["author"] == "测试UP" and book["book_name"] == "有声书《测试书》"
    assert book["duration_seconds"] == sum(300 + i * 60 for i in range(1, 21))
    assert "·分P:20·" in book["note"]

    # 分 P / 章节 / 任务
    parts = db.fetchall("SELECT page, cid, part_title FROM public.hub_parts WHERE bvid = 'BV1PdEY6SENA' ORDER BY page")
    assert len(parts) == 20 and parts[0]["cid"] == 9001 and parts[19]["page"] == 20
    chapters = db.fetchall("""SELECT chapter_id, chapter_name, page, seg_no, upload_status, hf_status, stage
                              FROM public.audiobook_chapters WHERE book_id = 'bili_BV1PdEY6SENA'
                              ORDER BY page""")
    assert [c["chapter_id"] for c in chapters] == [str((p - 1) * 1000 + 1) for p in range(1, 21)]
    assert chapters[0]["chapter_name"] == "P1 第1集 有声书《测试书》"
    assert chapters[1]["chapter_name"] == "P2 第2集 有声书《测试书》"
    assert all(c["seg_no"] == 1 and c["upload_status"] == "pending" and c["hf_status"] == "pending" for c in chapters)
    jobs = db.fetchall("SELECT job_id, job_type, chapter_id, status, priority, attempt, max_attempts, payload "
                       "FROM public.hub_jobs ORDER BY job_id")
    assert len(jobs) == 20 and all(j["job_type"] == "ingest_chapter" and j["status"] == "queued" for j in jobs)
    assert all(j["attempt"] == 0 and j["max_attempts"] == settings.MAX_ATTEMPTS for j in jobs)
    assert jobs[0]["payload"]["cid"] == 9001 and jobs[0]["payload"]["duration"] == 360
    assert jobs[0]["payload"]["page_count"] == 20 and jobs[0]["payload"]["book_name"] == "有声书《测试书》"

    # book_data 初始结构（chapter id 为整数、mp3Url 为空）
    bd = db.fetchone("SELECT book_data FROM public.books WHERE book_id = 'bili_BV1PdEY6SENA'")["book_data"]
    bd = json.loads(bd) if isinstance(bd, str) else bd
    assert bd["bookId"] == "bili_BV1PdEY6SENA" and len(bd["chapters_data"]) == 20
    assert [x["id"] for x in bd["chapters_data"][:3]] == [1, 1001, 2001]
    assert all(x["mp3Url"] == "" for x in bd["chapters_data"])
    assert bd["bilibili"]["bvid"] == "BV1PdEY6SENA" and bd["bilibili"]["aid"] == 123456


def test_reimport_reused_without_network_or_new_jobs():
    probe.import_video("BV1PdEY6SENA", client=FakeViewClient(pages=3))

    class Boom:
        def view(self, bvid):
            raise AssertionError("已探测视频重复提交不应访问网络")

    r2 = probe.import_video(URL, client=Boom())
    assert r2["reused"] is True and r2["jobs_created"] == 0
    assert r2["book_id"] == "bili_BV1PdEY6SENA" and r2["chapter_count"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.books")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.audiobook_chapters")["c"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_jobs")["c"] == 3


def test_idempotency_key_replay_returns_first_response():
    first = probe.import_video("BV1PDEMOKEY1", idempotency_key="k-001", client=FakeViewClient(pages=2))
    assert first["reused"] is False and first["jobs_created"] == 2

    class Boom:
        def view(self, bvid):
            raise AssertionError("幂等重放不应访问网络")

    again = probe.import_video("BV1PDEMOKEY1", idempotency_key="k-001", client=Boom())
    assert again["reused"] is True and again["replayed"] is True
    assert again["job_ids"] == first["job_ids"] and again["book_id"] == first["book_id"]
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_jobs")["c"] == 2
    audit = db.fetchall("SELECT detail FROM public.hub_audit_logs WHERE action = 'video_import'")
    assert len(audit) == 1
    d = audit[0]["detail"]
    d = json.loads(d) if isinstance(d, str) else d
    assert d["idempotency_key"] == "k-001" and d["response"]["job_ids"] == first["job_ids"]


def test_force_reimport_does_not_duplicate_jobs():
    probe.import_video("BV1FORCE01XY", priority=5, client=FakeViewClient(pages=3))
    r2 = probe.import_video("BV1FORCE01XY", force=True, priority=5, client=FakeViewClient(pages=3))
    assert r2["reused"] is False and r2["jobs_created"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_jobs")["c"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.audiobook_chapters")["c"] == 3
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.books")["c"] == 1
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_parts")["c"] == 3


def test_import_respects_priority():
    probe.import_video("BV1LOWPRIO01", priority=100, client=FakeViewClient(pages=1))
    probe.import_video("BV1HIGHPRIO1", priority=1, client=FakeViewClient(pages=1))
    v = db.fetchone("SELECT priority FROM public.hub_videos WHERE bvid = 'BV1HIGHPRIO1'")
    assert v["priority"] == 1
    jobs = db.fetchall("SELECT priority, bvid FROM public.hub_jobs ORDER BY job_id")
    assert {j["bvid"]: j["priority"] for j in jobs} == {"BV1LOWPRIO01": 100, "BV1HIGHPRIO1": 1}


def test_video_not_found_recorded_and_raised():
    with pytest.raises(ApiError) as ei:
        probe.import_video("BV1NOTEXIST1", client=FakeViewClient(pages=1, fail="notfound"))
    assert ei.value.status == 404 and ei.value.code == "VIDEO_NOT_FOUND"
    v = db.fetchone("SELECT * FROM public.hub_videos WHERE bvid = 'BV1NOTEXIST1'")
    assert v["status"] == "skipped" and v["skip_reason"] == "VIDEO_NOT_FOUND"
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.books")["c"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_jobs")["c"] == 0
    acts = [a["action"] for a in db.fetchall("SELECT action FROM public.hub_audit_logs ORDER BY id")]
    assert "video_import_failed" in acts


def test_probe_network_error_maps_to_502():
    with pytest.raises(ApiError) as ei:
        probe.import_video("BV1RISK00001", client=FakeViewClient(pages=1, fail="risk"))
    assert ei.value.status == 502 and ei.value.code == "BILI_PROBE_FAILED"


def test_video_without_pages_skipped():
    r = probe.import_video("BV1NOPAGES01", client=FakeViewClient(pages=0))
    assert r["reused"] is False and r["status"] == "skipped" and r["skip_reason"] == "NO_PAGES"
    assert r["jobs_created"] == 0
    v = db.fetchone("SELECT status, skip_reason FROM public.hub_videos WHERE bvid = 'BV1NOPAGES01'")
    assert v["status"] == "skipped" and v["skip_reason"] == "NO_PAGES"


def test_bad_url_rejected():
    with pytest.raises(ApiError) as ei:
        probe.import_video("not-a-video")
    assert ei.value.status == 400 and ei.value.code == "BAD_VIDEO_URL"
