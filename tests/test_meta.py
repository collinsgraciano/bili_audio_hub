"""命名 / 隔离标识 / book_data 结构（PLAN §3.2 / §4.5）纯函数测试。"""
from __future__ import annotations

from datetime import datetime, timezone

from hub import settings
from hub.services import meta


def test_book_and_chapter_id_scheme():
    assert meta.book_id_for("BV1PdEY6SENA") == "bili_BV1PdEY6SENA"
    assert meta.chapter_id_for(1, 1) == "1"
    assert meta.chapter_id_for(2, 1) == "1001"
    assert meta.chapter_id_for(20, 1) == "19001"
    assert meta.chapter_id_for(3, 4) == "2004"
    # 整数语义字符串：与现有 pipeline 的 chapter['id'] 兼容
    for page, seg in ((1, 1), (7, 1), (12, 9)):
        assert meta.chapter_id_for(page, seg).isdigit()


def test_chapter_name_rules():
    # 单 P：直接用分 P 标题
    assert meta.chapter_name_for(1, 1, "序章 风起", "书") == "序章 风起"
    # 多 P：加 P{page} 前缀
    assert meta.chapter_name_for(2, 20, "第二章", "书") == "P2 第二章"
    # 无分 P 标题回落视频标题
    assert meta.chapter_name_for(3, 20, "", "书") == "P3 书"
    # 切片后缀
    assert meta.chapter_name_for(1, 1, "序章", "书", 2, 3) == "序章（第2段）"
    assert meta.chapter_name_for(2, 20, "第二章", "书", 3, 3) == "P2 第二章（第3段）"
    assert meta.seg_chapter_name("P2 第二章", 2, 5) == "P2 第二章（第2段）"


def test_isolation_tags_and_note():
    assert meta.tags_for(3546891172186632) == [settings.SOURCE_TAG, "up_3546891172186632"]
    assert settings.SOURCE_TAG == "bilibili"
    note = meta.book_note("西瓜听書", 20, 269882, "BV1PdEY6SENA")
    assert note.startswith("B站·UP:西瓜听書·分P:20·时长:74:58:02·")
    assert note.endswith("BV1PdEY6SENA")
    assert meta.fmt_hms(3725) == "01:02:05"
    assert meta.fmt_long(3725) == "1:02:05"
    assert meta.fmt_long(125) == "02:05"


def test_hf_key_and_url():
    assert meta.hf_key("bili_BV1PdEY6SENA", "1001") == "audio/bili_BV1PdEY6SENA/1001.mp3"
    url = meta.hf_url("bili_BV1PdEY6SENA", "1001")
    assert url == ("https://huggingface.co/datasets/PeterllTaylor/tg-aduio/resolve/main/"
                   "audio/bili_BV1PdEY6SENA/1001.mp3")
    assert meta.hf_url("b1", "2", repo="a/b", revision="dev") == \
        "https://huggingface.co/datasets/a/b/resolve/dev/audio/b1/2.mp3"


def test_build_book_data_contract():
    book = {"book_id": "bili_BV1TEST", "book_name": "有声书《测试》", "book_status": "success"}
    video = {
        "bvid": "BV1TEST", "aid": 42, "mid": 88888, "owner_name": "测试UP",
        "title": "有声书《测试》", "page_count": 2, "duration_seconds": 3725,
        "pubdate": datetime(2027, 1, 1, tzinfo=timezone.utc), "cover_url": "http://x/c.jpg",
        "tname": "有声书", "source_url": "https://www.bilibili.com/video/BV1TEST/",
    }
    chapters = [
        {"chapter_id": "1", "chapter_name": "P1 第一集", "duration_seconds": 65,
         "audio_url": "https://hf/1.mp3", "uploaded_at": datetime(2027, 1, 2, 3, 4, 5, tzinfo=timezone.utc)},
        {"chapter_id": "1001", "chapter_name": "P2 第二集", "duration_seconds": 3660,
         "audio_url": "https://hf/1001.mp3", "hf_uploaded_at": datetime(2027, 1, 2, 4, 0, 0, tzinfo=timezone.utc)},
        {"chapter_id": "2001", "chapter_name": "P3 未完成", "duration_seconds": 0,
         "audio_url": None, "created_at": datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)},
    ]
    bd = meta.build_book_data(book, video, chapters)
    assert bd["bookId"] == "bili_BV1TEST"
    assert bd["bookName"] == "有声书《测试》"
    assert bd["picUrl"] == "http://x/c.jpg"
    items = bd["chapters_data"]
    assert [x["id"] for x in items] == [1, 1001, 2001]
    assert all(isinstance(x["id"], int) for x in items)
    assert items[0]["mp3Url"] == "https://hf/1.mp3"
    assert items[0]["long"] == "01:05"
    assert items[1]["long"] == "1:01:00"
    assert items[0]["updateTime"] == "2027-01-02 03:04:05"
    assert items[2]["mp3Url"] == ""
    b = bd["bilibili"]
    assert b["bvid"] == "BV1TEST" and b["mid"] == 88888 and b["page_count"] == 2
    assert b["channel_space"] == "https://space.bilibili.com/88888"
    assert b["audio"]["codec"] == "mp3"
    assert b["df"]["enabled"] is True
    # 全书完成才写 completed_at
    assert b.get("completed_at", "").endswith("Z")
    book["book_status"] = "pending"
    assert "completed_at" not in meta.build_book_data(book, video, chapters)["bilibili"]
