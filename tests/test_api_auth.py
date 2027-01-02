"""API 鉴权与基本路由（F8 / N7 的本地部分）：管理密钥、Worker 引导密钥与令牌、禁用即失效。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from hub import settings
from hub.app import app

ADMIN = {"X-Admin-Key": settings.ADMIN_KEY}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _reg(client, name="api-w") -> tuple[str, dict]:
    r = client.post("/api/worker/register", json={
        "bootstrap_key": settings.BOOTSTRAP_KEY, "display_name": name, "runtime": "local",
        "version": "test", "capabilities": {"slots": 2}, "slots": 2})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["worker_id"], d


def test_health_requires_no_auth(client):
    r = client.get("/health")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["db"] is True and "version" in d and "watchdog" in d


def test_admin_routes_require_admin_key(client):
    for path in ("/api/hub/stats", "/api/hub/channels", "/api/hub/videos", "/api/hub/workers",
                 "/api/hub/settings", "/api/hub/audit"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-Admin-Key": "wrong"}).status_code == 401
        r = client.get(path, headers=ADMIN)
        assert r.status_code == 200, (path, r.text)
    body = client.get("/api/hub/stats").json()
    assert body["ok"] is False and body["error"]["code"] == "ADMIN_UNAUTHORIZED"
    r = client.post("/api/hub/channels", json={"urls": ["https://space.bilibili.com/1"]})
    assert r.status_code == 401
    r = client.post("/api/hub/channels", json={"urls": ["https://space.bilibili.com/1"]}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["created"] == 1


def test_worker_register_requires_bootstrap_key(client):
    r = client.post("/api/worker/register", json={"bootstrap_key": "bad", "display_name": "x"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "BAD_BOOTSTRAP_KEY"
    r2 = client.post("/api/worker/register", json={"display_name": "x"})
    assert r2.status_code == 401
    wid, d = _reg(client)
    assert wid.startswith("local-") and len(d["worker_token"]) == 48
    assert d["lease_seconds"] == settings.LEASE_SECONDS and d["heartbeat_seconds"] == settings.HEARTBEAT_SECONDS
    # 注册写入审计
    aud = client.get("/api/hub/audit", headers=ADMIN).json()
    actions = [a["action"] for a in (aud["items"])]
    assert "worker_register" in actions
    # 列表中不返回 token/token_hash
    workers = client.get("/api/hub/workers", headers=ADMIN).json()
    items = workers["items"]
    assert any(w["worker_id"] == wid for w in items)
    assert all("token" not in k and "token_hash" not in k for w in items for k in w)


def test_worker_routes_require_valid_token(client):
    wid, d = _reg(client, "auth-w")
    key = d["worker_token"]
    assert client.get("/api/worker/config", params={"worker_id": wid}).status_code == 401
    assert client.get("/api/worker/config", params={"worker_id": wid},
                      headers={"X-Worker-Key": "nope"}).status_code == 401
    assert client.get("/api/worker/config", params={"worker_id": "local-ghost"},
                      headers={"X-Worker-Key": key}).status_code == 401
    r = client.get("/api/worker/config", params={"worker_id": wid}, headers={"X-Worker-Key": key})
    assert r.status_code == 200
    cfg = r.json()
    assert set(cfg) >= {"tg", "hf", "limits", "lease_seconds", "heartbeat_seconds", "max_attempts"}
    assert cfg["hf"]["repo"] == settings.HF_AUDIO_REPO
    # claim 空队列 -> 204
    r = client.post("/api/worker/claim", json={"worker_id": wid, "limit": 1}, headers={"X-Worker-Key": key})
    assert r.status_code == 204
    # heartbeat / report 无令牌 401
    assert client.post("/api/worker/heartbeat", json={"worker_id": wid, "running": []}).status_code == 401
    assert client.post("/api/worker/jobs/1/report", json={"worker_id": wid, "attempt": 1}).status_code == 401


def test_disabled_worker_token_rejected_immediately(client):
    wid, d = _reg(client, "disable-w")
    key = d["worker_token"]
    assert client.get("/api/worker/config", params={"worker_id": wid}, headers={"X-Worker-Key": key}).status_code == 200
    r = client.post(f"/api/hub/workers/{wid}/disable", headers=ADMIN)
    assert r.status_code == 200
    r2 = client.get("/api/worker/config", params={"worker_id": wid}, headers={"X-Worker-Key": key})
    assert r2.status_code == 401 and r2.json()["error"]["code"] == "WORKER_DISABLED"
    r3 = client.post("/api/worker/heartbeat", json={"worker_id": wid, "running": []},
                     headers={"X-Worker-Key": key})
    assert r3.status_code == 401
    aud = client.get("/api/hub/audit", headers=ADMIN).json()
    actions = [a["action"] for a in (aud["items"])]
    assert "worker_disable" in actions


def test_admin_validation_and_settings_redaction(client):
    r = client.post("/api/hub/videos/import", json={}, headers=ADMIN)
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"
    r = client.post("/api/hub/videos/import", json={"url": "not-a-video"}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["error"]["code"] == "BAD_VIDEO_URL"
    r = client.post("/api/hub/channels", json={"urls": []}, headers=ADMIN)
    assert r.status_code == 400
    s = client.get("/api/hub/settings", headers=ADMIN).json()
    txt = str(s)
    if settings.HF_AUDIO_TOKEN:
        assert settings.HF_AUDIO_TOKEN not in txt
    if settings.TG_BOT_TOKENS:
        assert settings.TG_BOT_TOKENS.split(",")[0].strip() not in txt
    wd = client.post("/api/hub/watchdog/run", headers=ADMIN)
    assert wd.status_code == 200
    d = wd.json()
    assert set(d) >= {"expired_jobs", "offline_workers", "reset_chapters"}
    missing = client.get("/api/hub/videos/BV1NOTEXIST999", headers=ADMIN)
    assert missing.status_code == 404
