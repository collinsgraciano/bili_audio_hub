"""B 站 App 投稿接口回退（Web 空间接口在机房出口返回 HTTP 412 时）。

不访问真实网络：用 monkeypatch 替换 Session.get / time.sleep。
"""
from __future__ import annotations

import hashlib
import urllib.parse

import hub_worker.bili_api as ba
from hub_worker.bili_api import BiliClient


class _Resp:
    def __init__(self, status: int, payload=None, text: str = ""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _app_item(i: int, aid: int, *, ms: int = 750904) -> dict:
    return {
        "bvid": f"BV{i:010d}", "title": f"有声书 {i}", "author": "UP", "tname": "有声书",
        "cover": f"http://i2.hdslb.com/bfs/archive/{i}.jpg", "duration": ms,
        "ctime": 1791379860 + i, "videos": 27, "param": str(aid),
    }


def test_app_item_mapping_fields():
    v = BiliClient._app_item_to_video(_app_item(1, 116728889609720))
    assert v["bvid"] == "BV0000000001"
    assert v["aid"] == 116728889609720
    assert v["title"] == "有声书 1" and v["author"] == "UP" and v["tname"] == "有声书"
    assert v["pic"] == "https://i2.hdslb.com/bfs/archive/1.jpg"      # http 封面规范为 https
    assert v["duration"] == 750                                     # 毫秒 → 秒（scan 直接按秒入库）
    assert v["pubdate"] == 1791379861 and v["length"] == ""
    assert v["videos"] == 27
    # 缺失/异常字段不抛错
    z = BiliClient._app_item_to_video({"bvid": "BV1X", "duration": 0, "param": "bad"})
    assert z["duration"] == 0 and z["aid"] is None and z["pic"] == ""


def test_space_archive_cursor_page_signs_and_passes_aid_cursor(monkeypatch):
    c = BiliClient()
    seen = []

    def fake_get(url, params=None, headers=None, timeout=None, allow_redirects=True):
        seen.append((url, dict(params or {}), dict(headers or {})))
        return _Resp(200, {"code": 0, "data": {
            "count": 50, "has_next": True,
            "item": [_app_item(1, 111), _app_item(2, 222)],
        }})

    monkeypatch.setattr(c.s, "get", fake_get)
    page = c.space_archive_cursor_page(3546891172186632, aid=None, ps=50)  # ps 超过上限被压到 20
    url, params, headers = seen[0]
    assert url == ba.APP_ARCHIVE_CURSOR_URL
    assert params["vmid"] == "3546891172186632" and params["ps"] == "20"
    assert params["order"] == "pubdate" and params["mobi_app"] == "android"
    assert "aid" not in params
    assert params["appkey"] == ba.APP_KEY and params["ts"].isdigit()
    unsigned = {k: v for k, v in params.items() if k != "sign"}
    expect = hashlib.md5(
        (urllib.parse.urlencode(sorted(unsigned.items())) + ba.APP_SECRET).encode("utf-8")
    ).hexdigest()
    assert params["sign"] == expect
    assert "BiliDroid" in headers["User-Agent"]
    assert page["total"] == 50 and page["has_next"] is True
    assert [x["bvid"] for x in page["items"]] == ["BV0000000001", "BV0000000002"]
    assert page["last_aid"] == 222

    c.space_archive_cursor_page(3546891172186632, aid=222)
    assert seen[1][1]["aid"] == "222"       # 游标 = 上一页最后一条的 aid


def test_list_space_videos_falls_back_to_app_when_web_412(monkeypatch):
    monkeypatch.setattr(ba.time, "sleep", lambda *a, **k: None)
    c = BiliClient()
    app_calls = {"n": 0}

    def fake_get(url, params=None, headers=None, timeout=None, allow_redirects=True):
        if "finger/spi" in url:
            return _Resp(200, {"code": 0, "data": {"b_3": "B3", "b_4": "B4"}})
        if "web-interface/nav" in url:
            return _Resp(200, {"code": -101, "data": {"wbi_img": {
                "img_url": "https://x/" + "a" * 32 + ".png", "sub_url": "https://x/" + "b" * 32 + ".png"}}})
        if "space/wbi/arc/search" in url:
            return _Resp(412, None, "<html>412 Precondition Failed</html>")  # 机房出口被风控
        if url == ba.APP_ARCHIVE_CURSOR_URL:
            app_calls["n"] += 1
            assert "aid" not in params
            return _Resp(200, {"code": 0, "data": {
                "count": 25, "has_next": True,
                "item": [_app_item(i, 1000 + i) for i in range(20)]}})
        raise AssertionError(url)

    # 第二页按 aid 游标返回剩余 5 条
    def fake_get_paged(url, params=None, headers=None, timeout=None, allow_redirects=True):
        if url == ba.APP_ARCHIVE_CURSOR_URL and params.get("aid") == "1019":
            app_calls["n"] += 1
            return _Resp(200, {"code": 0, "data": {
                "count": 25, "has_next": False,
                "item": [_app_item(i, 2000 + i) for i in range(20, 25)]}})
        return fake_get(url, params, headers, timeout, allow_redirects)

    monkeypatch.setattr(c.s, "get", fake_get_paged)
    logs: list[str] = []
    res = c.list_space_videos(3546891172186632, delay=(0, 0), log=logs.append)
    assert res["total"] == 25 and res["pages_fetched"] == 2
    assert len(res["videos"]) == 25 and len({v["bvid"] for v in res["videos"]}) == 25
    assert app_calls["n"] == 2
    assert res["videos"][0]["duration"] == 750 and res["videos"][0]["pic"].startswith("https://")
    assert any("回退 App 投稿接口" in s for s in logs)
    assert sum(1 for s in logs if "src=app" in s) == 2


def test_list_space_videos_web_success_does_not_call_app(monkeypatch):
    monkeypatch.setattr(ba.time, "sleep", lambda *a, **k: None)
    c = BiliClient()

    def fake_get(url, params=None, headers=None, timeout=None, allow_redirects=True):
        if "finger/spi" in url:
            return _Resp(200, {"code": 0, "data": {"b_3": "B3", "b_4": "B4"}})
        if "web-interface/nav" in url:
            return _Resp(200, {"code": 0, "data": {"wbi_img": {
                "img_url": "https://x/" + "c" * 32 + ".png", "sub_url": "https://x/" + "d" * 32 + ".png"}}})
        if "space/wbi/arc/search" in url:
            return _Resp(200, {"code": 0, "data": {"page": {"count": 2, "ps": 50}, "list": {"vlist": [
                {"bvid": "BV1AAAAAAAAA", "title": "A", "length": "10:00", "author": "UP", "pic": "//i0/x.jpg"},
                {"bvid": "BV1BBBBBBBBB", "title": "B", "length": "20:00", "author": "UP", "pic": "//i0/y.jpg"},
            ]}}})
        raise AssertionError("不应回退到 App 接口: " + url)

    monkeypatch.setattr(c.s, "get", fake_get)
    res = c.list_space_videos(123, delay=(0, 0))
    assert res["total"] == 2 and res["pages_fetched"] == 1
    assert [v["bvid"] for v in res["videos"]] == ["BV1AAAAAAAAA", "BV1BBBBBBBBB"]
