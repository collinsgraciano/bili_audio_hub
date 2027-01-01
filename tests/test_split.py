"""F6 预演：确定性切片边界、ffmpeg 切片、split_job 建 seg 章节与任务并直接租给本 Worker。"""
from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from fakes import FakeViewClient
from hub import db
from hub.errors import ApiError
from hub.services import jobs, meta, probe, workers
from hub_worker import audio

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"


def _reg() -> str:
    return workers.register(workers_bootstrap(), display_name="split-w", runtime="local", slots=4)["worker_id"]


def workers_bootstrap() -> str:
    from hub import settings
    return settings.BOOTSTRAP_KEY


def _make_mp3(path: str, seconds: int = 12) -> str:
    subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", "-codec:a", "libmp3lame",
                    "-b:a", "64k", "-ac", "1", path], check=True, timeout=120)
    assert os.path.exists(path) and os.path.getsize(path) > 0
    return path


def test_seg_bounds_deterministic():
    assert audio.seg_bounds(0, 3600) == [(0.0, 0.0)]
    assert audio.seg_bounds(120, 3600) == [(0.0, 120.0)]
    b = audio.seg_bounds(7200, 3600)
    assert b == [(0.0, 3600.0), (3600.0, 7200.0)]
    b = audio.seg_bounds(15000, 3600)
    assert len(b) == 5
    assert b[0] == (0.0, 3600.0) and b[-1] == (14400.0, 15000.0)
    # 相同输入任意次调用结果一致（跨 Worker 可重算）
    assert b == audio.seg_bounds(15000, 3600)


def test_split_mp3_creates_segments(tmp_path):
    src = _make_mp3(str(tmp_path / "src.mp3"), seconds=12)
    segs = audio.split_mp3(src, str(tmp_path / "segs"), total_duration=12, seg_seconds=5,
                           ffmpeg_bin=FFMPEG, bitrate="64k")
    assert [s["seg_no"] for s in segs] == [1, 2, 3]
    assert [(s["start"], s["end"]) for s in segs] == [(0.0, 5.0), (5.0, 10.0), (10.0, 12.0)]
    assert [s["duration"] for s in segs] == [5, 5, 2]
    for s in segs:
        assert os.path.exists(s["path"]) and s["size"] > 0
        info = audio.verify_audio(s["path"], ffprobe_bin=shutil.which("ffprobe") or "ffprobe")
        assert info["video_streams"] == 0 and info["audio_streams"] == 1
        assert 1.0 <= info["duration"] <= s["end"] - s["start"] + 1.0


