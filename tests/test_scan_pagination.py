"""F1：频道添加 + 全量翻页扫描 + 去重 + 规则过滤 + 风控落 blocked。"""
from __future__ import annotations

import pytest

from fakes import FakeSpaceClient
from hub import db
from hub.errors import ApiError
from hub.services import scan


def test_add_channels_parsing_and_dedupe():
    out = scan.add_channels([
        "https://space.bilibili.com/3546891172186632?spm_id_from=333.1007",
        "https://space.bilibili.com/3546891172186632",
        "123456",
    ])
    assert [x["mid"] for x in out] == [3546891172186632, 3546891172186632, 123456]
    assert [x["created"] for x in out] == [True, False, True]
    assert out[0]["channel"]["space_url"] == "https://space.bilibili.com/3546891172186632"
    assert out[0]["channel"]["max_videos"] == 0 and out[0]["channel"]["enabled"] is True
    rows = db.fetchall("SELECT mid FROM public.hub_channels ORDER BY mid")
    assert [r["mid"] for r in rows] == [123456, 3546891172186632]
    audit = db.fetchall("SELECT action, entity_id FROM public.hub_audit_logs WHERE action = 'channel_add' ORDER BY id")
    assert sorted(a["entity_id"] for a in audit) == ["123456", "3546891172186632"]


def test_add_channels_bad_input():
    with pytest.raises(ApiError) as ei:
        scan.add_channels(["https://example.com/not-a-space"])
    assert ei.value.code == "BAD_CHANNEL_URL" and ei.value.status == 400
    with pytest.raises(ApiError) as ei2:
        scan.add_channels(["https://space.bilibili.com/1"], {"nope": 1})
    assert ei2.value.code == "BAD_RULES"


def test_scan_full_then_idempotent_rescan():
    scan.add_channels(["https://space.bilibili.com/777"])
    r1 = scan.scan_channel(777, trigger="manual", client=FakeSpaceClient(total=120))
    assert r1["status"] == "success"
    assert r1["videos_seen"] == 120 and r1["videos_new"] == 120 and r1["videos_skipped"] == 0
    assert r1["channel_total"] == 120 and r1["pages_fetched"] == 3
    n = db.fetchone("SELECT COUNT(*) AS c FROM public.hub_videos WHERE channel_id = "
                    "(SELECT id FROM public.hub_channels WHERE mid = 777)")
    assert n["c"] == 120
    # 封面 // 补全 https:，时长、UP、状态正确
    v = db.fetchone("SELECT * FROM public.hub_videos WHERE bvid = 'BVfake0000001'")
    assert v["cover_url"].startswith("https://i0.hdslb.com/")
    assert v["status"] == "discovered" and v["skip_reason"] is None
    assert v["book_id"] == "bili_BVfake0000001" and v["mid"] == 777
    assert v["owner_name"] == "测试UP" and v["duration_seconds"] == 601
    assert v["discover_source"] == "channel"

    # 重复扫描：新增 0
    r2 = scan.scan_channel(777, trigger="rescan", client=FakeSpaceClient(total=120))
    assert r2["status"] == "success" and r2["videos_seen"] == 120 and r2["videos_new"] == 0
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_videos")["c"] == 120

    runs = db.fetchall("SELECT trigger, status, videos_seen, videos_new, pages_fetched FROM public.hub_scan_runs ORDER BY run_id")
    assert [(x["trigger"], x["status"], x["videos_new"]) for x in runs] == \
        [("manual", "success", 120), ("rescan", "success", 0)]
    ch = db.fetchone("SELECT * FROM public.hub_channels WHERE mid = 777")
    assert ch["last_scan_status"] == "success" and ch["video_total"] == 120 and ch["last_scan_error"] is None
    audit = db.fetchall("SELECT action, detail FROM public.hub_audit_logs WHERE action = 'channel_scan' ORDER BY id")
    assert len(audit) == 2 and audit[0]["detail"]["new"] == 120 and audit[1]["detail"]["new"] == 0


