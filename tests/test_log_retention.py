"""日志保留期清理（看门狗）：hub_job_logs 保留 JOB_LOG_RETENTION_DAYS 天、hub_audit_logs 保留 AUDIT_RETENTION_DAYS 天。

- 只删超过保留期的行，保留期内的行不动；
- 清理最多每小时执行一次（看门狗每 15s 跑一次，不能每次都扫大表）；
- 保留天数 = 0 时不清理；
- 行数多于单批上限时分批删除（多批累加）；
- 配置中心暴露这两个键（默认 7 / 10 天，scope=hub）。
"""
from __future__ import annotations

import pytest

from hub import db, settings
from hub.services import jobs as jobs_svc
from hub.services.config import GROUPS


def _add_job_log(job_id: int, days_ago: int) -> int:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""INSERT INTO public.hub_job_logs (job_id, worker_id, attempt, level, stage, message, created_at)
                       VALUES (%s, 'w-test', 1, 'INFO', 'df', 'retention-test', now() - make_interval(days => %s))
                       RETURNING id""", (job_id, days_ago))
        return cur.fetchone()["id"]


def _add_audit(action: str, days_ago: int) -> int:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""INSERT INTO public.hub_audit_logs (actor, action, created_at)
                       VALUES ('retention-test', %s, now() - make_interval(days => %s)) RETURNING id""",
                    (action, days_ago))
        return cur.fetchone()["id"]


def _job_log_ids() -> set[int]:
    return {r["id"] for r in db.fetchall("SELECT id FROM public.hub_job_logs WHERE message = 'retention-test'")}


def _audit_ids() -> set[int]:
    return {r["id"] for r in db.fetchall("SELECT id FROM public.hub_audit_logs WHERE actor = 'retention-test'")}


@pytest.fixture()
def retention(monkeypatch):
    monkeypatch.setattr(settings, "JOB_LOG_RETENTION_DAYS", 7)
    monkeypatch.setattr(settings, "AUDIT_RETENTION_DAYS", 10)
    monkeypatch.setattr(jobs_svc, "_last_log_purge_at", 0.0)
    return settings


def test_watchdog_purges_only_expired_job_logs_and_audit_logs(retention):
    old_log = _add_job_log(1, 8)      # 超过 7 天 → 删
    keep_log = _add_job_log(2, 6)     # 保留期内 → 留
    old_audit = _add_audit("old", 11)  # 超过 10 天 → 删
    keep_audit = _add_audit("keep", 9)  # 保留期内 → 留

    res = jobs_svc.watchdog()
    assert res["purged_job_logs"] == 1 and res["purged_audit_logs"] == 1
    assert _job_log_ids() == {keep_log}
    assert _audit_ids() == {keep_audit}
    assert old_log not in _job_log_ids() and old_audit not in _audit_ids()


def test_purge_is_throttled_to_hourly(retention, monkeypatch):
    _add_job_log(1, 8)
    _add_audit("old", 11)
    res1 = jobs_svc.watchdog()
    assert res1["purged_job_logs"] == 1 and res1["purged_audit_logs"] == 1

    # 1 小时内再次运行看门狗：不再清理（避免每 15s 扫大表）
    _add_job_log(2, 8)
    _add_audit("old2", 11)
    res2 = jobs_svc.watchdog()
    assert res2["purged_job_logs"] == 0 and res2["purged_audit_logs"] == 0
    assert len(_job_log_ids()) == 1 and len(_audit_ids()) == 1

    # 距上次清理超过 1 小时后恢复清理
    monkeypatch.setattr(jobs_svc, "_last_log_purge_at", 0.0)
    res3 = jobs_svc.watchdog()
    assert res3["purged_job_logs"] == 1 and res3["purged_audit_logs"] == 1
    assert not _job_log_ids() and not _audit_ids()


def test_retention_zero_disables_purge(retention, monkeypatch):
    monkeypatch.setattr(settings, "JOB_LOG_RETENTION_DAYS", 0)
    monkeypatch.setattr(settings, "AUDIT_RETENTION_DAYS", 0)
    keep1 = _add_job_log(1, 365)
    keep2 = _add_audit("old", 3650)
    res = jobs_svc.watchdog()
    assert res["purged_job_logs"] == 0 and res["purged_audit_logs"] == 0
    assert _job_log_ids() == {keep1} and _audit_ids() == {keep2}


def test_purge_handles_more_rows_than_one_batch(retention, monkeypatch):
    monkeypatch.setattr(settings, "AUDIT_RETENTION_DAYS", 0)
    monkeypatch.setattr(jobs_svc, "LOG_PURGE_BATCH", 2)
    ids = {_add_job_log(i, 8) for i in range(1, 6)}  # 5 行，单批 2 行 → 分 3 批删完
    res = jobs_svc.watchdog()
    assert res["purged_job_logs"] == 5
    assert _job_log_ids() == set()


def test_config_center_exposes_retention_items():
    items = {it["key"]: it for g in GROUPS for it in g["items"]}
    j = items["JOB_LOG_RETENTION_DAYS"]
    a = items["AUDIT_RETENTION_DAYS"]
    assert j["attr"] == "JOB_LOG_RETENTION_DAYS" and j["default"] == 7 and j["min"] == 0 and j["scope"] == "hub"
    assert a["attr"] == "AUDIT_RETENTION_DAYS" and a["default"] == 10 and a["min"] == 0 and a["scope"] == "hub"
