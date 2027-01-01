"""命名、隔离标识、book_data 组装（对应 PLAN §3 / §4.5）。"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .. import settings

CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
SPACE_RE = re.compile(r"\s+")


def clean_text(s, max_len: int = 120) -> str:
    s = CTRL_RE.sub(" ", str(s or ""))
    s = SPACE_RE.sub(" ", s).strip()
    return s[:max_len].strip()


def book_id_for(bvid: str) -> str:
    return f"{settings.BOOK_ID_PREFIX}{bvid}"


def chapter_id_for(page: int, seg_no: int = 1) -> str:
    return str((int(page) - 1) * 1000 + int(seg_no))


def chapter_base_name(page: int, page_count: int, part_title: str, title: str) -> str:
    base = clean_text(part_title, 160) or clean_text(title, 160)
    if int(page_count) > 1:
        return clean_text(f"P{int(page)} {base}", 200)
    return clean_text(base, 200)


def chapter_name_for(page: int, page_count: int, part_title: str, title: str,
                     seg_no: int = 1, seg_count: int = 1) -> str:
    name = chapter_base_name(page, page_count, part_title, title)
    if int(seg_count) > 1:
        name = clean_text(f"{name}（第{int(seg_no)}段）", 220)
    return name


def seg_chapter_name(base_name: str, seg_no: int, seg_count: int) -> str:
    return clean_text(f"{base_name}（第{int(seg_no)}段）", 220)


def fmt_hms(sec) -> str:
    sec = int(max(0, sec or 0))
    return f"{sec // 3600:02d}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"


def fmt_long(sec) -> str:
    sec = int(max(0, sec or 0))
    if sec >= 3600:
        return f"{sec // 3600}:{(sec % 3600) // 60:02d}:{sec % 60:02d}"
    return f"{sec // 60:02d}:{sec % 60:02d}"


def book_note(owner_name: str, page_count: int, duration_seconds, bvid: str) -> str:
    return f"B站·UP:{owner_name or '未知'}·分P:{int(page_count or 0)}·时长:{fmt_hms(duration_seconds)}·{bvid}"


def tags_for(mid) -> list[str]:
    return [settings.SOURCE_TAG, f"up_{mid}"]


def hf_key(book_id: str, chapter_id: str) -> str:
    return f"audio/{book_id}/{chapter_id}.mp3"


def hf_url(book_id: str, chapter_id: str, repo: str | None = None, revision: str | None = None) -> str:
    repo = repo or settings.HF_AUDIO_REPO
    revision = revision or settings.HF_REVISION
    return f"https://huggingface.co/datasets/{repo}/resolve/{revision}/{hf_key(book_id, chapter_id)}"


def tg_caption(bvid: str, chapter_name: str, book_name: str) -> str:
    return clean_text(f"bili_{bvid} · {chapter_name} · {book_name}", 200)


def _fmt_time(dt) -> str:
    if not dt:
        return ""
    if isinstance(dt, str):
        return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def build_book_data(book: dict, video: dict | None, chapters: list[dict], df_info: dict | None = None) -> dict:
    """按 §4.5 组装 book_data（与现有 pipeline 兼容）。"""
    chapters_data = []
    for c in chapters:
        chapters_data.append({
            "id": int(c["chapter_id"]),
            "title": c["chapter_name"],
            "long": fmt_long(c.get("duration_seconds") or 0),
            "mp3Url": c.get("audio_url") or "",
            "updateTime": _fmt_time(c.get("uploaded_at") or c.get("hf_uploaded_at") or c.get("created_at")),
        })
    bili = {}
    if video:
        pub = video.get("pubdate")
        if isinstance(pub, datetime):
            pub = int(pub.timestamp())
        bili = {
            "bvid": video.get("bvid"),
            "aid": video.get("aid"),
            "mid": video.get("mid"),
            "owner_name": video.get("owner_name"),
            "title": video.get("title"),
            "page_count": video.get("page_count"),
            "duration": video.get("duration_seconds"),
            "pubdate": pub,
            "cover_url": video.get("cover_url"),
            "tname": video.get("tname"),
            "source_url": video.get("source_url"),
            "channel_space": f"https://space.bilibili.com/{video.get('mid')}" if video.get("mid") else None,
            "df": df_info or {"enabled": settings.DF_REQUIRED, "bin": "deep-filter-0.5.6",
                              "applied": settings.DF_REQUIRED},
            "audio": {"codec": "mp3", "bitrate": settings.AUDIO_BITRATE, "channels": 1},
        }
        if isinstance(video.get("meta"), dict):
            for k in ("duplicate_content_of",):
                if video["meta"].get(k):
                    bili[k] = video["meta"][k]
        if book.get("book_status") == "success":
            bili["completed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "bookId": book["book_id"],
        "bookName": book["book_name"],
        "picUrl": (video or {}).get("cover_url") or "",
        "chapters_data": chapters_data,
        "bilibili": bili,
    }
