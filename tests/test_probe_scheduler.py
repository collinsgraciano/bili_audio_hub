"""自动探测入队调度（PLAN §11.3）：discovered → probe_batch → 建章建任务；失败回退/退避；看门狗复位卡死 probing。

另外覆盖 /api/worker/claim 空队列 204 的响应体回归（204 不得带 body，否则 h11 LocalProtocolError）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fakes import FakeViewClient
from hub import db, settings
from hub.app import app
from hub.services import jobs, probe, scan, workers

ADMIN = {"X-Admin-Key": settings.ADMIN_KEY}


def _bvids(n: int, start: int = 1) -> list[str]:
    # BV + 10 位字母数字（extract_bvid 用 BV[0-9A-Za-z]{10} 精确匹配，不能用 FakeSpaceClient 的超长 BVfake…）
    return [f"BV1Pr{i:07d}" for i in range(start, start + n)]


class _SpaceClient:
    """最小空间列表替身：返回指定 bvid 列表（替代 FakeSpaceClient，其 bvid 长度不合法会被 extract_bvid 截断）。"""

    def __init__(self, bvids: list[str]):
        self.bvids = list(bvids)

    def list_space_videos(self, mid, max_count: int = 0, page_size: int = 50, max_pages: int = 200,
                          delay=(0, 0), log=None) -> dict:
        videos = [{"bvid": b, "aid": 1000 + i, "title": f"有声书《测试书{i}》", "author": "测试UP",
                   "pic": "//i0.hdslb.com/bfs/archive/x.jpg", "pubdate": 1700000000 + i,
                   "duration": 600 + i, "tname": "有声书"} for i, b in enumerate(self.bvids, start=1)]
        return {"total": len(videos), "videos": videos, "pages_fetched": 1}


def _scan(mid: int = 777, n: int = 3, auto_enqueue: bool = True) -> list[str]:
    bvids = _bvids(n, start=mid * 10)  # 每个频道用不同 bvid 段，避免跨用例/跨频道撞唯一键
    scan.add_channels([f"https://space.bilibili.com/{mid}"], rules={"auto_enqueue": auto_enqueue})
    r = scan.scan_channel(mid, trigger="manual", client=_SpaceClient(bvids))
    assert r["status"] == "success" and r["videos_new"] == n
    return bvids


def _videos() -> list[dict]:
    return [dict(r) for r in db.fetchall("SELECT * FROM public.hub_videos ORDER BY id")]


def test_probe_batch_creates_chapters_and_jobs_then_worker_can_claim():
    _scan(mid=777, n=3)
    assert [v["status"] for v in _videos()] == ["discovered"] * 3
    assert db.fetchone("SELECT COUNT(*) AS n FROM public.hub_jobs")["n"] == 0

    res = probe.probe_batch(limit=2, client=FakeViewClient(pages=3))
    assert res["claimed"] == 2 and res["probed"] == 2 and res["failed"] == []
    assert res["jobs_created"] == 6
    assert [i["jobs_created"] for i in res["items"]] == [3, 3]

    vs = _videos()
    assert [v["status"] for v in vs] == ["queued", "queued", "discovered"]
    assert vs[0]["probed_at"] is not None and vs[2]["probed_at"] is None
    assert db.fetchone("SELECT COUNT(*) AS n FROM public.audiobook_chapters")["n"] == 6
    assert db.fetchone("SELECT COUNT(*) AS n FROM public.hub_jobs WHERE status='queued'")["n"] == 6

    # Worker 能立刻认领到探测产生的任务
    wid = workers.register(settings.BOOTSTRAP_KEY, display_name="probe-w", runtime="local", slots=1)["worker_id"]
    claimed = jobs.claim(wid, 5)
    assert len(claimed) == 5 and all("job_id" in j and "chapter_id" in j for j in claimed)

    # 下一批把剩下的 1 个也探测掉
    res2 = probe.probe_batch(limit=2, client=FakeViewClient(pages=2))
    assert res2["claimed"] == 1 and res2["probed"] == 1 and res2["jobs_created"] == 2
    assert [v["status"] for v in _videos()] == ["queued"] * 3
    # 没有可探测的 → 空批
    assert probe.probe_batch(limit=2, client=FakeViewClient(pages=1))["claimed"] == 0


def test_probe_batch_respects_channel_auto_enqueue_and_enabled():
    _scan(mid=778, n=2, auto_enqueue=False)
    assert probe.probe_batch(limit=5, client=FakeViewClient(pages=1))["claimed"] == 0
    # 频道被禁用同样不探测
    _scan(mid=779, n=1, auto_enqueue=True)
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("UPDATE public.hub_channels SET enabled = false WHERE mid = 779")
    assert probe.probe_batch(limit=5, client=FakeViewClient(pages=1))["claimed"] == 0


def test_probe_failure_reverts_to_discovered_and_backs_off():
    _scan(mid=780, n=1)
    res = probe.probe_batch(limit=5, client=FakeViewClient(fail="risk"))
    assert res["claimed"] == 1 and res["probed"] == 0 and res["jobs_created"] == 0
    assert res["failed"] and res["failed"][0]["code"] == "BILI_PROBE_FAILED"
    v = _videos()[0]
    assert v["status"] == "discovered" and v["probed_at"] is None
    assert v["error_code"] == "BILI_PROBE_FAILED" and v["error_message"]
    assert db.fetchone("SELECT COUNT(*) AS n FROM public.hub_jobs")["n"] == 0

    # 退避窗口内不再重试
    assert probe.probe_batch(limit=5, client=FakeViewClient(pages=1))["claimed"] == 0
    # 超过退避后重新认领并成功
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("UPDATE public.hub_videos SET updated_at = now() - interval '1 hour'")
    res2 = probe.probe_batch(limit=5, client=FakeViewClient(pages=2))
    assert res2["claimed"] == 1 and res2["probed"] == 1 and res2["jobs_created"] == 2
    assert _videos()[0]["status"] == "queued"


def test_probe_notfound_marks_video_skipped():
    _scan(mid=781, n=1)
    res = probe.probe_batch(limit=5, client=FakeViewClient(fail="notfound"))
    assert res["claimed"] == 1 and res["probed"] == 0
    assert res["failed"][0]["code"] == "VIDEO_NOT_FOUND"
    v = _videos()[0]
    assert v["status"] == "skipped" and v["skip_reason"] == "VIDEO_NOT_FOUND"
    # skipped 不会再被探测
    assert probe.probe_batch(limit=5, client=FakeViewClient(pages=1))["claimed"] == 0


def test_watchdog_resets_stale_probing():
    b1, b2 = _scan(mid=782, n=2)
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("UPDATE public.hub_videos SET status = 'probing', updated_at = now() - interval '1 hour' "
                    "WHERE bvid = %s", (b1,))
        cur.execute("UPDATE public.hub_videos SET status = 'probing' WHERE bvid = %s", (b2,))
    wd = jobs.watchdog()
    assert wd["reset_probing"] == 1
    vs = {v["bvid"]: v["status"] for v in _videos()}
    assert vs[b1] == "discovered" and vs[b2] == "probing"
    # 卡死的那条重新进入探测
    res = probe.probe_batch(limit=5, client=FakeViewClient(pages=1))
    assert res["claimed"] == 1 and res["probed"] == 1


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def test_api_probe_run_and_empty_claim_204_has_no_body(client, monkeypatch):
    _scan(mid=783, n=2)
    monkeypatch.setattr(probe, "_bili_client", lambda: FakeViewClient(pages=2))
    r = client.post("/api/hub/probe/run", json={"limit": 2}, headers=ADMIN)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["claimed"] == 2 and d["probed"] == 2 and d["jobs_created"] == 4
    assert client.post("/api/hub/probe/run", json={"limit": 2}, headers=ADMIN).json()["claimed"] == 0
    # 无管理员密钥不可触发
    assert client.post("/api/hub/probe/run", json={"limit": 1}).status_code == 401

    # 空队列 claim：204 且响应体必须为空（JSONResponse(content=None) 会发 b"null" 触发 h11 协议错误）
    reg = workers.register(settings.BOOTSTRAP_KEY, display_name="empty-w", runtime="local", slots=1)
    jobs.claim(reg["worker_id"], 20)  # 把已探测产生的任务全部消费掉，制造空队列
    r2 = client.post("/api/worker/claim", json={"worker_id": reg["worker_id"], "limit": 1},
                     headers={"X-Worker-Key": reg["worker_token"]})
    assert r2.status_code == 204 and r2.content == b""
    # 无令牌 401
    assert client.post("/api/worker/claim", json={"worker_id": reg["worker_id"], "limit": 1}).status_code == 401
