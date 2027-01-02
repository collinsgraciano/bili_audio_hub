"""N3 / F8：租约过期、心跳续租、看门狗回收、另一 Worker 接手续跑、旧 Worker 被 fencing 拒绝。"""
from __future__ import annotations

import pytest

from fakes import FakeViewClient
from hub import db, settings
from hub.errors import ApiError
from hub.services import jobs, probe, workers


def _reg(name: str = "w1", slots: int = 2) -> str:
    return workers.register(settings.BOOTSTRAP_KEY, display_name=name, runtime="local", slots=slots)["worker_id"]


def _expire(job_id: int) -> None:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("UPDATE public.hub_jobs SET lease_expires_at = now() - interval '5 seconds' WHERE job_id = %s",
                    (job_id,))


def _make_due(job_id: int) -> None:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("UPDATE public.hub_jobs SET next_run_at = now() - interval '1 second' WHERE job_id = %s", (job_id,))


def test_heartbeat_renews_lease_and_marks_running():
    probe.import_video("BV1LEASE0001", client=FakeViewClient(pages=1))
    w1 = _reg("hb-1")
    j = jobs.claim(w1, 1)[0]
    before = db.fetchone("SELECT lease_expires_at, status FROM public.hub_jobs WHERE job_id = %s", (j["job_id"],))
    res = jobs.heartbeat(w1, [{"job_id": j["job_id"], "attempt": j["attempt"], "stage": "df"}])
    assert res["active_job_ids"] == [j["job_id"]] and res["drain"] is False
    after = db.fetchone("SELECT lease_expires_at, status, heartbeat_at FROM public.hub_jobs WHERE job_id = %s",
                        (j["job_id"],))
    assert after["status"] == "running" and after["lease_expires_at"] >= before["lease_expires_at"]
    ch = db.fetchone("SELECT stage FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                     (j["book_id"], j["chapter_id"]))
    assert ch["stage"] == "df"
    stats = db.fetchone("SELECT success_jobs, failed_jobs, total_jobs, last_seen_at FROM public.hub_workers WHERE worker_id = %s", (w1,))
    assert stats["last_seen_at"] is not None


def test_expired_lease_watchdog_requeues_then_second_worker_resumes():
    probe.import_video("BV1LEASE0002", client=FakeViewClient(pages=1))
    w1, w2 = _reg("lease-old"), _reg("lease-new")
    j = jobs.claim(w1, 1)[0]
    jid = j["job_id"]
    # 心跳时提交错误 attempt 不会续租
    res = jobs.heartbeat(w1, [{"job_id": jid, "attempt": 99}])
    assert res["active_job_ids"] == []

    # 租约过期 → 看门狗回收为 queued 并写日志
    _expire(jid)
    wd = jobs.watchdog()
    assert [x["job_id"] for x in wd["expired_jobs"]] == [jid]
    # 回收之后旧 Worker 的心跳/进度都拿不到续租（fencing）
    assert jobs.heartbeat(w1, [{"job_id": jid, "attempt": 1}])["active_job_ids"] == []
    with pytest.raises(ApiError) as ei:
        jobs.progress(jid, w1, 1, "df", 40, "still working")
    assert ei.value.status == 409 and ei.value.code == "LEASE_LOST"
    row = db.fetchone("SELECT * FROM public.hub_jobs WHERE job_id = %s", (jid,))
    assert row["status"] == "queued" and row["worker_id"] is None and row["attempt"] == 1
    assert row["error_code"] == "LEASE_EXPIRED" and row["next_run_at"] is not None
    warn = db.fetchall("SELECT * FROM public.hub_job_logs WHERE job_id = %s AND stage = 'lease'", (jid,))
    assert len(warn) == 1 and "lease expired -> queued" in warn[0]["message"]

    # 退避期内不可认领；到期后由 w2 接管且 attempt 递增
    assert jobs.claim(w2, 1) == []
    _make_due(jid)
    j2 = jobs.claim(w2, 1)[0]
    assert j2["job_id"] == jid and j2["attempt"] == 2
    assert j2["done"] == {"tg": False, "hf": False}
    # 被重新认领后，上一次回收留下的 error_code / next_run_at 已清空（不再在列表里显示过期错误与「下次」时间）
    row2 = db.fetchone("SELECT status, next_run_at, error_stage, error_code, error_message FROM public.hub_jobs WHERE job_id = %s",
                       (jid,))
    assert row2["status"] == "leased" and row2["error_code"] is None and row2["error_stage"] is None
    assert row2["error_message"] is None

    # 旧 Worker 持旧 attempt 回报 → 409 LEASE_LOST（fencing）
    with pytest.raises(ApiError) as ei2:
        jobs.report(jid, w1, 1, {"outcome": "retryable", "error": {"stage": "upload_tg", "code": "TG_429"},
                                 "tg": {"file_id": "OLD"}, "hf": {"url": "https://old"}})
    assert ei2.value.status == 409 and ei2.value.code == "LEASE_LOST"
    ch = db.fetchone("SELECT * FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                     (j["book_id"], j["chapter_id"]))
    assert ch["telegram_file_id"] is None and ch["hf_url"] is None

    # 新 Worker 回报成功 → 正常完成
    res2 = jobs.report(jid, w2, 2, {
        "outcome": "success",
        "tg": {"file_id": "TG-NEW", "message_id": 11, "bot_id": 22, "bot_user_id": 33},
        "hf": {"key": "audio/x.mp3", "size": 123, "sha256": "ab" * 32},
        "audio": {"duration": 61, "bitrate": "64k", "df_applied": True, "size": 123},
        "metrics": {"seconds": 12.3},
    })
    assert res2["ok"] is True and res2["book"]["book_status"] == "success"
    ch2 = db.fetchone("SELECT * FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                      (j["book_id"], j["chapter_id"]))
    assert ch2["telegram_file_id"] == "TG-NEW" and ch2["hf_status"] == "uploaded"
    assert ch2["attempt_count"] == 2


def test_abandon_releases_lease_immediately_without_burning_attempt():
    """Worker 主动释放租约（drain/中断）：立即回队列、不退避、不消耗尝试次数，旧 Worker 被 fencing。"""
    probe.import_video("BV1LEASE0006", client=FakeViewClient(pages=1))
    w1, w2 = _reg("ab-1"), _reg("ab-2")
    j = jobs.claim(w1, 1)[0]
    jid = j["job_id"]
    assert j["attempt"] == 1
    res = jobs.abandon(jid, w1, 1)
    assert res["ok"] is True
    row = db.fetchone("SELECT * FROM public.hub_jobs WHERE job_id = %s", (jid,))
    assert row["status"] == "queued" and row["worker_id"] is None
    assert row["lease_expires_at"] is None and row["heartbeat_at"] is None
    assert row["attempt"] == 0, "主动释放不消耗尝试次数"
    ch = db.fetchone("SELECT upload_status, stage, worker_id FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                     (j["book_id"], j["chapter_id"]))
    assert ch["upload_status"] == "pending" and ch["stage"] is None and ch["worker_id"] is None
    # 旧 Worker 已被 fencing
    with pytest.raises(ApiError) as ei:
        jobs.progress(jid, w1, 1, "df", 50)
    assert ei.value.status == 409 and ei.value.code == "LEASE_LOST"
    # 另一个 Worker 立刻可领（无需等退避），attempt 仍是 1
    j2 = jobs.claim(w2, 1)[0]
    assert j2["job_id"] == jid and j2["attempt"] == 1
    logs = db.fetchall("SELECT * FROM public.hub_job_logs WHERE job_id = %s AND stage = 'abandon'", (jid,))
    assert len(logs) == 1 and "released lease" in logs[0]["message"]


def test_watchdog_dead_after_max_attempts():
    probe.import_video("BV1LEASE0003", client=FakeViewClient(pages=1))
    w1 = _reg("dead-1")
    j = jobs.claim(w1, 1)[0]
    jid = j["job_id"]
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""UPDATE public.hub_jobs SET attempt = max_attempts, status = 'running',
                       lease_expires_at = now() - interval '5 seconds' WHERE job_id = %s""", (jid,))
    wd = jobs.watchdog()
    assert [x["status"] for x in wd["expired_jobs"] if x["job_id"] == jid] == ["dead"]
    row = db.fetchone("SELECT * FROM public.hub_jobs WHERE job_id = %s", (jid,))
    assert row["status"] == "dead" and row["finished_at"] is not None and row["worker_id"] is None
    ch = db.fetchone("SELECT upload_status, hf_status, stage FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                     (j["book_id"], j["chapter_id"]))
    assert ch["upload_status"] == "failed" and ch["hf_status"] == "failed" and ch["stage"] == "failed"
    book = db.fetchone("SELECT book_status FROM public.books WHERE book_id = %s", (j["book_id"],))
    video = db.fetchone("SELECT status FROM public.hub_videos WHERE book_id = %s", (j["book_id"],))
    assert book["book_status"] == "failed" and video["status"] == "failed"
    # 已死的任务不会再被认领
    assert jobs.claim(_reg("dead-2"), 5) == []
    # 管理端重排后重新可认领（attempt 归零）
    rq = jobs.requeue_job(jid, actor="admin")
    assert rq["ok"] is True
    j2 = jobs.claim(_reg("dead-3"), 1)[0]
    assert j2["job_id"] == jid and j2["attempt"] == 1


def test_watchdog_marks_offline_worker_and_resets_orphan_chapters():
    probe.import_video("BV1LEASE0004", client=FakeViewClient(pages=2))
    w1 = _reg("offline-1")
    got = jobs.claim(w1, 2)
    jid = got[0]["job_id"]
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""UPDATE public.hub_workers SET last_seen_at = now() - make_interval(secs => %s)
                       WHERE worker_id = %s""", (settings.WORKER_OFFLINE_SECONDS + 30, w1))
        # 人为制造：章节为 processing 但任务不是活跃态（孤立章节）
        cur.execute("""UPDATE public.hub_jobs SET status = 'cancelled', lease_expires_at = NULL
                       WHERE job_id = %s""", (got[1]["job_id"],))
    wd = jobs.watchdog()
    assert wd["offline_workers"] == 1 and wd["reset_chapters"] >= 1
    wk = db.fetchone("SELECT status FROM public.hub_workers WHERE worker_id = %s", (w1,))
    assert wk["status"] == "offline"
    # 孤立章节回到 pending 且清空 worker 绑定
    ch = db.fetchone("SELECT upload_status, worker_id, stage FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                     (got[1]["book_id"], got[1]["chapter_id"]))
    assert ch["upload_status"] == "pending" and ch["worker_id"] is None and ch["stage"] is None
    # 仍持有有效租约的章节不受影响
    ch0 = db.fetchone("SELECT upload_status, worker_id FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                      (got[0]["book_id"], got[0]["chapter_id"]))
    assert ch0["upload_status"] == "processing" and ch0["worker_id"] == w1
    assert jid == got[0]["job_id"]


def test_watchdog_purges_workers_offline_over_retention():
    """离线超过 WORKER_PURGE_AFTER_SECONDS（默认 1 小时）的 Worker 自动从列表删除；
    未超时的离线 Worker、在线 Worker、被禁用/吊销的 Worker、仍持有活跃租约的 Worker 保留。"""
    old_offline = _reg("purge-old-offline")      # 离线且超时 → 应删除
    fresh_offline = _reg("purge-fresh-offline")  # 离线但未超时 → 保留
    online = _reg("purge-online")                # 在线（心跳新鲜）→ 保留
    disabled = _reg("purge-disabled")            # 被禁用（即使很久没心跳）→ 保留
    busy = _reg("purge-busy")                    # 状态人为置 offline 但持有活跃租约 → 保留
    keep = settings.WORKER_PURGE_AFTER_SECONDS

    # 让 busy 持有一条有效租约（先有可认领任务）
    probe.import_video("BV1LEASE0005", client=FakeViewClient(pages=1))
    claimed = jobs.claim(busy, 1)
    assert claimed, "busy worker 应认领到任务"
    workers.disable_worker(disabled, actor="admin")

    with db.tx() as conn, db.cursor(conn) as cur:
        old = keep + 60
        cur.execute("UPDATE public.hub_workers SET last_seen_at = now() - make_interval(secs => %s) WHERE worker_id = %s",
                    (old, old_offline))
        cur.execute("UPDATE public.hub_workers SET last_seen_at = now() - make_interval(secs => %s) WHERE worker_id = %s",
                    (old, disabled))
        cur.execute("UPDATE public.hub_workers SET last_seen_at = now() - make_interval(secs => %s) WHERE worker_id = %s",
                    (old, busy))
        # fresh_offline：离线但只过去 10 分钟
        cur.execute("UPDATE public.hub_workers SET status = 'offline', last_seen_at = now() - interval '600 seconds' WHERE worker_id = %s",
                    (fresh_offline,))

    wd = jobs.watchdog()
    assert old_offline in wd["purged_workers"]
    rows = {r["worker_id"]: r["status"] for r in db.fetchall("SELECT worker_id, status FROM public.hub_workers")}
    assert old_offline not in rows
    assert rows.get(fresh_offline) == "offline"
    assert rows.get(online) == "online"
    assert rows.get(disabled) == "disabled"
    assert rows.get(busy) == "offline"
    # 审计记录
    aud = db.fetchall("SELECT * FROM public.hub_audit_logs WHERE action = 'worker_autopurge'")
    assert len(aud) == 1 and old_offline in (aud[0]["detail"] or {}).get("worker_ids", [])

    # 阈值设为 0 = 关闭自动删除
    settings.WORKER_PURGE_AFTER_SECONDS = 0
    try:
        with db.tx() as conn, db.cursor(conn) as cur:
            cur.execute("UPDATE public.hub_workers SET last_seen_at = now() - interval '9999 seconds' WHERE worker_id = %s",
                        (fresh_offline,))
        wd2 = jobs.watchdog()
        assert wd2["purged_workers"] == []
        assert db.fetchone("SELECT worker_id FROM public.hub_workers WHERE worker_id = %s", (fresh_offline,))
    finally:
        settings.WORKER_PURGE_AFTER_SECONDS = keep
