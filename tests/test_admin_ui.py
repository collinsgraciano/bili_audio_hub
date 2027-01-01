"""管理台（单文件前端 + 配置中心 API）：页面路由、配置读取脱敏、配置写入/校验/热生效/审计、
Worker 重新启用、任务列表筛选。

注意：配置写入测试一律通过 HUB_ENV_FILE 指向 tmp_path，绝不改写项目真实 .env.local；
被热改的 settings 属性 / 环境变量用 monkeypatch 预先登记，用例结束自动恢复。
"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from hub import db, settings
from hub.app import app

ADMIN = {"X-Admin-Key": settings.ADMIN_KEY}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _reg(client, name="ui-w") -> tuple[str, dict]:
    r = client.post("/api/worker/register", json={
        "bootstrap_key": settings.BOOTSTRAP_KEY, "display_name": name, "runtime": "local",
        "version": "test", "capabilities": {"slots": 2}, "slots": 2})
    assert r.status_code == 200, r.text
    d = r.json()
    return d["worker_id"], d


def _guard_cfg(monkeypatch, tmp_path, keys: tuple[str, ...]):
    """把 HUB_ENV_FILE 指向临时文件，并登记将被热改的 settings 属性 / 环境变量以便恢复。"""
    env_file = tmp_path / "env.local"
    monkeypatch.setenv("HUB_ENV_FILE", str(env_file))
    for k in keys:
        monkeypatch.setenv(k, os.environ.get(k, ""))
    from hub.services.config import GROUPS
    for it in (x for g in GROUPS for x in g["items"]):
        attr = it.get("attr")
        if attr and hasattr(settings, attr):
            monkeypatch.setattr(settings, attr, getattr(settings, attr))
    return env_file


# ────────────────────────── 页面 ──────────────────────────

def test_admin_page_served(client):
    for path in ("/", "/admin"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-type"].startswith("text/html")
        assert r.headers.get("cache-control") == "no-store"
        body = r.text
        assert "<title>" in body and "bili_audio_hub" in body
        # 页面是纯静态壳，不含任何密钥明文
        assert settings.ADMIN_KEY not in body
        assert settings.BOOTSTRAP_KEY not in body
        if settings.HF_AUDIO_TOKEN:
            assert settings.HF_AUDIO_TOKEN not in body
    # 未登录可拿到页面（登录在浏览器内做），但 API 必须带密钥
    assert client.get("/api/hub/config").status_code == 401
    assert client.get("/api/hub/config", headers={"X-Admin-Key": "wrong"}).status_code == 401


# ────────────────────────── 配置读取 ──────────────────────────

def test_config_get_redacts_secrets(client):
    r = client.get("/api/hub/config", headers=ADMIN)
    assert r.status_code == 200, r.text
    cfg = r.json()
    assert set(cfg) >= {"env_file", "env_file_exists", "groups", "readonly", "worker_restart_hint"}
    assert [g["id"] for g in cfg["groups"]] == ["hub", "scheduler", "scan", "audio", "tg", "hf", "worker", "security"]
    items = {it["key"]: it for g in cfg["groups"] for it in g["items"]}
    assert "LEASE_SECONDS" in items and items["LEASE_SECONDS"]["value"] == settings.LEASE_SECONDS
    assert items["DF_REQUIRED"]["type"] == "bool" and isinstance(items["DF_REQUIRED"]["value"], bool)
    # 敏感项永不回传明文
    for k in ("HF_AUDIO_TOKEN", "TG_BOT_TOKENS", "BILI_COOKIE", "HUB_WORKER_BOOTSTRAP_KEY"):
        assert items[k]["type"] == "secret"
        assert items[k]["value"] == ""
        assert "is_set" in items[k] and "hint" in items[k]
    txt = str(cfg)
    assert settings.ADMIN_KEY not in txt
    if settings.HF_AUDIO_TOKEN:
        assert settings.HF_AUDIO_TOKEN not in txt
    if settings.TG_BOT_TOKENS:
        for t in settings.TG_BOT_TOKENS.split(","):
            t = t.strip()
            if t:
                assert t not in txt
    if settings.BOOTSTRAP_KEY:
        assert settings.BOOTSTRAP_KEY not in txt
    # 只读项：DSN 密码脱敏
    ro = {x["key"]: x for x in cfg["readonly"]}
    assert ro["HUB_ADMIN_KEY"]["is_set"] is True and "value" not in ro["HUB_ADMIN_KEY"]
    assert "***@" in ro["HUB_DSN"]["value"]
    assert settings.DSN.split("://", 1)[1].split("@", 1)[0] not in txt
    # 未知键不可改（只读项不在白名单）
    assert "HUB_ADMIN_KEY" not in items and "HUB_DSN" not in items


# ────────────────────────── 配置写入 / 热生效 / 审计 ──────────────────────────

def test_config_update_writes_env_hot_applies_and_audits(client, monkeypatch, tmp_path):
    env_file = _guard_cfg(monkeypatch, tmp_path,
                          ("LEASE_SECONDS", "HUB_CATEGORY", "WORKER_SLOTS"))
    env_file.write_text(
        "# 本地测试配置——保留注释\n"
        "LEASE_SECONDS=180\n"
        "HUB_CATEGORY=旧分类\n"
        "OTHER_KEY=keepme\n",
        encoding="utf-8",
    )
    r = client.post("/api/hub/config", headers=ADMIN, json={"values": {
        "LEASE_SECONDS": 240, "HUB_CATEGORY": "新分类", "WORKER_SLOTS": 3}})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True
    assert d["updated"] == ["HUB_CATEGORY", "LEASE_SECONDS", "WORKER_SLOTS"]
    assert d["pending_worker"] == ["LEASE_SECONDS", "WORKER_SLOTS"]
    assert d["env_file"] == str(env_file)
    # 运行时热生效
    assert settings.LEASE_SECONDS == 240 and settings.CATEGORY == "新分类"
    assert os.environ["LEASE_SECONDS"] == "240" and os.environ["WORKER_SLOTS"] == "3"
    # 写回文件：保留注释 / 其他键，就地替换已有键，缺失键追加
    text = env_file.read_text(encoding="utf-8")
    assert "# 本地测试配置——保留注释" in text
    assert "LEASE_SECONDS=240" in text and "LEASE_SECONDS=180" not in text
    assert "HUB_CATEGORY=新分类" in text and "OTHER_KEY=keepme" in text
    assert "# ── 由管理台写入 ──" in text and "WORKER_SLOTS=3" in text
    # 返回的新配置视图已反映改动
    cfg = d["config"]
    items = {it["key"]: it for g in cfg["groups"] for it in g["items"]}
    assert items["LEASE_SECONDS"]["value"] == 240 and items["HUB_CATEGORY"]["value"] == "新分类"
    # PUT 同样可用；无变化时 updated 为空
    r2 = client.put("/api/hub/config", headers=ADMIN, json={"values": {"LEASE_SECONDS": 240}})
    assert r2.status_code == 200 and r2.json()["updated"] == []
    assert r2.json()["message"] == "没有需要保存的改动"
    # 审计只记键名，不记值
    aud = client.get("/api/hub/audit?limit=20", headers=ADMIN).json()["items"]
    ev = [a for a in aud if a["action"] == "config_update"]
    assert len(ev) == 1
    detail = ev[0]["detail"]
    assert detail["keys"] == ["HUB_CATEGORY", "LEASE_SECONDS", "WORKER_SLOTS"]
    assert detail["pending_worker"] == ["LEASE_SECONDS", "WORKER_SLOTS"]
    assert "240" not in str(detail) and "新分类" not in str(detail) and "3" not in str(detail["keys"])
    # 刷新后配置仍来自新文件
    cfg2 = client.get("/api/hub/config", headers=ADMIN).json()
    assert cfg2["env_file_exists"] is True


def test_config_update_validation_errors(client, monkeypatch, tmp_path):
    env_file = _guard_cfg(monkeypatch, tmp_path, ("LEASE_SECONDS", "MAX_ATTEMPTS"))
    env_file.write_text("LEASE_SECONDS=180\n", encoding="utf-8")
    cases = [
        ({"NOPE_KEY": 1}, "BAD_CONFIG"),
        ({"HUB_ADMIN_KEY": "hacked"}, "BAD_CONFIG"),
        ({"LEASE_SECONDS": 5}, "BAD_CONFIG"),          # 低于 min 30
        ({"LEASE_SECONDS": "abc"}, "BAD_CONFIG"),
        ({"LEASE_SECONDS": 99999}, "BAD_CONFIG"),       # 高于 max 3600
        ({"DF_REQUIRED": "maybe"}, "BAD_CONFIG"),
        ({"SCAN_PAGE_DELAY_MIN": -1}, "BAD_CONFIG"),
        ({"HUB_CATEGORY": "a\nb"}, "BAD_CONFIG"),
        ({"TG_BOT_TOKENS": "not-a-token"}, "BAD_CONFIG"),
    ]
    for values, code in cases:
        r = client.post("/api/hub/config", headers=ADMIN, json={"values": values})
        assert r.status_code == 400, (values, r.text)
        assert r.json()["ok"] is False and r.json()["error"]["code"] == code, (values, r.text)
    r = client.post("/api/hub/config", headers=ADMIN, json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"
    # 校验失败不写文件、不改运行时、不写审计
    assert env_file.read_text(encoding="utf-8") == "LEASE_SECONDS=180\n"
    assert settings.LEASE_SECONDS == 180
    aud = client.get("/api/hub/audit", headers=ADMIN).json()["items"]
    assert not [a for a in aud if a["action"] == "config_update"]
    # 批量中有一项非法 → 整批拒绝
    r = client.post("/api/hub/config", headers=ADMIN, json={"values": {"LEASE_SECONDS": 200, "MAX_ATTEMPTS": 0}})
    assert r.status_code == 400 and settings.LEASE_SECONDS == 180
    assert "LEASE_SECONDS=180" in env_file.read_text(encoding="utf-8")


def test_config_secret_blank_keeps_value_and_dash_clears(client, monkeypatch, tmp_path):
    env_file = _guard_cfg(monkeypatch, tmp_path, ("HF_AUDIO_TOKEN", "TG_BOT_TOKENS"))
    env_file.write_text("# secrets\n", encoding="utf-8")
    old_hf = settings.HF_AUDIO_TOKEN
    # 留空 = 不修改
    r = client.post("/api/hub/config", headers=ADMIN, json={"values": {"HF_AUDIO_TOKEN": ""}})
    assert r.status_code == 200 and r.json()["updated"] == []
    assert settings.HF_AUDIO_TOKEN == old_hf
    # 写入新值 → 文件写入明文，但接口只回脱敏视图
    r = client.post("/api/hub/config", headers=ADMIN, json={"values": {"HF_AUDIO_TOKEN": "hf_test_token_abc123"}})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == ["HF_AUDIO_TOKEN"]
    assert settings.HF_AUDIO_TOKEN == "hf_test_token_abc123"
    assert "HF_AUDIO_TOKEN=hf_test_token_abc123" in env_file.read_text(encoding="utf-8")
    assert "hf_test_token_abc123" not in r.text
    items = {it["key"]: it for g in r.json()["config"]["groups"] for it in g["items"]}
    assert items["HF_AUDIO_TOKEN"]["is_set"] is True and items["HF_AUDIO_TOKEN"]["value"] == ""
    assert "已设置" in items["HF_AUDIO_TOKEN"]["hint"]
    # TG token 列表：换行/逗号混排规整为逗号单行
    toks = "123456789:ABCDEFGHIJKLMNOP,987654321:ZYXWVUTSRQPONMLK"
    r = client.post("/api/hub/config", headers=ADMIN, json={"values": {"TG_BOT_TOKENS": toks.replace(",", "\n")}})
    assert r.status_code == 200, r.text
    assert settings.TG_BOT_TOKENS == toks
    items = {it["key"]: it for g in r.json()["config"]["groups"] for it in g["items"]}
    assert items["TG_BOT_TOKENS"]["hint"] == "已设置 2 个 Bot（明文不显示）"
    assert "TG_BOT_TOKENS=" + toks in env_file.read_text(encoding="utf-8")
    # "-" 表示清空
    r = client.post("/api/hub/config", headers=ADMIN, json={"values": {"HF_AUDIO_TOKEN": "-", "TG_BOT_TOKENS": "-"}})
    assert r.status_code == 200 and sorted(r.json()["updated"]) == ["HF_AUDIO_TOKEN", "TG_BOT_TOKENS"]
    assert settings.HF_AUDIO_TOKEN == "" and settings.TG_BOT_TOKENS == ""
    items = {it["key"]: it for g in r.json()["config"]["groups"] for it in g["items"]}
    assert items["HF_AUDIO_TOKEN"]["is_set"] is False and items["HF_AUDIO_TOKEN"]["hint"] == "未设置"
    text = env_file.read_text(encoding="utf-8")
    assert "HF_AUDIO_TOKEN=\n" in text and "TG_BOT_TOKENS=\n" in text
    # 审计不记录任何密钥值
    aud = client.get("/api/hub/audit?limit=50", headers=ADMIN).json()["items"]
    ev = [a for a in aud if a["action"] == "config_update"]
    assert ev and all("hf_test_token_abc123" not in str(a) and "ABCDEFGHIJKLMNOP" not in str(a) for a in ev)


def test_config_bool_and_float_roundtrip(client, monkeypatch, tmp_path):
    env_file = _guard_cfg(monkeypatch, tmp_path, ("DF_REQUIRED", "SCAN_PAGE_DELAY_MIN"))
    env_file.write_text("", encoding="utf-8")
    r = client.post("/api/hub/config", headers=ADMIN, json={"values": {
        "DF_REQUIRED": False, "SCAN_PAGE_DELAY_MIN": "0.5"}})
    assert r.status_code == 200, r.text
    assert settings.DF_REQUIRED is False
    assert settings.SCAN_PAGE_DELAY_MIN == pytest.approx(0.5)
    text = env_file.read_text(encoding="utf-8")
    assert "DF_REQUIRED=false" in text and "SCAN_PAGE_DELAY_MIN=0.5" in text
    r = client.post("/api/hub/config", headers=ADMIN, json={"values": {"DF_REQUIRED": "true"}})
    assert r.status_code == 200 and settings.DF_REQUIRED is True
    assert "DF_REQUIRED=true" in env_file.read_text(encoding="utf-8")


# ────────────────────────── Worker 启用 ──────────────────────────

def test_worker_enable_restores_token(client):
    wid, d = _reg(client, "enable-w")
    key = d["worker_token"]
    assert client.post(f"/api/hub/workers/{wid}/disable", headers=ADMIN).status_code == 200
    r = client.get("/api/worker/config", params={"worker_id": wid}, headers={"X-Worker-Key": key})
    assert r.status_code == 401 and r.json()["error"]["code"] == "WORKER_DISABLED"
    r = client.post(f"/api/hub/workers/{wid}/enable", headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "worker_id": wid, "status": "offline"}
    # 原令牌恢复可用；Worker 列表状态为 offline（等下次心跳变 online）
    r = client.get("/api/worker/config", params={"worker_id": wid}, headers={"X-Worker-Key": key})
    assert r.status_code == 200
    workers = {w["worker_id"]: w for w in client.get("/api/hub/workers", headers=ADMIN).json()["items"]}
    assert workers[wid]["status"] == "offline"
    # 幂等：再次启用不改状态、不再写审计
    r = client.post(f"/api/hub/workers/{wid}/enable", headers=ADMIN)
    assert r.status_code == 200 and r.json()["status"] == "offline"
    aud = client.get("/api/hub/audit?limit=50", headers=ADMIN).json()["items"]
    assert len([a for a in aud if a["action"] == "worker_enable" and a["entity_id"] == wid]) == 1
    # 不存在 → 404
    r = client.post("/api/hub/workers/local-ghost/enable", headers=ADMIN)
    assert r.status_code == 404 and r.json()["error"]["code"] == "WORKER_NOT_FOUND"


# ────────────────────────── 任务列表筛选 ──────────────────────────

def test_list_jobs_filters_by_bvid_and_q(client):
    with db.tx() as conn, db.cursor(conn) as cur:
        rows = [
            ("ingest_chapter", "bili_BV1AAAAAAAAA", "1", "BV1AAAAAAAAA", "queued", "local-aaaa"),
            ("ingest_chapter", "bili_BV1AAAAAAAAA", "2", "BV1AAAAAAAAA", "done", "local-aaaa"),
            ("ingest_chapter", "bili_BV1BBBBBBBBB", "1001", "BV1BBBBBBBBB", "dead", "local-bbbb"),
        ]
        for jt, bid, cid, bvid, st, wid in rows:
            cur.execute("""
                INSERT INTO public.hub_jobs (job_type, book_id, chapter_id, bvid, status, worker_id)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (jt, bid, cid, bvid, st, wid))
    allj = client.get("/api/hub/jobs", headers=ADMIN).json()
    assert allj["total"] == 3 and len(allj["items"]) == 3
    assert [j["job_id"] for j in allj["items"]] == sorted((j["job_id"] for j in allj["items"]), reverse=True)
    assert allj["limit"] == 100 and allj["offset"] == 0
    # bvid 精确过滤
    r = client.get("/api/hub/jobs?bvid=BV1AAAAAAAAA", headers=ADMIN).json()
    assert r["total"] == 2 and all(j["bvid"] == "BV1AAAAAAAAA" for j in r["items"])
    # q 模糊：bvid / book_id / worker_id 子串；chapter_id 精确
    r = client.get("/api/hub/jobs?q=local-b", headers=ADMIN).json()
    assert r["total"] == 1 and r["items"][0]["worker_id"] == "local-bbbb"
    r = client.get("/api/hub/jobs?q=1001", headers=ADMIN).json()
    assert r["total"] == 1 and r["items"][0]["chapter_id"] == "1001"
    r = client.get("/api/hub/jobs?q=BV1AAAAAAAAA", headers=ADMIN).json()
    assert r["total"] == 2
    # 组合 status + bvid + 分页
    r = client.get("/api/hub/jobs?status=queued&bvid=BV1AAAAAAAAA", headers=ADMIN).json()
    assert r["total"] == 1 and r["items"][0]["chapter_id"] == "1"
    r = client.get("/api/hub/jobs?limit=1&offset=1", headers=ADMIN).json()
    assert r["total"] == 3 and len(r["items"]) == 1 and r["offset"] == 1
    r = client.get("/api/hub/jobs?bvid=BV1ZZZZZZZZZ", headers=ADMIN).json()
    assert r["total"] == 0 and r["items"] == []