def test_scan_rules_exclude_and_skip():
    scan.add_channels(["https://space.bilibili.com/778"],
                      {"title_exclude": "测试书9", "title_include": "有声书", "min_duration_seconds": 605})
    r = scan.scan_channel(778, client=FakeSpaceClient(total=20))
    assert r["videos_seen"] == 20 and r["videos_new"] == 20
    # 时长 600+i：i<=4 被 TOO_SHORT，标题含“测试书9”被 TITLE_EXCLUDED
    rows = {x["bvid"]: x for x in db.fetchall("SELECT bvid, status, skip_reason FROM public.hub_videos")}
    short = [x for x in rows.values() if x["skip_reason"] == "TOO_SHORT"]
    excluded = [x for x in rows.values() if x["skip_reason"] == "TITLE_EXCLUDED"]
    assert len(short) == 4 and len(excluded) == 1  # 仅“测试书9”标题命中排除正则
    assert all(x["status"] == "skipped" for x in short + excluded)
    assert r["videos_skipped"] == len(short) + len(excluded)


def test_scan_max_videos_cap():
    scan.add_channels(["https://space.bilibili.com/779"], {"max_videos": 7})
    r = scan.scan_channel(779, client=FakeSpaceClient(total=120))
    assert r["status"] == "success" and r["videos_seen"] == 7
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_videos")["c"] == 7


def test_scan_risk_control_blocked():
    scan.add_channels(["https://space.bilibili.com/780"])
    r = scan.scan_channel(780, client=FakeSpaceClient(total=10, fail_code=-352))
    assert r["status"] == "blocked" and r["error_code"] == "BILI_RISK"
    run = db.fetchone("SELECT status, error_code FROM public.hub_scan_runs ORDER BY run_id DESC LIMIT 1")
    assert run["status"] == "blocked" and run["error_code"] == "BILI_RISK"
    ch = db.fetchone("SELECT last_scan_status, last_scan_error FROM public.hub_channels WHERE mid = 780")
    assert ch["last_scan_status"] == "blocked" and "BILI_RISK" in ch["last_scan_error"]
    # 未新增任何视频
    assert db.fetchone("SELECT COUNT(*) AS c FROM public.hub_videos")["c"] == 0


def test_scan_unknown_channel():
    with pytest.raises(ApiError) as ei:
        scan.scan_channel(424242, client=FakeSpaceClient(total=1))
    assert ei.value.status == 404 and ei.value.code == "CHANNEL_NOT_FOUND"


def test_real_client_pagination_logic(monkeypatch):
    """list_space_videos 翻页/去重/max_count 逻辑（stub 掉单页请求，不访问网络）。"""
    import hub_worker.bili_api as ba

    monkeypatch.setattr(ba.time, "sleep", lambda *a, **k: None)
    total = 120
    all_items = [{"bvid": f"BVp{i:05d}", "title": f"t{i}", "duration": 100} for i in range(1, total + 1)]

    class StubClient(ba.BiliClient):
        def __init__(self):
            super().__init__(proxy="")
            self.calls = []

        def space_video_page(self, mid, pn=1, ps=50, order="pubdate"):
            self.calls.append(pn)
            chunk = all_items[(pn - 1) * ps: pn * ps]
            return {"total": total, "ps": ps, "vlist": chunk}

    c = StubClient()
    res = c.list_space_videos(123, page_size=50, delay=(0, 0))
    assert res["pages_fetched"] == 3 and res["total"] == 120 and len(res["videos"]) == 120
    assert c.calls == [1, 2, 3]
    assert len({v["bvid"] for v in res["videos"]}) == 120

    c2 = StubClient()
    res2 = c2.list_space_videos(123, max_count=60, page_size=50, delay=(0, 0))
    assert len(res2["videos"]) == 60 and c2.calls == [1, 2]

    # 去重：第二页混入第一页的 bvid
    class DupClient(StubClient):
        def space_video_page(self, mid, pn=1, ps=50, order="pubdate"):
            chunk = all_items[(pn - 1) * ps: pn * ps]
            if pn == 2:
                chunk = chunk + all_items[:3]
            return {"total": total, "ps": ps, "vlist": chunk}

    res3 = DupClient().list_space_videos(123, page_size=50, delay=(0, 0))
    assert len(res3["videos"]) == 120 and len({v["bvid"] for v in res3["videos"]}) == 120
