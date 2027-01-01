"""测试替身：模拟 B 站空间分页 / view 详情，保证测试不访问真实网络。"""
from __future__ import annotations

import math

from hub_worker.bili_api import BiliError


class FakeSpaceClient:
    """模拟 list_space_videos：total 条投稿，按 page_size 分页统计 pages_fetched。"""

    def __init__(self, total: int = 120, fail_code: int | None = None, no_bv: int = 0):
        self.total = int(total)
        self.fail_code = fail_code
        self.no_bv = int(no_bv)

    def list_space_videos(self, mid, max_count: int = 0, page_size: int = 50, max_pages: int = 200,
                          delay=(0, 0), log=None) -> dict:
        if self.fail_code is not None:
            raise BiliError(self.fail_code, "风控校验失败", "space")
        n = min(self.total, max_count) if max_count else self.total
        videos = []
        for i in range(1, n + 1):
            bvid = "" if i <= self.no_bv else f"BVfake{i:07d}"
            videos.append({
                "bvid": bvid, "aid": 100000 + i,
                "title": f"有声书《测试书{i}》全集合集",
                "author": "测试UP", "pic": "//i0.hdslb.com/bfs/archive/x.jpg",
                "pubdate": 1700000000 + i, "duration": 600 + i, "tname": "有声书",
            })
        pages = max(1, math.ceil(n / max(1, page_size))) if n else 0
        return {"total": self.total, "videos": videos, "pages_fetched": pages}


class FakeViewClient:
    """模拟 view：返回含 pages 的视频详情。fail='notfound' 时抛 VIDEO_NOT_FOUND。"""

    def __init__(self, pages: int = 3, fail: str | None = None, title: str = "有声书《测试书》"):
        self.pages = int(pages)
        self.fail = fail
        self.title = title
        self.calls: list[str] = []

    def view(self, bvid: str) -> dict:
        self.calls.append(bvid)
        if self.fail == "notfound":
            raise BiliError("VIDEO_NOT_FOUND", "啥都木有", "view")
        if self.fail == "risk":
            raise BiliError(-352, "风控校验失败", "view")
        parts = []
        for i in range(1, self.pages + 1):
            parts.append({
                "page": i, "cid": 9000 + i,
                "part": f"第{i}集 {self.title}",
                "duration": 300 + i * 60,
            })
        return {
            "aid": 123456, "bvid": bvid, "title": self.title, "desc": "测试简介",
            "pic": "http://i0.hdslb.com/bfs/archive/cover.jpg", "pubdate": 1700000000,
            "duration": sum(p["duration"] for p in parts), "tname": "有声书",
            "owner": {"mid": 88888, "name": "测试UP"},
            "pages": parts,
        }
