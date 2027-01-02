"""pytest 夹具：使用独立测试库（默认 bili_hub_test），通过 HUB_DSN 注入，不触碰线上 bili_hub / 当前项目库。

- 所有测试共享一个独立库；每个用例前 TRUNCATE 除 schema_migrations 外的全部表。
- 环境变量必须在导入 hub.* 之前写入（hub.settings 在导入期读取配置）。
"""
from __future__ import annotations

import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_env() -> None:
    p = ROOT / ".env.local"
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] in "\"'" and v[-1] == v[0]:
            v = v[1:-1]
        os.environ.setdefault(k, v)


def _swap_db(dsn: str, dbname: str) -> str:
    base, sep, _ = dsn.rpartition("/")
    if not sep:
        raise RuntimeError(f"无法解析管理 DSN: {dsn!r}")
    return f"{base}/{dbname}"


_load_env()
TEST_DB = os.environ.get("HUB_TEST_DB", "bili_hub_test")
_ADMIN_DSN = os.environ.get("HUB_PG_ADMIN_DSN", "")
if not _ADMIN_DSN:
    raise RuntimeError("缺少 HUB_PG_ADMIN_DSN（.env.local）：测试需要可建库的管理连接串")

os.environ["HUB_DSN"] = _swap_db(_ADMIN_DSN, TEST_DB)
os.environ.setdefault("HUB_ADMIN_KEY", "local-admin-key-2027")
os.environ["HUB_WORKER_BOOTSTRAP_KEY"] = (os.environ.get("HUB_WORKER_BOOTSTRAP_KEY")
                                          or "local-bootstrap-key-2027")
# 本机工作台会注入 HTTP(S)_PROXY 环境代理；测试只连 127.0.0.1 与测试库，统一关闭环境代理
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(_k, None)
os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"
# 测试里由用例直接调用 jobs.watchdog() 验证回收逻辑；禁用 TestClient lifespan 起的后台看门狗线程
# （默认 15s 周期），避免它与每个用例前的 TRUNCATE 争锁产生偶发 DeadlockDetected。
os.environ["WATCHDOG_INTERVAL_SECONDS"] = "86400"
# 同理禁用 TestClient lifespan 起的自动探测调度线程（默认 30s 周期）；探测逻辑由用例直接调用 probe_batch()
os.environ["PROBE_INTERVAL_SECONDS"] = "86400"


def _ensure_database() -> None:
    import psycopg2

    conn = psycopg2.connect(_ADMIN_DSN)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB,))
            if cur.fetchone() is None:
                owner = os.environ.get("HUB_DB_USER", "hub_app")
                cur.execute(f'CREATE DATABASE "{TEST_DB}" OWNER "{owner}"')
    finally:
        conn.close()


_ensure_database()

from hub import db as hub_db  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _schema():
    hub_db.init_db()
    yield


def _truncate_all() -> None:
    import time

    import psycopg2
    for attempt in range(4):
        try:
            with hub_db.tx() as conn, hub_db.cursor(conn) as cur:
                cur.execute("""
                    SELECT tablename FROM pg_tables
                    WHERE schemaname = 'public' AND tablename <> 'schema_migrations'
                """)
                names = [r["tablename"] for r in cur.fetchall()]
                if names:
                    cur.execute("TRUNCATE " + ", ".join(f"public.{n}" for n in names) + " RESTART IDENTITY CASCADE")
            return
        except psycopg2.errors.DeadlockDetected:
            if attempt == 3:
                raise
            time.sleep(0.5 * (attempt + 1))


@pytest.fixture(autouse=True)
def clean_db(_schema):
    _truncate_all()
    yield
