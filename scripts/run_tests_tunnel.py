"""本地跑 pytest 用：经 SSH 隧道把线上 PG 容器的 5432 映射到本地，并指向独立的 bili_hub_test 测试库。

用法：python scripts/run_tests_tunnel.py [pytest 参数...]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SSH_HOST = os.environ.get("TUNNEL_SSH_HOST", "117.55.234.219")
SSH_PORT = int(os.environ.get("TUNNEL_SSH_PORT", "22"))
SSH_USER = os.environ.get("TUNNEL_SSH_USER", "root")
SSH_PASS = os.environ.get("TUNNEL_SSH_PASS", "")
PG_REMOTE = (os.environ.get("TUNNEL_PG_HOST", "172.18.0.2"), int(os.environ.get("TUNNEL_PG_PORT", "5432")))
PG_USER = os.environ.get("TUNNEL_PG_USER", "hub_app")
PG_PASS = os.environ.get("TUNNEL_PG_PASS", "")
LOCAL_PORT = int(os.environ.get("TUNNEL_LOCAL_PORT", "15433"))
TEST_DB = os.environ.get("HUB_TEST_DB", "bili_hub_test")


def main() -> int:
    from sshtunnel import SSHTunnelForwarder

    if not SSH_PASS or not PG_PASS:
        print("需要 TUNNEL_SSH_PASS / TUNNEL_PG_PASS 环境变量", file=sys.stderr)
        return 2
    with SSHTunnelForwarder(
        (SSH_HOST, SSH_PORT), ssh_username=SSH_USER, ssh_password=SSH_PASS,
        remote_bind_address=PG_REMOTE, local_bind_address=("127.0.0.1", LOCAL_PORT),
        allow_agent=False, host_pkey_directories=[],
    ) as tun:
        tun.start()
        dsn = f"postgresql://{PG_USER}:{PG_PASS}@127.0.0.1:{tun.local_bind_port}/postgres"
        os.environ["HUB_PG_ADMIN_DSN"] = dsn
        os.environ["HUB_TEST_DB"] = TEST_DB
        os.environ["HUB_DB_USER"] = PG_USER
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            os.environ.pop(k, None)
        import pytest
        args = sys.argv[1:] or ["tests", "-q"]
        return int(pytest.main(args))


if __name__ == "__main__":
    sys.exit(main())
