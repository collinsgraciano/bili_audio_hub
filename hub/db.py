"""数据库访问：连接池、事务、迁移执行器。只连 Hub 自己的库（bili_hub）。"""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import datetime, date, timezone
from decimal import Decimal
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool

from . import settings

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT / "migrations"

_pool: ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()


def get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                if not settings.DSN:
                    raise RuntimeError("HUB_DSN 未配置")
                _pool = ThreadedConnectionPool(
                    settings.DB_POOL_MIN, settings.DB_POOL_MAX,
                    dsn=settings.DSN, connect_timeout=15,
                )
    return _pool


@contextmanager
def tx():
    """一次事务：正常 commit，异常 rollback；连接归还连接池。"""
    pool = get_pool()
    conn = pool.getconn()
    broken = False
    try:
        conn.autocommit = False
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            broken = True
        raise
    finally:
        try:
            pool.putconn(conn, close=broken)
        except Exception:
            pass


@contextmanager
def cursor(conn):
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        yield cur
    finally:
        cur.close()


def fetchall(sql: str, params=None, conn=None) -> list[dict]:
    if conn is not None:
        with cursor(conn) as cur:
            cur.execute(sql, params or ())
            return [dict(r) for r in cur.fetchall()]
    with tx() as c, cursor(c) as cur:
        cur.execute(sql, params or ())
        return [dict(r) for r in cur.fetchall()]


def fetchone(sql: str, params=None, conn=None) -> dict | None:
    if conn is not None:
        with cursor(conn) as cur:
            cur.execute(sql, params or ())
            r = cur.fetchone()
            return dict(r) if r else None
    with tx() as c, cursor(c) as cur:
        cur.execute(sql, params or ())
        r = cur.fetchone()
        return dict(r) if r else None


def jdump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=json_default)


def json_default(o):
    if isinstance(o, datetime):
        if o.tzinfo is None:
            o = o.replace(tzinfo=timezone.utc)
        return o.isoformat()
    if isinstance(o, date):
        return o.isoformat()
    if isinstance(o, Decimal):
        return float(o)
    return str(o)


def jsonable(obj):
    """把 DB 行（datetime/Decimal/memoryview 等）转成可 JSON 序列化的结构。"""
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    if isinstance(obj, datetime):
        if obj.tzinfo is None:
            obj = obj.replace(tzinfo=timezone.utc)
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return f"<{len(bytes(obj))} bytes>"
    return obj


def init_db() -> list[str]:
    """执行 migrations/*.sql（按文件名排序，记录在 public.schema_migrations，幂等）。"""
    applied: list[str] = []
    with tx() as conn, cursor(conn) as cur:
        # 并发启动保护
        cur.execute("SELECT pg_advisory_xact_lock(823542001)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS public.schema_migrations (
                version    text PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        cur.execute("SELECT version FROM public.schema_migrations")
        done = {r["version"] for r in cur.fetchall()}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            ver = path.stem
            if ver in done:
                continue
            sql = path.read_text(encoding="utf-8")
            cur.execute(sql)
            cur.execute("INSERT INTO public.schema_migrations (version) VALUES (%s)", (ver,))
            applied.append(ver)
    return applied


def ping() -> bool:
    try:
        with tx() as conn, cursor(conn) as cur:
            cur.execute("SELECT 1 AS ok")
            return cur.fetchone()["ok"] == 1
    except Exception:
        return False
