"""Worker 注册与鉴权（X-Worker-Key，令牌只存 sha256）。"""
from __future__ import annotations

import hashlib
import secrets

from .. import db, settings
from ..errors import ApiError
from .audit import add_audit


def _hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def register(bootstrap_key: str, display_name: str = "", runtime: str = "local",
             version: str = "", capabilities: dict | None = None, slots: int = 1,
             ip: str | None = None) -> dict:
    if not settings.BOOTSTRAP_KEY or not bootstrap_key or not secrets.compare_digest(
            str(bootstrap_key), str(settings.BOOTSTRAP_KEY)):
        raise ApiError(401, "BAD_BOOTSTRAP_KEY", "引导密钥无效")
    runtime = (runtime or "local").lower()
    prefix = "colab" if runtime == "colab" else "local"
    worker_id = f"{prefix}-{secrets.token_hex(4)}"
    token = secrets.token_hex(24)
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("""
            INSERT INTO public.hub_workers
                (worker_id, display_name, token_hash, runtime, version, capabilities, slots, status, last_seen_at)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, 'online', now())
        """, (worker_id, (display_name or worker_id)[:120], _hash(token), runtime,
              (version or "")[:40], db.jdump(capabilities or {}), max(1, int(slots or 1))))
        add_audit(cur, f"worker:{worker_id}", "worker_register", "worker", worker_id,
                  detail={"runtime": runtime, "version": version, "slots": slots}, ip=ip)
    return {"worker_id": worker_id, "worker_token": token, "lease_seconds": settings.LEASE_SECONDS,
            "heartbeat_seconds": settings.HEARTBEAT_SECONDS, "max_attempts": settings.MAX_ATTEMPTS}


def auth_worker(worker_id: str, key: str) -> dict:
    worker_id = str(worker_id or "").strip()
    key = str(key or "").strip()
    if not worker_id or not key:
        raise ApiError(401, "WORKER_UNAUTHORIZED", "缺少 worker_id 或 X-Worker-Key")
    w = db.fetchone("SELECT worker_id, token_hash, status, slots FROM public.hub_workers WHERE worker_id = %s",
                    (worker_id,))
    if not w or not secrets.compare_digest(str(w["token_hash"]), _hash(key)):
        raise ApiError(401, "WORKER_UNAUTHORIZED", "Worker 凭据无效")
    if w["status"] in ("disabled", "revoked"):
        raise ApiError(401, "WORKER_DISABLED", "Worker 已被禁用")
    return w


def list_workers() -> list[dict]:
    return db.jsonable(db.fetchall("""
        SELECT worker_id, display_name, runtime, version, capabilities, slots, status, total_jobs,
               success_jobs, failed_jobs, last_seen_at, last_job_at, created_at,
               (SELECT COUNT(*) FROM public.hub_jobs j WHERE j.worker_id = w.worker_id
                AND j.status IN ('leased','running')) AS active_jobs
        FROM public.hub_workers w ORDER BY created_at DESC LIMIT 200
    """))


def disable_worker(worker_id: str, actor: str = "admin", revoke: bool = False) -> dict:
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("UPDATE public.hub_workers SET status = %s, updated_at = now() WHERE worker_id = %s RETURNING worker_id",
                    ("revoked" if revoke else "disabled", worker_id))
        r = cur.fetchone()
        if not r:
            raise ApiError(404, "WORKER_NOT_FOUND", f"worker {worker_id} 不存在")
        add_audit(cur, actor, "worker_revoke" if revoke else "worker_disable", "worker", worker_id)
    return {"ok": True, "worker_id": worker_id, "status": "revoked" if revoke else "disabled"}


def enable_worker(worker_id: str, actor: str = "admin") -> dict:
    """重新启用被禁用/吊销的 Worker（原令牌仍有效，下一次心跳/请求即恢复）。"""
    with db.tx() as conn, db.cursor(conn) as cur:
        cur.execute("SELECT status FROM public.hub_workers WHERE worker_id = %s FOR UPDATE", (worker_id,))
        w = cur.fetchone()
        if not w:
            raise ApiError(404, "WORKER_NOT_FOUND", f"worker {worker_id} 不存在")
        if w["status"] in ("disabled", "revoked"):
            cur.execute("UPDATE public.hub_workers SET status = 'offline', updated_at = now() WHERE worker_id = %s",
                        (worker_id,))
            add_audit(cur, actor, "worker_enable", "worker", worker_id)
            return {"ok": True, "worker_id": worker_id, "status": "offline"}
        return {"ok": True, "worker_id": worker_id, "status": w["status"]}
