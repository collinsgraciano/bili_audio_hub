"""Hub Worker API 客户端（注册 / 配置 / 心跳 / claim / progress / log / split / report）。"""
from __future__ import annotations

import requests


class HubError(RuntimeError):
    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


class LeaseLost(HubError):
    """409 LEASE_LOST：租约已被回收/任务已不属于当前 Worker。"""


class HubClient:
    def __init__(self, base_url: str, token: str = "", worker_id: str = "", timeout: float = 60):
        self.base = base_url.rstrip("/")
        self.token = token or ""
        self.worker_id = worker_id or ""
        self.timeout = timeout
        self.s = requests.Session()
        self.s.trust_env = False  # 直连 Hub（本地/内网），不继承 HF 代理环境变量
        self.s.headers.update({"User-Agent": "bili-audio-hub-worker/0.1"})

    # ---------- 基础 ----------
    def _headers(self) -> dict:
        h = {}
        if self.token:
            h["X-Worker-Key"] = self.token
        return h

    def _call(self, method: str, path: str, json_body: dict | None = None, params: dict | None = None,
              timeout: float | None = None, ok_204: bool = False):
        url = self.base + path
        try:
            r = self.s.request(method, url, json=json_body, params=params, headers=self._headers(),
                               timeout=timeout or self.timeout)
        except requests.RequestException as e:
            raise HubError(0, "HUB_NET", f"{type(e).__name__}: {str(e)[:160]}") from e
        if r.status_code == 204:
            if ok_204:
                return None
            return None
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            data = {"ok": False, "error": {"code": f"HTTP_{r.status_code}", "message": r.text[:200]}}
        if r.status_code >= 400:
            err = (data or {}).get("error") or {}
            code = err.get("code") or f"HTTP_{r.status_code}"
            msg = err.get("message") or ""
            if r.status_code == 409 and code == "LEASE_LOST":
                raise LeaseLost(409, code, msg)
            raise HubError(r.status_code, code, msg)
        return data

    # ---------- Worker API ----------
    def register(self, bootstrap_key: str, display_name: str, runtime: str = "local",
                 version: str = "", capabilities: dict | None = None, slots: int = 1) -> dict:
        res = self._call("POST", "/api/worker/register", json_body={
            "bootstrap_key": bootstrap_key, "display_name": display_name, "runtime": runtime,
            "version": version, "capabilities": capabilities or {}, "slots": int(slots),
        })
        self.worker_id = res["worker_id"]
        self.token = res["worker_token"]
        return res

    def config(self) -> dict:
        return self._call("GET", "/api/worker/config", params={"worker_id": self.worker_id})

    def heartbeat(self, running: list[dict], stats: dict | None = None) -> dict:
        return self._call("POST", "/api/worker/heartbeat", json_body={
            "worker_id": self.worker_id, "running": running or [], "stats": stats or {},
        })

    def claim(self, limit: int = 1) -> list[dict]:
        res = self._call("POST", "/api/worker/claim", json_body={"worker_id": self.worker_id, "limit": int(limit)}, ok_204=True)
        if not res:
            return []
        return res.get("jobs") or []

    def progress(self, job_id: int, attempt: int, stage: str, percent: float | None = None,
                 note: str | None = None) -> dict:
        return self._call("POST", f"/api/worker/jobs/{int(job_id)}/progress", json_body={
            "worker_id": self.worker_id, "attempt": int(attempt), "stage": stage,
            "percent": percent, "note": note,
        })

    def log(self, job_id: int, attempt: int, level: str, stage: str, message: str) -> None:
        try:
            self._call("POST", f"/api/worker/jobs/{int(job_id)}/log", json_body={
                "worker_id": self.worker_id, "attempt": int(attempt), "level": level,
                "stage": stage, "message": str(message)[:500],
            }, timeout=15)
        except HubError:
            pass  # 日志失败不影响主流程

    def abandon(self, job_id: int, attempt: int) -> dict:
        """主动释放租约（drain/停机）：任务立即回队列、不消耗尝试次数。"""
        return self._call("POST", f"/api/worker/jobs/{int(job_id)}/abandon", json_body={
            "worker_id": self.worker_id, "attempt": int(attempt),
        }, timeout=15)

    def split(self, job_id: int, attempt: int, seg_count: int, segments: list[dict]) -> dict:
        return self._call("POST", f"/api/worker/jobs/{int(job_id)}/split", json_body={
            "worker_id": self.worker_id, "attempt": int(attempt),
            "seg_count": int(seg_count), "segments": segments,
        }, timeout=120)

    def report(self, job_id: int, attempt: int, outcome: str, error: dict | None = None,
               tg: dict | None = None, hf: dict | None = None, audio: dict | None = None,
               metrics: dict | None = None) -> dict:
        body = {"worker_id": self.worker_id, "attempt": int(attempt), "outcome": outcome,
                "error": error, "tg": tg, "hf": hf, "audio": audio, "metrics": metrics or {}}
        return self._call("POST", f"/api/worker/jobs/{int(job_id)}/report", json_body=body, timeout=120)