def test_split_job_creates_seg_chapters_and_leases_them_to_worker():
    probe.import_video("BV1SPLIT0001", client=FakeViewClient(pages=1))
    book_id = "bili_BV1SPLIT0001"
    w = _reg()
    j = jobs.claim(w, 1)[0]
    assert j["chapter_id"] == "1" and j["seg_no"] == 1 and j["seg_count"] == 1

    old_name = j["chapter_name"]
    segs = [
        {"seg_no": 1, "size": 1000, "sha256": "11" * 32, "duration": 3600, "start": 0, "end": 3600},
        {"seg_no": 2, "size": 900, "sha256": "22" * 32, "duration": 3600, "start": 3600, "end": 7200},
        {"seg_no": 3, "size": 500, "sha256": "33" * 32, "duration": 1800, "start": 7200, "end": 9000},
    ]
    res = jobs.split_job(j["job_id"], w, 1, 3, segs)
    assert [c["seg_no"] for c in res["chapters"]] == [1, 2, 3]
    assert [c["chapter_id"] for c in res["chapters"]] == ["1", "2", "3"]
    assert [c["chapter_name"] for c in res["chapters"]] == [
        f"{old_name}（第1段）", f"{old_name}（第2段）", f"{old_name}（第3段）"]
    assert [c["chapter_id"] for c in res["jobs"]] == ["2", "3"]
    for jb in res["jobs"]:
        assert jb["seg_count"] == 3 and jb["seg_no"] in (2, 3)
        assert jb["attempt"] == 1 and jb["chapter_id"] == str(jb["seg_no"])  # page=1 → (1-1)*1000+seg_no

    # 章节表新增 seg 行，段元数据写入
    chs = db.fetchall("SELECT * FROM public.audiobook_chapters WHERE book_id = %s ORDER BY seg_no", (book_id,))
    assert [(c["chapter_id"], c["page"], c["seg_no"]) for c in chs] == [("1", 1, 1), ("2", 1, 2), ("3", 1, 3)]
    assert chs[0]["chapter_name"] == f"{old_name}（第1段）"
    assert (chs[1]["segment_start_seconds"], chs[1]["segment_end_seconds"]) == (3600, 7200)
    assert chs[2]["size_bytes"] == 500 and chs[2]["content_sha256"] == "33" * 32
    # seg1（父任务章节）仍处于 processing；新切出的 seg2/seg3 为 pending
    assert chs[0]["upload_status"] == "processing"
    assert all(c["upload_status"] == "pending" and c["hf_status"] == "pending" for c in chs[1:])

    # 新任务直接 leased 给当前 Worker，父任务仍为 leased/running
    jr = db.fetchall("SELECT job_id, chapter_id, status, worker_id, attempt, payload FROM public.hub_jobs ORDER BY job_id")
    assert len(jr) == 3
    assert all(x["status"] == "leased" and x["worker_id"] == w for x in jr)
    new_jobs = [x for x in jr if x["chapter_id"] != "1"]
    assert {x["chapter_id"] for x in new_jobs} == {"2", "3"}
    pl = new_jobs[0]["payload"]
    pl = __import__("json").loads(pl) if isinstance(pl, str) else pl
    assert pl["seg_count"] == 3 and pl["seg_no"] in (2, 3) and pl["page"] == 1

    part = db.fetchone("SELECT chapter_count FROM public.hub_parts WHERE bvid = 'BV1SPLIT0001' AND page = 1")
    assert part["chapter_count"] == 3
    book = db.fetchone("SELECT total_chapters, book_status FROM public.books WHERE book_id = %s", (book_id,))
    assert (book["total_chapters"], book["book_status"]) == (3, "pending")
    audit = db.fetchall("SELECT action, detail FROM public.hub_audit_logs WHERE action = 'job_split'")
    assert len(audit) == 1
    detail = audit[0]["detail"]
    detail = __import__("json").loads(detail) if isinstance(detail, str) else detail
    assert detail["seg_count"] == 3 and detail["chapters"] == ["1", "2", "3"]

    # 依次完成三段 → 全书 success，book_data 含 3 章
    for c in res["chapters"]:
        cid = c["chapter_id"]
        target = j["job_id"] if cid == "1" else next(x["job_id"] for x in res["jobs"] if x["chapter_id"] == cid)
        r = jobs.report(target, w, 1, {
            "outcome": "success",
            "tg": {"file_id": f"TG-{cid}", "message_id": 1, "bot_id": 2, "bot_user_id": 3},
            "hf": {"key": meta.hf_key(book_id, cid), "url": meta.hf_url(book_id, cid), "size": 100, "sha256": "ab" * 32},
            "audio": {"duration": c["duration"]},
        })
        assert r["ok"] is True
    book = db.fetchone("SELECT book_status, total_chapters, book_data FROM public.books WHERE book_id = %s", (book_id,))
    assert book["book_status"] == "success" and book["total_chapters"] == 3
    bd = book["book_data"]
    bd = __import__("json").loads(bd) if isinstance(bd, str) else bd
    assert [x["id"] for x in bd["chapters_data"]] == [1, 2, 3]
    assert all("（第%d段）" % i in bd["chapters_data"][i - 1]["title"] for i in (1, 2, 3))


def test_split_job_validation_and_fencing():
    probe.import_video("BV1SPLIT0002", client=FakeViewClient(pages=1))
    w = _reg()
    w_other = _reg()
    j = jobs.claim(w, 1)[0]
    with pytest.raises(ApiError) as e1:
        jobs.split_job(j["job_id"], w, 1, 1, [])
    assert e1.value.status == 400 and e1.value.code == "BAD_SPLIT"
    with pytest.raises(ApiError) as e2:
        jobs.split_job(j["job_id"], w, 1, 10, [])
    assert e2.value.status == 400 and e2.value.code == "BAD_SPLIT"
    with pytest.raises(ApiError) as e3:
        jobs.split_job(j["job_id"], w_other, 1, 2, [])
    assert e3.value.status == 409 and e3.value.code == "LEASE_LOST"
    with pytest.raises(ApiError) as e4:
        jobs.split_job(j["job_id"], w, 2, 2, [])
    assert e4.value.status == 409 and e4.value.code == "LEASE_LOST"
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_jobs")["c"] == 1
