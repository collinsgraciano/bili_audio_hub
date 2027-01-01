"""N1 / 认领：单次认领状态流转、8 线程并发认领 200 个任务不重不漏。"""
from __future__ import annotations

import threading
import time

from fakes import FakeViewClient
from hub import db, settings
from hub.services import jobs, probe, workers


def _reg(name: str = "w1", slots: int = 2) -> dict:
    return workers.register(settings.BOOTSTRAP_KEY, display_name=name, runtime="local", slots=slots)


def test_claim_marks_job_and_chapter_processing():
    probe.import_video("BV1CLAIM0001", client=FakeViewClient(pages=2))
    w = _reg()
    got = jobs.claim(w["worker_id"], 1)
    assert len(got) == 1
    j = got[0]
    assert j["attempt"] == 1 and j["max_attempts"] == settings.MAX_ATTEMPTS
    assert j["bvid"] == "BV1CLAIM0001" and j["book_id"] == "bili_BV1CLAIM0001"
    assert j["done"] == {"tg": False, "hf": False} and j["tg"] is None and j["hf"] is None
    assert j["chapter_name"].startswith("P") and j["page_count"] == 2 and j["duration"] > 0
    assert j["cid"] in (9001, 9002)

    row = db.fetchone("SELECT * FROM public.hub_jobs WHERE job_id = %s", (j["job_id"],))
    assert row["status"] == "leased" and row["worker_id"] == w["worker_id"]
    assert row["lease_expires_at"] is not None and row["claimed_at"] is not None
    ch = db.fetchone("SELECT * FROM public.audiobook_chapters WHERE book_id = %s AND chapter_id = %s",
                     (j["book_id"], j["chapter_id"]))
    assert ch["upload_status"] == "processing" and ch["stage"] == "claimed"
    assert ch["worker_id"] == w["worker_id"] and ch["attempt_count"] == 1
    logs = db.fetchall("SELECT * FROM public.hub_job_logs WHERE job_id = %s AND stage = 'claim'", (j["job_id"],))
    assert len(logs) == 1 and "attempt=1/" in logs[0]["message"]
    wk = db.fetchone("SELECT * FROM public.hub_workers WHERE worker_id = %s", (w["worker_id"],))
    assert wk["status"] == "online" and wk["last_job_at"] is not None
    # 视频状态转为 queued/running（有活跃任务）
    v = db.fetchone("SELECT status FROM public.hub_videos WHERE bvid = 'BV1CLAIM0001'")
    assert v["status"] in ("queued", "running")

    # 同一个 worker 再认领只拿到剩下的 1 个；之后队列空
    got2 = jobs.claim(w["worker_id"], 10)
    assert len(got2) == 1 and got2[0]["job_id"] != j["job_id"]
    assert jobs.claim(w["worker_id"], 10) == []


def test_claim_rejects_unknown_or_disabled_worker():
    import pytest

    from hub.errors import ApiError

    probe.import_video("BV1CLAIM0002", client=FakeViewClient(pages=1))
    with pytest.raises(ApiError) as ei:
        jobs.claim("local-nope", 1)
    assert ei.value.status == 401 and ei.value.code == "WORKER_UNKNOWN"
    w = _reg("w-disable")
    workers.disable_worker(w["worker_id"], actor="admin")
    with pytest.raises(ApiError) as ei2:
        jobs.claim(w["worker_id"], 1)
    assert ei2.value.status == 401 and ei2.value.code == "WORKER_DISABLED"


def test_concurrent_claim_no_duplicate_no_overlap(monkeypatch):
    """2 个 Worker × 4 线程并发认领 200 个任务：每个 job 恰好被一人认领，日志无交叉。"""
    # 本测试只验证「认领不重不漏」的并发正确性；高延迟远程库下 200 次串行认领可能超过
    # 默认 180s 租约，导致已认领任务被当作过期任务二次认领。测试期间放大租约，排除过期干扰
    # （租约过期回收的语义由 test_lease_watchdog.py 覆盖）。
    monkeypatch.setattr(settings, "LEASE_SECONDS", 3600)
    n = 200
    probe.import_video("BV1CONC00001", client=FakeViewClient(pages=n))
    wids = [_reg(f"conc-{i}")["worker_id"] for i in range(2)]
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_jobs")["c"] == n

    claimed: dict[int, str] = {}
    overlap: list[int] = []
    errors: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(len(wids) * 4)

    def loop(wid: str):
        try:
            barrier.wait(timeout=30)
            while True:
                got = jobs.claim(wid, 1)
                if not got:
                    return
                with lock:
                    for j in got:
                        if j["job_id"] in claimed:
                            overlap.append(j["job_id"])
                        claimed[j["job_id"]] = wid
        except Exception as e:  # noqa: BLE001
            with lock:
                errors.append(f"{type(e).__name__}: {e}")

    threads = [threading.Thread(target=loop, args=(w,), daemon=True) for w in wids for _ in range(4)]
    for t in threads:
        t.start()
    # 总等待时长上限（不是每个线程各等一遍），避免远程高延迟库下串行耗时累计
    deadline = time.monotonic() + 420
    for t in threads:
        t.join(timeout=max(0.1, deadline - time.monotonic()))
    assert not any(t.is_alive() for t in threads), "并发认领线程超时未结束"
    assert errors == [] and overlap == []
    assert len(claimed) == n
    assert len(set(claimed.values())) == 2, "两个 Worker 都应认领到任务"

    rows = db.fetchall("SELECT job_id, status, worker_id, attempt FROM public.hub_jobs")
    assert len(rows) == n
    assert all(r["status"] == "leased" and r["attempt"] == 1 for r in rows)
    assert {r["job_id"]: r["worker_id"] for r in rows} == claimed

    logs = db.fetchall("SELECT job_id, worker_id, attempt FROM public.hub_job_logs WHERE stage = 'claim'")
    assert len(logs) == n
    assert all(claimed[l["job_id"]] == l["worker_id"] and l["attempt"] == 1 for l in logs)
    # 章节与任务属主一致，无跨 worker 交叉
    joined = db.fetchall("""
        SELECT j.job_id, j.worker_id AS job_worker, c.worker_id AS ch_worker, c.upload_status
        FROM public.hub_jobs j
        JOIN public.audiobook_chapters c ON c.book_id = j.book_id AND c.chapter_id = j.chapter_id
    """)
    assert len(joined) == n
    assert all(x["job_worker"] == x["ch_worker"] == claimed[x["job_id"]] for x in joined)
    assert all(x["upload_status"] == "processing" for x in joined)
