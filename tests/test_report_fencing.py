"""F8 / N2：回报 fencing、指针单调写入、成功 / 不完全 / 重试退避 / 死信、重复回报幂等。"""
from __future__ import annotations

import json

import pytest

from fakes import FakeViewClient
from hub import db, settings
from hub.errors import ApiError
from hub.services import jobs, meta, probe, workers


def _reg(name: str = "rep-w", slots: int = 4) -> str:
    return workers.register(settings.BOOTSTRAP_KEY, display_name=name, runtime="local", slots=slots)["worker_id"]


def _tg():
    return {"file_id": "TG-FILE-1", "file_unique_id": "UNIQ-1", "message_id": 501, "bot_id": 777, "bot_user_id": 888}


def _hf(book_id: str, chapter_id: str):
    url = meta.hf_url(book_id, chapter_id)
    return {"key": meta.hf_key(book_id, chapter_id), "url": url, "size": 4096, "sha256": "cd" * 32}


def _success_payload(book_id: str, chapter_id: str, duration: float = 61.4):
    return {
        "outcome": "success", "tg": _tg(), "hf": _hf(book_id, chapter_id),
        "audio": {"duration": duration, "bitrate": "64k", "df_applied": True, "size": 4096},
        "metrics": {"seconds": 9.9},
    }


