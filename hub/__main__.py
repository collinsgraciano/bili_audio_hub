"""python -m hub —— 启动 Hub 服务（本地阶段一）。"""
from __future__ import annotations

import uvicorn

from . import settings


def main():
    # timeout_keep_alive 默认 5s，短于 Worker 心跳/进度间隔；显式调大（见 settings.KEEPALIVE_SECONDS）
    uvicorn.run("hub.app:app", host=settings.HOST, port=settings.PORT, log_level="info",
                timeout_keep_alive=settings.KEEPALIVE_SECONDS)


if __name__ == "__main__":
    main()
