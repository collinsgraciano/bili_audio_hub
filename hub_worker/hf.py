"""Hugging Face 音频上传：upload_file + HEAD 复核（Content-Length == size_bytes）。

对象键固定 audio/<book_id>/<chapter_id>.mp3（仓库 PeterllTaylor/tg-aduio，同键覆盖 = 幂等）。
"""
from __future__ import annotations

import os
import time

import requests

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")


class HfError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


def _status_of(e: Exception):
    r = getattr(e, "response", None)
    if r is not None:
        return getattr(r, "status_code", None)
    return getattr(e, "status_code", None)


class HfUploader:
    def __init__(self, repo: str, token: str, revision: str = "main", proxy: str = "",
                 timeout: tuple[float, float] = (20, 300), log=None):
        self.repo = repo
        self.token = token
        self.revision = revision or "main"
        self.proxy = (proxy or "").strip()
        self.timeout = timeout
        self.log = log or (lambda msg: None)
        if self.proxy:
            for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                os.environ[k] = self.proxy
            no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
            for h in ("127.0.0.1", "localhost"):
                if h not in no_proxy:
                    no_proxy = f"{no_proxy},{h}".strip(",")
            os.environ["NO_PROXY"] = os.environ["no_proxy"] = no_proxy
            # socks 代理不要走 ALL_PROXY（部分环境未配置），只保留 http(s)
            os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "120")
            os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "300")
        self._api = None

    @property
    def api(self):
        if self._api is None:
            from huggingface_hub import HfApi
            self._api = HfApi(endpoint="https://huggingface.co", token=self.token)
        return self._api

    def key(self, book_id: str, chapter_id: str) -> str:
        return f"audio/{book_id}/{chapter_id}.mp3"

    def url_for(self, key: str) -> str:
        return f"https://huggingface.co/datasets/{self.repo}/resolve/{self.revision}/{key}"

    def head(self, key: str) -> dict:
        """HEAD 目标对象：返回 {exists, status, size}；401/403 抛 HF_AUTH。"""
        url = self.url_for(key)
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        last = None
        for attempt in range(3):
            try:
                r = requests.head(url, allow_redirects=True, timeout=(15, 60), proxies=proxies)
                if r.status_code in (401, 403):
                    raise HfError("HF_AUTH", f"HEAD {r.status_code}: 无权访问 {key}")
                if r.status_code in (200, 206):
                    cl = r.headers.get("Content-Length")
                    return {"exists": True, "status": r.status_code,
                            "size": int(cl) if cl and cl.isdigit() else None}
                if r.status_code in (404, 416):
                    return {"exists": False, "status": r.status_code, "size": None}
                last = f"HTTP {r.status_code}"
            except HfError:
                raise
            except Exception as e:  # noqa: BLE001
                last = f"{type(e).__name__}: {str(e)[:120]}"
            time.sleep(1.5 * (attempt + 1))
        raise HfError("HF_TIMEOUT", f"HEAD {key} 失败: {last}")

    def upload(self, local_path: str, key: str, size: int | None = None, sha256: str | None = None,
               tries: int = 3, log=None) -> dict:
        """上传并复核。返回 {key, url, size, sha256, skipped, verified}。"""
        emit = log or self.log
        size = int(size if size is not None else os.path.getsize(local_path))
        # 上传前 HEAD：内容长度一致则跳过（跨 Worker 续跑不重传）
        try:
            pre = self.head(key)
            if pre.get("exists") and pre.get("size") == size:
                emit(f"hf skip upload (HEAD hit size={size}) {key}")
                return {"key": key, "url": self.url_for(key), "size": size, "sha256": sha256,
                        "skipped": True, "verified": True}
        except HfError as e:
            if e.code == "HF_AUTH":
                raise
        last_code, last_msg = "HF_5XX", ""
        for attempt in range(1, tries + 1):
            try:
                self.api.upload_file(
                    path_or_fileobj=local_path, path_in_repo=key, repo_id=self.repo,
                    repo_type="dataset", revision=self.revision,
                    commit_message=f"upload {key} ({size} bytes)", token=self.token,
                )
            except Exception as e:  # noqa: BLE001
                status = _status_of(e)
                msg = f"{type(e).__name__}: {str(e)[:200]}"
                emit(f"hf upload attempt {attempt}/{tries} {key} failed status={status}: {msg}")
                if status in (401, 403):
                    raise HfError("HF_AUTH", f"上传被拒 {status}: {msg}") from e
                if status == 409:
                    # 并发提交冲突：先 HEAD 复查是否其实已写入
                    try:
                        h = self.head(key)
                        if h.get("exists") and h.get("size") == size:
                            return {"key": key, "url": self.url_for(key), "size": size,
                                    "sha256": sha256, "skipped": False, "verified": True}
                    except HfError as he:
                        if he.code == "HF_AUTH":
                            raise
                    last_code, last_msg = "HF_COMMIT_CONFLICT", msg
                elif status and status >= 500:
                    last_code, last_msg = "HF_5XX", msg
                elif "timeout" in msg.lower() or "timed out" in msg.lower() or isinstance(e, (TimeoutError, requests.exceptions.Timeout)):
                    last_code, last_msg = "HF_TIMEOUT", msg
                else:
                    last_code, last_msg = "HF_5XX", msg
                time.sleep(2.0 * attempt)
                continue
            # 上传后 HEAD 复核
            for v in range(3):
                try:
                    h = self.head(key)
                    if h.get("exists") and h.get("size") == size:
                        return {"key": key, "url": self.url_for(key), "size": size, "sha256": sha256,
                                "skipped": False, "verified": True}
                    emit(f"hf verify attempt {v + 1} {key}: head={h}")
                except HfError as he:
                    if he.code == "HF_AUTH":
                        raise
                    emit(f"hf verify attempt {v + 1} {key} error: {he.message}")
                time.sleep(2.0 * (v + 1))
            raise HfError("HF_VERIFY_FAILED", f"上传后 HEAD 校验失败（Content-Length != {size}）: {key}")
        raise HfError(last_code, f"上传 {key} 失败: {last_msg}")