def _chapter(book_id: str, chapter_id: str) -> dict:
    return db.fetchone("SELECT * FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                       (book_id, chapter_id))


def test_report_success_writes_pointers_and_finishes_book():
    probe.import_video("BV1REPORT001", client=FakeViewClient(pages=2))
    book_id = "bili_BV1REPORT001"
    w = _reg()
    got = jobs.claim(w, 2)
    j1 = got[0]
    res = jobs.report(j1["job_id"], w, 1, _success_payload(book_id, j1["chapter_id"], duration=61.4))
    assert res["ok"] is True and res["job"]["status"] == "done"
    assert res["book"] == {"book_status": "pending", "done": 1, "total": 2}
    assert res["video_status"] in ("queued", "running")

    ch = _chapter(book_id, j1["chapter_id"])
    assert ch["telegram_file_id"] == "TG-FILE-1" and ch["telegram_message_id"] == 501
    assert ch["telegram_bot_id"] == 777 and ch["telegram_bot_user_id"] == 888
    assert ch["upload_status"] == "uploaded" and ch["uploaded_at"] is not None
    assert ch["hf_url"] == meta.hf_url(book_id, j1["chapter_id"])
    assert ch["hf_status"] == "uploaded" and ch["hf_uploaded_at"] is not None
    assert ch["audio_url"] == ch["hf_url"]
    assert ch["size_bytes"] == 4096 and ch["content_sha256"] == "cd" * 32
    assert ch["duration_seconds"] == 61 and ch["stage"] == "done" and ch["error_message"] is None

    jr = db.fetchone("SELECT * FROM public.hub_jobs WHERE job_id = %s", (j1["job_id"],))
    assert jr["status"] == "done" and jr["finished_at"] is not None and jr["worker_id"] == w
    assert jr["error_code"] is None
    wk = db.fetchone("SELECT success_jobs FROM public.hub_workers WHERE worker_id = %s", (w,))
    assert wk["success_jobs"] == 1
    done_logs = db.fetchall("SELECT * FROM public.hub_job_logs WHERE job_id = %s AND stage = 'done'", (j1["job_id"],))
    assert len(done_logs) == 1
    audit = db.fetchall("SELECT * FROM public.hub_audit_logs WHERE action = 'job_done' AND entity_id = %s",
                        (str(j1["job_id"]),))
    assert len(audit) == 1 and audit[0]["book_id"] == book_id

    # 第二个分 P 只回传 hf.key（URL 由 Hub 按规则补全）→ 全书完成
    j2 = got[1]
    res2 = jobs.report(j2["job_id"], w, 1, {
        "outcome": "success", "tg": _tg(),
        "hf": {"key": meta.hf_key(book_id, j2["chapter_id"]), "size": 2048, "sha256": "ef" * 32},
        "audio": {"duration": 181},
    })
    assert res2["ok"] is True and res2["book"] == {"book_status": "success", "done": 2, "total": 2}
    assert res2["video_status"] == "done"
    ch2 = _chapter(book_id, j2["chapter_id"])
    assert ch2["hf_url"] == meta.hf_url(book_id, j2["chapter_id"]) and ch2["audio_url"] == ch2["hf_url"]

    book = db.fetchone("SELECT * FROM public.books WHERE book_id = %s", (book_id,))
    assert book["book_status"] == "success" and book["total_chapters"] == 2
    video = db.fetchone("SELECT * FROM public.hub_videos WHERE book_id = %s", (book_id,))
    assert video["status"] == "done" and video["done_at"] is not None and video["chapter_count"] == 2
    bd = book["book_data"]
    bd = json.loads(bd) if isinstance(bd, str) else bd
    assert len(bd["chapters_data"]) == 2
    for item in bd["chapters_data"]:
        c = _chapter(book_id, str(item["id"]))
        assert item["mp3Url"] == c["audio_url"] == c["hf_url"]
        assert item["title"] == c["chapter_name"]
    assert bd["bilibili"].get("completed_at")


def test_report_incomplete_success_is_downgraded_to_retryable():
    probe.import_video("BV1REPORT002", client=FakeViewClient(pages=1))
    book_id = "bili_BV1REPORT002"
    w = _reg()
    j = jobs.claim(w, 1)[0]
    # 只带了 hf，没有 tg 指针 → 不允许 mark done
    res = jobs.report(j["job_id"], w, 1, {"outcome": "success", "hf": _hf(book_id, j["chapter_id"])})
    assert res["ok"] is True and res["job"]["status"] == "queued"
    assert res["job"]["error_code"] == "REPORT_INCOMPLETE" and res["job"]["next_run_at_seconds"] == 30
    row = db.fetchone("SELECT * FROM public.hub_jobs WHERE job_id = %s", (j["job_id"],))
    assert row["status"] == "queued" and row["worker_id"] is None
    ch = _chapter(book_id, j["chapter_id"])
    assert ch["upload_status"] == "pending" and ch["stage"] is None
    assert "REPORT_INCOMPLETE" in ch["error_message"]


def test_report_idempotent_replay_same_attempt():
    probe.import_video("BV1REPORT003", client=FakeViewClient(pages=1))
    book_id = "bili_BV1REPORT003"
    w = _reg()
    j = jobs.claim(w, 1)[0]
    p = _success_payload(book_id, j["chapter_id"])
    r1 = jobs.report(j["job_id"], w, 1, p)
    r2 = jobs.report(j["job_id"], w, 1, p)
    assert r2["idempotent_replay"] is True
    assert {k: v for k, v in r2.items() if k != "idempotent_replay"} == r1
    assert db.fetchall("SELECT 1 FROM public.hub_audit_logs WHERE action = 'job_done'") and \
        len(db.fetchall("SELECT 1 FROM public.hub_audit_logs WHERE action = 'job_done'")) == 1
    logs = db.fetchall("SELECT 1 FROM public.hub_job_logs WHERE job_id = %s AND stage = 'done'", (j["job_id"],))
    assert len(logs) == 1
    # 已 done 的任务不会被再次认领
    assert jobs.claim(_reg("rep-w2"), 5) == []


def test_failure_preserves_existing_pointers():
    probe.import_video("BV1REPORT004", client=FakeViewClient(pages=1))
    book_id = "bili_BV1REPORT004"
    w = _reg()
    j = jobs.claim(w, 1)[0]
    claimed_at = db.fetchone("SELECT claimed_at FROM public.hub_jobs WHERE job_id = %s", (j["job_id"],))["claimed_at"]
    # 模拟上一轮已把 TG 传成功（指针已落库），本轮 HF 失败
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""UPDATE public.audiobook_chapters
                       SET telegram_file_id = 'TG-KEEP', telegram_message_id = 9, telegram_bot_id = 1,
                           telegram_bot_user_id = 2, upload_status = 'uploaded', uploaded_at = now(),
                           stage = 'upload_hf'
                       WHERE book_id = %s AND chapter_id = %s""", (book_id, j["chapter_id"]))
    res = jobs.report(j["job_id"], w, 1, {
        "outcome": "retryable",
        "error": {"stage": "upload_hf", "code": "HF_5XX", "message": "upstream 502"},
        "metrics": {"seconds": 3.0},
    })
    assert res["job"]["status"] == "queued" and res["job"]["error_code"] == "HF_5XX"
    ch = _chapter(book_id, j["chapter_id"])
    assert ch["telegram_file_id"] == "TG-KEEP" and ch["upload_status"] == "uploaded"
    assert ch["uploaded_at"] is not None
    assert ch["hf_status"] == "pending" and ch["hf_url"] is None
    assert ch["error_message"] == "HF_5XX: upstream 502"
    row = db.fetchone("SELECT * FROM public.hub_jobs WHERE job_id = %s", (j["job_id"],))
    assert row["worker_id"] is None and row["next_run_at"] > claimed_at


def test_retry_backoff_then_dead_after_max_attempts():
    probe.import_video("BV1REPORT005", client=FakeViewClient(pages=1))
    book_id = "bili_BV1REPORT005"
    w = _reg()
    j = jobs.claim(w, 1)[0]
    jid = j["job_id"]
    assert j["attempt"] == 1
    backoffs = []
    att = 1
    while att < settings.MAX_ATTEMPTS:
        res = jobs.report(jid, w, att, {"outcome": "retryable",
                                        "error": {"stage": "upload_tg", "code": "TG_429", "message": "retry after 5"}})
        assert res["job"]["status"] == "queued"
        backoffs.append(res["job"]["next_run_at_seconds"])
        row = db.fetchone("SELECT attempt, next_run_at, error_stage, error_code FROM public.hub_jobs WHERE job_id = %s",
                          (jid,))
        assert row["attempt"] == att and row["error_code"] == "TG_429" and row["error_stage"] == "upload_tg"
        assert row["next_run_at"] is not None
        # 退避期内不可被认领
        assert jobs.claim(w, 1) == []
        # 拨到到期后重新认领（attempt 递增）
        with db.tx() as conn, db.cursor(conn) as cur:
            cur.execute("UPDATE public.hub_jobs SET next_run_at = now() - interval '1 second' WHERE job_id = %s", (jid,))
        att += 1
        cur_j = jobs.claim(w, 1)[0]
        assert cur_j["attempt"] == att
    assert backoffs == [30, 60, 120]

    # 第 max_attempts 次失败 → dead
    last = cur_j
    assert last["attempt"] == settings.MAX_ATTEMPTS
    res = jobs.report(jid, w, last["attempt"], {
        "outcome": "retryable", "error": {"stage": "upload_tg", "code": "TG_429", "message": "exhausted"}})
    assert res["job"]["status"] == "dead" and res["book"]["book_status"] == "failed"
    assert res["video_status"] == "failed"
    jr = db.fetchone("SELECT * FROM public.hub_jobs WHERE job_id = %s", (jid,))
    assert jr["status"] == "dead" and jr["finished_at"] is not None and jr["worker_id"] is None
    ch = _chapter(book_id, j["chapter_id"])
    assert ch["upload_status"] == "failed" and ch["hf_status"] == "failed" and ch["stage"] == "failed"
    err_logs = db.fetchall("SELECT * FROM public.hub_job_logs WHERE job_id = %s AND level = 'ERROR'", (jid,))
    assert len(err_logs) == 1 and "TG_429" in err_logs[0]["message"]
    aud = db.fetchall("SELECT * FROM public.hub_audit_logs WHERE action = 'job_dead' AND entity_id = %s", (str(jid),))
    assert len(aud) == 1
    wk = db.fetchone("SELECT failed_jobs FROM public.hub_workers WHERE worker_id = %s", (w,))
    assert wk["failed_jobs"] == 1
    # 不再可认领；重排后可回到队列
    assert jobs.claim(_reg("rep-w3"), 5) == []
    rq = jobs.requeue_job(jid)
    assert rq["ok"] is True and rq["book"]["book_status"] == "pending"
    jr2 = db.fetchone("SELECT status, attempt, error_code, error_message, result FROM public.hub_jobs WHERE job_id = %s", (jid,))
    assert jr2["status"] == "queued" and jr2["attempt"] == 0 and jr2["error_code"] is None
    assert jr2["error_message"] is None and (jr2["result"] is None or jr2["result"] in ("null", "{}"))


def test_fatal_failure_goes_dead_immediately():
    probe.import_video("BV1REPORT006", client=FakeViewClient(pages=1))
    w = _reg()
    j = jobs.claim(w, 1)[0]
    res = jobs.report(j["job_id"], w, 1, {
        "outcome": "fatal", "error": {"stage": "upload_hf", "code": "HF_AUTH", "message": "401 invalid token"}})
    assert res["job"]["status"] == "dead" and res["job"]["error_code"] == "HF_AUTH"
    act = [a["action"] for a in db.fetchall("SELECT action FROM public.hub_audit_logs ORDER BY id")]
    assert "job_dead" in act


def test_report_validation_and_fencing_errors():
    probe.import_video("BV1REPORT007", client=FakeViewClient(pages=1))
    w = _reg("rep-v1")
    j = jobs.claim(w, 1)[0]
    with pytest.raises(ApiError) as e1:
        jobs.report(j["job_id"], w, 1, {"outcome": "weird"})
    assert e1.value.status == 400 and e1.value.code == "BAD_OUTCOME"
    with pytest.raises(ApiError) as e2:
        jobs.report(j["job_id"], "local-other", 1, {"outcome": "retryable"})
    assert e2.value.status == 409 and e2.value.code == "LEASE_LOST"
    with pytest.raises(ApiError) as e3:
        jobs.report(j["job_id"], w, 2, {"outcome": "retryable"})
    assert e3.value.status == 409 and e3.value.code == "LEASE_LOST"
    with pytest.raises(ApiError) as e4:
        jobs.report(999999, w, 1, {"outcome": "retryable"})
    assert e4.value.status == 404 and e4.value.code == "JOB_NOT_FOUND"
    # 取消后旧 Worker 不能再回报
    jobs.cancel_job(j["job_id"], actor="admin")
    with pytest.raises(ApiError) as e5:
        jobs.report(j["job_id"], w, 1, _success_payload("bili_BV1REPORT007", j["chapter_id"]))
    assert e5.value.status == 409 and e5.value.code == "LEASE_LOST"
    with pytest.raises(ApiError) as e6:
        jobs.cancel_job(j["job_id"])
    assert e6.value.status == 409 and e6.value.code == "JOB_NOT_CANCELABLE"


def test_log_masks_bot_tokens_and_truncates():
    probe.import_video("BV1REPORT008", client=FakeViewClient(pages=1))
    w = _reg("rep-log")
    j = jobs.claim(w, 1)[0]
    jobs.log(j["job_id"], w, 1, "ERROR", "upload_tg", "POST https://api.telegram.org/bot8588466720:AAF_secretTOKEN/sendAudio failed")
    row = db.fetchone("SELECT message, level FROM public.hub_job_logs WHERE job_id = %s AND stage = 'upload_tg'",
                      (j["job_id"],))
    assert row["level"] == "ERROR"
    assert "AAF_secretTOKEN" not in row["message"] and "bot8588466720:***" in row["message"]
    jobs.log(j["job_id"], w, 1, "INFO", "x", "A" * 2000)
    row2 = db.fetchone("SELECT message FROM public.hub_job_logs WHERE job_id = %s AND stage = 'x'", (j["job_id"],))
    assert len(row2["message"]) == 500
