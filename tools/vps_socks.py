"""本地 SOCKS5 → SSH 隧道（仅阶段一本地测试用）。

本机无法直连 Telegram / HuggingFace 时，用已有的 VPS SSH 账号开一个本地 SOCKS5
（127.0.0.1:1081），把 Worker 的出站流量经 VPS 转发。生产环境 Hub 与 Colab 都不需要它。

用法：
    python tools/vps_socks.py --listen 127.0.0.1:1081
环境变量：VPS_HOST / VPS_PORT / VPS_USER / VPS_PASS（或 --host 等参数）
"""
import argparse
import os
import socket
import socketserver
import struct
import sys
import threading
import time

import paramiko


def _log(msg):
    print(f"[vps_socks {time.strftime('%H:%M:%S')}] {msg}", flush=True)


class Tunnel:
    def __init__(self, host, port, user, password):
        self.host, self.port, self.user, self.password = host, port, user, password
        self._lock = threading.Lock()
        self._client = None
        self._transport = None
        self._dns = {}

    def _ensure(self):
        with self._lock:
            if self._transport is not None and self._transport.is_active() and self._transport.is_authenticated():
                return self._transport
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            c.connect(self.host, port=self.port, username=self.user, password=self.password,
                      timeout=15, banner_timeout=15, auth_timeout=15)
            self._client, self._transport = c, c.get_transport()
            self._transport.set_keepalive(20)
            _log(f"ssh connected {self.user}@{self.host}:{self.port}")
            return self._transport

    def resolve_v4(self, host):
        """域名在 VPS 上解析为 IPv4（VPS 的 IPv6 不通；本机 DNS 对部分域名被污染）。"""
        cached = self._dns.get(host)
        if cached:
            return cached
        out = ""
        for _ in range(2):
            try:
                tr = self._ensure()
                chan = tr.open_session(timeout=10)
                chan.exec_command(f"getent ahostsv4 {host} | head -1 | awk '{{print $1}}'")
                chan.settimeout(10)
                buf = b""
                while True:
                    try:
                        chunk = chan.recv(200)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    buf += chunk
                out = buf.decode(errors="replace").strip().splitlines()[0].strip() if buf.strip() else ""
                chan.close()
            except Exception as e:  # noqa: BLE001
                _log(f"resolve_v4 {host} error: {type(e).__name__}: {str(e)[:120]}")
                out = ""
            if out:
                break
        if out:
            self._dns[host] = out
            return out
        return host  # 解析失败不缓存，下次重试

    def open(self, host, port):
        target = host if _is_ip(host) else self.resolve_v4(host)
        last = None
        for attempt in range(3):
            try:
                tr = self._ensure()
                return tr.open_channel("direct-tcpip", (target, port), ("127.0.0.1", 0), timeout=15)
            except Exception as e:  # noqa: BLE001
                last = e
                with self._lock:
                    try:
                        if self._transport is not None:
                            self._transport.close()
                    except Exception:
                        pass
                    self._transport = None
                _log(f"open {host}({target}):{port} attempt {attempt + 1} failed: {type(e).__name__}: {str(e)[:120]}")
                time.sleep(0.5)
        raise last or RuntimeError("open failed")


def _is_ip(value):
    try:
        socket.inet_aton(value)
        return True
    except OSError:
        return ":" in value


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socks client closed")
        buf += chunk
    return buf


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        chan = None
        try:
            # --- SOCKS5 握手（无认证） ---
            hdr = _recv_exact(sock, 2)
            if hdr[0] != 5:
                return
            _recv_exact(sock, hdr[1])
            sock.sendall(b"\x05\x00")
            req = _recv_exact(sock, 4)
            if req[1] != 1:  # 仅 CONNECT
                sock.sendall(b"\x05\x07\x00\x01" + b"\x00" * 6)
                return
            atyp = req[3]
            if atyp == 1:
                host = socket.inet_ntoa(_recv_exact(sock, 4))
            elif atyp == 3:
                ln = _recv_exact(sock, 1)[0]
                host = _recv_exact(sock, ln).decode("utf-8", "replace")
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(sock, 16))
            else:
                sock.sendall(b"\x05\x08\x00\x01" + b"\x00" * 6)
                return
            port = struct.unpack("!H", _recv_exact(sock, 2))[0]

            try:
                chan = self.server.tunnel.open(host, port)
            except Exception as e:  # noqa: BLE001
                _log(f"connect {host}:{port} failed: {type(e).__name__}: {str(e)[:120]}")
                sock.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6)  # connection refused
                return
            sock.sendall(b"\x05\x00\x00\x01" + b"\x00" * 6)

            # --- 双向转发（Windows 上 select 不支持 paramiko Channel 的管道 fd，改用双线程阻塞读写） ---
            chan.settimeout(None)
            sock.settimeout(None)
            done = threading.Event()

            def pump_sock_to_chan():
                try:
                    while True:
                        data = sock.recv(65536)
                        if not data:
                            break
                        chan.sendall(data)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    try:
                        chan.shutdown_write()
                    except Exception:  # noqa: BLE001
                        pass

            t = threading.Thread(target=pump_sock_to_chan, daemon=True)
            t.start()
            try:
                while True:
                    data = chan.recv(65536)
                    if not data:
                        break
                    sock.sendall(data)
            except Exception:  # noqa: BLE001
                pass
            finally:
                done.set()
                try:
                    chan.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            return
        finally:
            if chan is not None:
                try:
                    chan.close()
                except Exception:  # noqa: BLE001
                    pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", default=os.environ.get("VPS_SOCKS_LISTEN", "127.0.0.1:1081"))
    ap.add_argument("--host", default=os.environ.get("VPS_HOST", ""))
    ap.add_argument("--port", type=int, default=int(os.environ.get("VPS_PORT", "22")))
    ap.add_argument("--user", default=os.environ.get("VPS_USER", "root"))
    ap.add_argument("--password", default=os.environ.get("VPS_PASS", ""))
    a = ap.parse_args()
    if not a.host or not a.password:
        sys.exit("缺少 VPS_HOST / VPS_PASS")
    lhost, lport = a.listen.rsplit(":", 1)
    srv = Server((lhost, int(lport)), Handler)
    srv.tunnel = Tunnel(a.host, a.port, a.user, a.password)
    _log(f"listening socks5h://{a.listen} -> {a.user}@{a.host}:{a.port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
