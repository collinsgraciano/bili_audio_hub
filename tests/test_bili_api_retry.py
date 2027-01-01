"""BiliClient 在机房/ VPS 出口 IP 上的 412 兼容：请求前取匿名指纹、412 时强制刷新指纹重试一次。

不访问真实网络：用 monkeypatch 替换 Session.get。
"""
from __future__ import annotations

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


def test_view_ensures_fingerprint_before_request(monkeypatch):
    c = BiliClient()
    seen = {"spi": 0, "view_cookie": None}

    def fake_get(url, params=None, headers=None, timeout=None, allow_redirects=True):
        if "finger/spi" in url:
            seen["spi"] += 1
            return _Resp(200, {"code": 0, "data": {"b_3": "B3TEST", "b_4": "B4TEST"}})
        if "web-interface/view" in url:
            seen["view_cookie"] = c.s.cookies.get("buvid3")
            return _Resp(200, {"code": 0, "data": {"bvid": "BV1TEST", "title": "t"}})
        raise AssertionError(url)

    monkeypatch.setattr(c.s, "get", fake_get)
    data = c.view("BV1TEST")
    assert data["bvid"] == "BV1TEST"
    assert seen["spi"] == 1
    assert seen["view_cookie"] == "B3TEST"  # view 请求已带上 buvid3


def test_get_retries_once_on_412_with_forced_fingerprint(monkeypatch):
    c = BiliClient()
    state = {"spi": 0, "target": 0}

    def fake_get(url, params=None, headers=None, timeout=None, allow_redirects=True):
        if "finger/spi" in url:
            state["spi"] += 1
            return _Resp(200, {"code": 0, "data": {"b_3": f"B3-{state['spi']}", "b_4": "B4"}})
        state["target"] += 1
        if state["target"] == 1:
            return _Resp(412, None, "<html>412</html>")
        return _Resp(200, {"code": 0, "data": {"ok": True}})

    monkeypatch.setattr(c.s, "get", fake_get)
    r = c._get("https://api.bilibili.com/x/player/playurl", params={"bvid": "BV1TEST"})
    assert r.status_code == 200 and r.json()["code"] == 0
    assert state["target"] == 2       # 412 后重试一次
    assert state["spi"] == 1          # 重试前强制刷新了一次指纹
    assert c.s.cookies.get("buvid3") == "B3-1"
