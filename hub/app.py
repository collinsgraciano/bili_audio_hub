"""Hub FastAPI 应用：管理端 /api/hub/*（X-Admin-Key）+ Worker /api/worker/*（X-Worker-Key）。"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Body, Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse

from . import __version__, db, settings
from .errors import ApiError
from .services import admin as admin_svc
from .services import config as config_svc
from .services import jobs as jobs_svc
from .services import probe as probe_svc
from .services import scan as scan_svc
from .services import workers as workers_svc
from .services.audit import add_audit

WEB_DIR = Path(__file__).resolve().parent / "web"

log = logging.getLogger("hub")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

_watchdog_state = {"last_run_at": None, "last_result": None, "runs": 0, "errors": 0}
_probe_state = {"last_run_at": None, "last_result": None, "runs": 0, "errors": 0}
_watchdog_stop = threading.Event()


def _watchdog_loop():
    # 启动后先等一个周期，避免与迁移/首次请求竞争
    while not _watchdog_stop.wait(settings.WATCHDOG_INTERVAL_SECONDS):
        try:
            res = jobs_svc.watchdog()
            _watchdog_state.update(last_run_at=time.time(), last_result=res, runs=_watchdog_state["runs"] + 1)
            if (res.get("expired_jobs") or res.get("offline_workers") or res.get("purged_workers")
                    or res.get("reset_probing") or res.get("purged_job_logs") or res.get("purged_audit_logs")):
                log.info("watchdog: %s", {k: (len(v) if isinstance(v, list) else v) for k, v in res.items()})
        except Exception as e:  # noqa: BLE001
            _watchdog_state["errors"] += 1
            log.warning("watchdog error: %s", e)


def _probe_summary(res: dict) -> dict:
    return {k: v for k, v in res.items() if k != "items"}


def _probe_loop():
    """自动探测入队：每 PROBE_INTERVAL_SECONDS 认领一批 discovered 视频 → 建章 + 建任务。"""
    while not _watchdog_stop.wait(settings.PROBE_INTERVAL_SECONDS):
        if not settings.PROBE_ENABLED:
            continue
        try:
            res = probe_svc.probe_batch(actor="scheduler")
            _probe_state.update(last_run_at=time.time(), last_result=_probe_summary(res),
                                runs=_probe_state["runs"] + 1)
            if res.get("claimed"):
                log.info("probe: claimed=%s probed=%s jobs_created=%s failed=%s",
                         res["claimed"], res["probed"], res["jobs_created"], len(res["failed"]))
        except Exception as e:  # noqa: BLE001
            _probe_state["errors"] += 1
            log.warning("probe error: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    applied = db.init_db()
    log.info("db ready, migrations applied: %s", applied or "(none)")
    _watchdog_stop.clear()
    t = threading.Thread(target=_watchdog_loop, name="hub-watchdog", daemon=True)
    t.start()
    if settings.PROBE_ENABLED:
        tp = threading.Thread(target=_probe_loop, name="hub-probe", daemon=True)
        tp.start()
    try:
        yield
    finally:
        _watchdog_stop.set()


app = FastAPI(title="bili_audio_hub", version=__version__, lifespan=lifespan)


@app.exception_handler(ApiError)
async def _api_error_handler(request: Request, exc: ApiError):
    body = {"ok": False, "error": {"code": exc.code, "message": exc.message, **exc.extra}}
    return JSONResponse(status_code=exc.status, content=db.jsonable(body))


@app.exception_handler(Exception)
async def _unhandled_handler(request: Request, exc: Exception):
    log.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"ok": False, "error": {"code": "INTERNAL", "message": f"{type(exc).__name__}: {str(exc)[:300]}"}})


def require_admin(x_admin_key: str = Header(default="")):
    if not settings.ADMIN_KEY or not secrets.compare_digest(str(x_admin_key or ""), settings.ADMIN_KEY):
        raise ApiError(401, "ADMIN_UNAUTHORIZED", "管理密钥无效（需要 X-Admin-Key）")
    return True


@app.get("/health")
def health():
    ok = db.ping()
    return JSONResponse(status_code=200 if ok else 503, content={"ok": ok, "db": ok, "version": __version__,
                                                                  "watchdog": _watchdog_state,
                                                                  "probe": _probe_state,
                                                                  "ts": time.time()})


@app.get("/", include_in_schema=False)
@app.get("/admin", include_in_schema=False)
def admin_page():
    """管理台（单文件前端；数据接口均需 X-Admin-Key，页面本身不含任何敏感数据）。"""
    return FileResponse(WEB_DIR / "admin.html", media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})


# ══════════════════════════════ Worker API ══════════════════════════════

worker = APIRouter(prefix="/api/worker")


@worker.post("/register")
def w_register(request: Request, body: dict = Body(...)):
    return db.jsonable(workers_svc.register(
        bootstrap_key=str(body.get("bootstrap_key") or ""),
        display_name=str(body.get("display_name") or ""),
        runtime=str(body.get("runtime") or "local"),
        version=str(body.get("version") or ""),
        capabilities=body.get("capabilities") or {},
        slots=int(body.get("slots") or 1),
        ip=(request.client.host if request.client else None),
    ))


@worker.get("/config")
def w_config(worker_id: str = Query(default=""), x_worker_key: str = Header(default="")):
    workers_svc.auth_worker(worker_id, x_worker_key)
    cfg = settings.worker_config()
    return JSONResponse(content=db.jsonable(cfg), headers={"Cache-Control": "no-store"})


@worker.post("/heartbeat")
def w_heartbeat(body: dict = Body(...), x_worker_key: str = Header(default="")):
    worker_id = str(body.get("worker_id") or "")
    workers_svc.auth_worker(worker_id, x_worker_key)
    res = jobs_svc.heartbeat(worker_id, body.get("running") or [], body.get("stats") or None)
    return db.jsonable(res)


@worker.post("/claim")
def w_claim(body: dict = Body(...), x_worker_key: str = Header(default="")):
    worker_id = str(body.get("worker_id") or "")
    workers_svc.auth_worker(worker_id, x_worker_key)
    jobs = jobs_svc.claim(worker_id, int(body.get("limit") or 1))
    if not jobs:
        # 204 不允许带 body：不能用 JSONResponse(content=None)（会渲染成 b"null" 触发 h11
        # LocalProtocolError: Too much data for declared Content-Length）
        return Response(status_code=204)
    return {"jobs": jobs}


@worker.post("/jobs/{job_id}/progress")
def w_progress(job_id: int, body: dict = Body(...), x_worker_key: str = Header(default="")):
    worker_id = str(body.get("worker_id") or "")
    workers_svc.auth_worker(worker_id, x_worker_key)
    return jobs_svc.progress(job_id, worker_id, int(body.get("attempt") or 0), body.get("stage"),
                             body.get("percent"), body.get("note"))


@worker.post("/jobs/{job_id}/log")
def w_log(job_id: int, body: dict = Body(...), x_worker_key: str = Header(default="")):
    worker_id = str(body.get("worker_id") or "")
    workers_svc.auth_worker(worker_id, x_worker_key)
    return jobs_svc.log(job_id, worker_id, body.get("attempt"), body.get("level") or "INFO",
                        body.get("stage"), body.get("message") or "")


@worker.post("/jobs/{job_id}/abandon")
def w_abandon(job_id: int, body: dict = Body(...), x_worker_key: str = Header(default="")):
    """Worker 主动释放租约（drain/停机）：立即回队列、不消耗尝试次数。"""
    worker_id = str(body.get("worker_id") or "")
    workers_svc.auth_worker(worker_id, x_worker_key)
    return db.jsonable(jobs_svc.abandon(job_id, worker_id, int(body.get("attempt") or 0)))


@worker.post("/jobs/{job_id}/split")
def w_split(job_id: int, body: dict = Body(...), x_worker_key: str = Header(default="")):
    worker_id = str(body.get("worker_id") or "")
    workers_svc.auth_worker(worker_id, x_worker_key)
    res = jobs_svc.split_job(job_id, worker_id, int(body.get("attempt") or 0),
                             int(body.get("seg_count") or 0), body.get("segments") or [])
    return db.jsonable(res)


@worker.post("/jobs/{job_id}/report")
def w_report(job_id: int, body: dict = Body(...), x_worker_key: str = Header(default="")):
    worker_id = str(body.get("worker_id") or "")
    workers_svc.auth_worker(worker_id, x_worker_key)
    res = jobs_svc.report(job_id, worker_id, int(body.get("attempt") or 0), body)
    return db.jsonable(res)


app.include_router(worker)

# ══════════════════════════════ Admin API ══════════════════════════════

admin = APIRouter(prefix="/api/hub", dependencies=[Depends(require_admin)])


@admin.post("/channels")
def a_add_channels(request: Request, body: dict = Body(...)):
    urls = body.get("urls")
    if urls is None:
        urls = [body.get("url")] if body.get("url") else []
    if not isinstance(urls, list) or not urls:
        raise ApiError(400, "BAD_REQUEST", "需要 urls: [空间链接...]")
    res = scan_svc.add_channels([str(u) for u in urls], rules=body.get("rules") or {},
                                actor="admin", ip=(request.client.host if request.client else None))
    return {"results": res, "created": sum(1 for r in res if r["created"]), "existing": sum(1 for r in res if not r["created"])}


@admin.get("/channels")
def a_list_channels():
    return {"items": scan_svc.list_channels()}


@admin.post("/channels/{mid}/scan")
def a_scan_channel(mid: int, request: Request, body: dict = Body(default={})):
    res = scan_svc.scan_channel(mid, trigger=str((body or {}).get("trigger") or "manual"), actor="admin",
                                ip=(request.client.host if request.client else None))
    return res


@admin.post("/videos/import")
def a_import_video(request: Request, body: dict = Body(...),
                   idempotency_key: str = Header(default="", alias="Idempotency-Key")):
    urls = body.get("urls")
    single = False
    if urls is None:
        if not body.get("url") and not body.get("bvid"):
            raise ApiError(400, "BAD_REQUEST", "需要 url 或 urls")
        urls = [body.get("url") or body.get("bvid")]
        single = True
    force = bool(body.get("force"))
    priority = body.get("priority")
    ip = request.client.host if request.client else None
    out = []
    for u in urls:
        try:
            r = probe_svc.import_video(str(u), force=force, idempotency_key=idempotency_key or None,
                                       actor="admin", ip=ip, priority=priority)
        except ApiError as e:
            r = {"ok": False, "error": {"code": e.code, "message": e.message}, "url": str(u)}
        out.append(r)
    if single:
        return out[0]
    return {"results": out}


@admin.get("/videos")
def a_list_videos(status: str | None = None, mid: int | None = None, q: str | None = None,
                  source: str | None = None, limit: int = 50, offset: int = 0):
    return admin_svc.list_videos(status=status, mid=mid, q=q, source=source, limit=limit, offset=offset)


@admin.get("/videos/{bvid}")
def a_video_detail(bvid: str):
    d = admin_svc.video_detail(bvid)
    if not d:
        raise ApiError(404, "VIDEO_NOT_FOUND", f"视频 {bvid} 不存在")
    return d


@admin.post("/videos/{bvid}/requeue")
def a_video_requeue(bvid: str):
    d = admin_svc.video_detail(bvid)
    if not d:
        raise ApiError(404, "VIDEO_NOT_FOUND", f"视频 {bvid} 不存在")
    done = []
    for j in d["jobs"]:
        if j["status"] in ("dead", "failed", "cancelled"):
            r = jobs_svc.requeue_job(j["job_id"], actor="admin")
            done.append(r["job_id"])
    return {"ok": True, "bvid": bvid, "requeued": done}


@admin.get("/jobs")
def a_list_jobs(status: str | None = None, book_id: str | None = None, bvid: str | None = None,
                q: str | None = None, limit: int = 100, offset: int = 0):
    return admin_svc.list_jobs(status=status, book_id=book_id, bvid=bvid, q=q, limit=limit, offset=offset)


@admin.get("/jobs/{job_id}/logs")
def a_job_logs(job_id: int, limit: int = 200):
    return {"items": admin_svc.job_logs(job_id, limit)}


@admin.post("/jobs/{job_id}/retry")
def a_job_retry(job_id: int):
    return jobs_svc.requeue_job(job_id, actor="admin")


@admin.post("/jobs/{job_id}/cancel")
def a_job_cancel(job_id: int):
    return jobs_svc.cancel_job(job_id, actor="admin")


@admin.post("/watchdog/run")
def a_watchdog_run():
    res = jobs_svc.watchdog()
    _watchdog_state.update(last_run_at=time.time(), last_result=res, runs=_watchdog_state["runs"] + 1)
    return db.jsonable(res)


@admin.post("/probe/run")
def a_probe_run(body: dict = Body(default={})):
    """手动触发一批探测入队（discovered → 建章 + 建任务），默认取 PROBE_BATCH_SIZE 条。"""
    limit = (body or {}).get("limit")
    res = probe_svc.probe_batch(limit=int(limit) if limit else None, actor="admin")
    _probe_state.update(last_run_at=time.time(), last_result=_probe_summary(res), runs=_probe_state["runs"] + 1)
    return db.jsonable(res)


@admin.get("/workers")
def a_workers():
    return {"items": workers_svc.list_workers()}


@admin.post("/workers/{worker_id}/disable")
def a_worker_disable(worker_id: str, revoke: bool = False):
    return workers_svc.disable_worker(worker_id, actor="admin", revoke=revoke)


@admin.post("/workers/{worker_id}/enable")
def a_worker_enable(worker_id: str):
    return workers_svc.enable_worker(worker_id, actor="admin")


@admin.get("/config")
def a_get_config():
    return config_svc.get_config()


@admin.post("/config")
@admin.put("/config")
def a_update_config(request: Request, body: dict = Body(...)):
    values = body.get("values") if isinstance(body.get("values"), dict) else body
    return db.jsonable(config_svc.update_config(values, actor="admin",
                                               ip=(request.client.host if request.client else None)))


@admin.get("/stats")
def a_stats():
    return admin_svc.stats()


@admin.get("/audit")
def a_audit(limit: int = 100):
    return {"items": admin_svc.audit(limit)}


@admin.get("/settings")
def a_settings():
    return admin_svc.settings_view()


app.include_router(admin)
