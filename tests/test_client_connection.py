"""HubClient 短连接（不复用 keep-alive 连接）+ Hub keep-alive 配置的回归测试（不需要数据库）。

背景：Hub 侧 uvicorn 默认 timeout_keep_alive=5s，比 Worker 心跳间隔（30s）/DF 估算进度（约 16s/次）
还短，服务端会不断关闭空闲连接；客户端连接池复用这些连接时偶发
`HUB_NET: ConnectionError: ('Connection aborted.', RemoteDisconnected(...))`。

- 用本地假 Hub（回完响应后空闲 idle 秒即关闭连接，模拟 keep-alive 超时）验证：
  1) 新 HubClient 每个请求走独立连接、带 Connection: close，间隔大于服务端超时也连续成功；
  2) 即使请求紧挨着发，也不复用连接（连接数 == 请求数）；
  3) 错误仍按原逻辑包装为 HubError(HUB_NET)；
- 验证 hub 启动时显式把 timeout_keep_alive 传给 uvicorn，且默认值远大于 Worker 心跳 30s。
"""
from __future__ import annotations

import importlib
import json
import socket
import sys
import threading
import time
import types

import pytest

from hub_worker.client import HubClient, HubError


class _StaleCloseServer(threading.Thread):
    """极简 HTTP/1.1 假 Hub：每个连接回若干 JSON 响应，连接空闲 idle 秒后主动关闭。"""

    def __init__(self, idle: float = 0.2):
        super().__init__(daemon=True)
        self.idle = idle
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.conns = 0
        self.headers_seen: list[dict] = []

    def run(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            with self._lock:
                self.conns += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket):
        conn.settimeout(self.idle)
        buf = b""
        try:
            while True:
                # 先把请求头收全
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(65536)  # 空闲超过 idle → socket.timeout，像 uvicorn 一样关连接
                    if not chunk:
                        return
                    buf += chunk
                head, buf = buf.split(b"\r\n\r\n", 1)
                lines = head.decode("latin-1").split("\r\n")
                hdrs = {}
                for ln in lines[1:]:
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                n = int(hdrs.get("content-length") or 0)
                while len(buf) < n:  # 再把 body 收全
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
                buf = buf[n:]
                with self._lock:
                    self.headers_seen.append(hdrs)
                body = json.dumps({"ok": True, "active_job_ids": []}).encode()
                close = hdrs.get("connection", "").lower() == "close"
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                    b"Connection: " + (b"close" if close else b"keep-alive") + b"\r\n\r\n" + body
                )
                conn.sendall(resp)
                if close:
                    return
        except (socket.timeout, OSError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


@pytest.fixture()
def hub():
    srv = _StaleCloseServer(idle=0.2)
    srv.start()
    yield srv
    srv.close()


def test_hub_client_fresh_connection_survives_idle_gaps(hub):
    """间隔大于服务端 keep-alive 超时也连续成功：每次独立连接 + Connection: close + 带令牌。"""
    c = HubClient(hub.base, token="tkn", worker_id="w1")
    for _ in range(3):
        res = c.heartbeat([], {})
        assert res["ok"] is True and res["active_job_ids"] == []
        time.sleep(0.45)  # 故意大于服务端 idle=0.2s（旧写法会复用被服务端关掉的连接）
    assert hub.conns == 3, f"应每个请求一条新连接，实际 {hub.conns}"
    assert len(hub.headers_seen) == 3
    assert all(h.get("connection") == "close" for h in hub.headers_seen)
    assert all(h.get("x-worker-key") == "tkn" for h in hub.headers_seen)


def test_hub_client_never_reuses_connection_even_when_back_to_back(hub):
    """请求紧挨着发也不复用连接（连接池彻底不启用），连接数严格等于请求数。"""
    c = HubClient(hub.base, token="tkn", worker_id="w1")
    for _ in range(5):
        assert c.progress(1, 1, "df", 50.0, note="x")["ok"] is True
    assert hub.conns == 5
    assert len(hub.headers_seen) == 5


def test_hub_client_error_wrapping_still_works(hub):
    """不可达仍按原逻辑包装为 HubError(status=0, code=HUB_NET)。"""
    c = HubClient(hub.base, worker_id="w1")
    c.base = "http://127.0.0.1:1"
    with pytest.raises(HubError) as ei:
        c.heartbeat([], {})
    assert ei.value.status == 0 and ei.value.code == "HUB_NET"


def test_hub_passes_keepalive_timeout_to_uvicorn(monkeypatch):
    """hub 启动显式传入 timeout_keep_alive（方案 B），且默认值远大于 Worker 心跳 30s。"""
    from hub import settings

    assert settings.KEEPALIVE_SECONDS >= 60
    captured: dict = {}
    fake = types.ModuleType("uvicorn")
    fake.run = lambda *a, **kw: captured.update(kw)
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    monkeypatch.delitem(sys.modules, "hub.__main__", raising=False)
    m = importlib.import_module("hub.__main__")
    m.main()
    assert captured.get("timeout_keep_alive") == settings.KEEPALIVE_SECONDS
    assert captured.get("host") == settings.HOST and captured.get("port") == settings.PORT
