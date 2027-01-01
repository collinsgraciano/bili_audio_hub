"""python -m hub —— 启动 Hub 服务（本地阶段一）。"""
from __future__ import annotations

import uvicorn

from . import settings


def main():
    uvicorn.run("hub.app:app", host=settings.HOST, port=settings.PORT, log_level="info")


if __name__ == "__main__":
    main()
