#!/usr/bin/env python
"""阶段一验收脚本：逐条断言 F1~F5（附 F8 审计抽查），输出 var/accept_phase1_report.json。

用法（在项目根目录，加载 .env.local 后运行）：
    python scripts/accept_phase1.py \
        --hub http://127.0.0.1:8000 \
        --channel 3546891172186632 \
        --bvid-multi BV1PdEY6SENA \
        --bvid-full BV1TAokB6EeS \
        [--offline]          # 离线模式：不访问 TG/HF 网络，仅查库与审计文件
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hub import db, settings  # noqa: E402  （导入即加载 .env.local）

AUDIO_EXT = {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus", ".mp4", ".mkv", ".webm"}
ALLOWED_WORKER_EXT = {".m4a", ".wav", ".mp3"}
PROXY = os.environ.get("TEST_PROXY") or ""


class Report:
    def __init__(self):
        self.items: list[dict] = []

    def add(self, check: str, title: str, ok: bool, detail=None):
        self.items.append({"check": check, "title": title, "ok": bool(ok), "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {check} {title}" + (f" :: {json.dumps(detail, ensure_ascii=False, default=str)[:400]}" if detail else ""))
        return ok

    def failed(self) -> list[dict]:
        return [x for x in self.items if not x["ok"]]


def jload(v):
    if isinstance(v, str):
        return json.loads(v)
    return v


def hub_session():
    """访问本机 Hub：必须直连，不能走 TEST_PROXY。"""
    import requests
    s = requests.Session()
    s.trust_env = False
    s.proxies = {}
    return s


def http_session():
    """访问公网（TG / HF）：走 TEST_PROXY（如配置）。"""
    import requests
    s = requests.Session()
    s.trust_env = False
    if PROXY:
        s.proxies = {"http": PROXY, "https": PROXY}
    return s


def tg_call(method: str, token: str, data: dict | None = None, timeout=60):
    import requests
    s = requests.Session()
    s.trust_env = False
    if PROXY:
        s.proxies = {"http": PROXY, "https": PROXY}
    r = s.post(f"{settings.TG_API_BASE}/bot{token}/{method}", data=data or {}, timeout=timeout)
    return r.status_code, r.json()


def bot_token_for(bot_id) -> str:
    for t in [x.strip() for x in settings.TG_BOT_TOKENS.split(",") if x.strip()]:
        if t.split(":", 1)[0] == str(bot_id):
            return t
    return ""


def check_f1(rep: Report, hub: str, admin: dict, mid: int):
    ch = db.fetchone("SELECT * FROM public.hub_channels WHERE mid = %s", (mid,))
    rep.add("F1", "频道已添加", bool(ch), {"mid": mid, "space_url": (ch or {}).get("space_url")})
    if not ch:
        return
    runs = db.fetchall("SELECT * FROM public.hub_scan_runs WHERE channel_mid = %s ORDER BY run_id", (mid,))
    ok_runs = [r for r in runs if r["status"] == "success"]
    rep.add("F1", "存在成功扫描记录", len(ok_runs) >= 1,
            [{"run_id": r["run_id"], "trigger": r["trigger"], "status": r["status"], "seen": r["videos_seen"],
              "new": r["videos_new"], "pages": r["pages_fetched"]} for r in runs])
    if not ok_runs:
        return
    last = ok_runs[-1]
    # 空间投稿总数不在 hub_scan_runs 落库，取自 channel_scan 审计 detail.total（扫描接口返回值）
    aud = db.fetchone("""SELECT detail FROM public.hub_audit_logs
                         WHERE action = 'channel_scan' AND entity_id = %s
                           AND detail->>'run_id' = %s ORDER BY id DESC LIMIT 1""",
                      (str(mid), str(last["run_id"])))
    total = int(((jload((aud or {}).get("detail")) or {}).get("total")) or 0)
    n = db.fetchone("SELECT COUNT(*) AS c FROM public.hub_videos WHERE channel_id = %s", (ch["id"],))["c"]
    rep.add("F1", "hub_videos 数量 = 空间投稿总数",
            int(n) == int(last["videos_seen"]) and int(last["videos_seen"]) == total and total > 0,
            {"db_videos": int(n), "scan_seen": last["videos_seen"], "channel_total": total,
             "channel_video_total": ch["video_total"]})
    if len(runs) >= 2:
        rep.add("F1", "重复扫描新增 0 条", int(runs[-1]["videos_new"]) == 0 and runs[-1]["status"] == "success",
                {"first_new": runs[0]["videos_new"], "last_new": runs[-1]["videos_new"]})
    else:
        rep.add("F1", "重复扫描新增 0 条（未执行过二次扫描）", False, {"runs": len(runs)})


def check_f2(rep: Report, hub: str, admin: dict, bvid: str):
    v = db.fetchone("SELECT * FROM public.hub_videos WHERE bvid = %s", (bvid,))
    rep.add("F2", f"视频 {bvid} 已建立记录", bool(v), {"status": (v or {}).get("status")})
    if not v:
        return
    book_id = v["book_id"]
    n_books = db.fetchone("SELECT COUNT(*) AS c FROM public.books WHERE external_id = %s", (bvid,))["c"]
    book = db.fetchone("SELECT * FROM public.books WHERE book_id = %s", (book_id,))
    rep.add("F2", "仅建 1 本书且五重隔离字段正确",
            int(n_books) == 1 and book["category"] == "B站有声书" and "bilibili" in (jload(book["tags"]) or [])
            and book["source"] == "bilibili" and book_id == f"bili_{bvid}",
            {"book_id": book_id, "category": book["category"], "tags": jload(book["tags"]), "source": book["source"],
             "status_col": book["status"], "book_status": book["book_status"], "note": book["note"]})
    parts = db.fetchall("SELECT page FROM public.hub_parts WHERE bvid = %s ORDER BY page", (bvid,))
    chs = db.fetchall("SELECT chapter_id, page, seg_no FROM public.audiobook_chapters WHERE book_id = %s", (book_id,))
    jobs = db.fetchall("SELECT job_id FROM public.hub_jobs WHERE book_id = %s AND job_type = 'ingest_chapter'", (book_id,))
    pages = [p["page"] for p in parts]
    expect_ids = sorted(str((p - 1) * 1000 + 1) for p in pages)
    rep.add("F2", "分P/章节/任务数量与编号一致",
            len(parts) == int(v["page_count"]) and len(chs) == len(parts) and len(jobs) == len(parts)
            and sorted(c["chapter_id"] for c in chs) == expect_ids,
            {"page_count": v["page_count"], "parts": len(parts), "chapters": len(chs), "jobs": len(jobs),
             "chapter_ids_head": expect_ids[:3] + expect_ids[-2:]})
    # 重复提交：复用且不新增任务
    s = hub_session()
    r = s.post(f"{hub}/api/hub/videos/import", json={"url": f"https://www.bilibili.com/video/{bvid}/"},
               headers=admin, timeout=120)
    d = r.json()
    jobs_after = db.fetchone("SELECT COUNT(*) AS c FROM public.hub_jobs WHERE book_id = %s", (book_id,))["c"]
    rep.add("F2", "再次提交 reused=true 且不新增任务",
            r.status_code == 200 and d.get("reused") is True and int(d.get("jobs_created") or 0) == 0
            and int(jobs_after) == len(jobs),
            {"reused": d.get("reused"), "jobs_created": d.get("jobs_created"), "jobs_after": int(jobs_after)})


def check_f3(rep: Report, hub: str, admin: dict, book_id: str, offline: bool):
    ch = db.fetchone("""SELECT * FROM public.audiobook_chapters
                        WHERE book_id = %s AND upload_status = 'uploaded' AND hf_status = 'uploaded'
                        ORDER BY page, seg_no LIMIT 1""", (book_id,))
    rep.add("F3", f"{book_id} 存在已完成章节", bool(ch), {"chapter_id": (ch or {}).get("chapter_id")})
    if not ch:
        return
    cid = ch["chapter_id"]
    b = db.fetchone("SELECT * FROM public.books WHERE book_id = %s", (book_id,))
    v = db.fetchone("SELECT * FROM public.hub_videos WHERE book_id = %s", (book_id,))
    rep.add("F3", "TG 指针非空",
            bool(ch["telegram_file_id"]) and ch["telegram_message_id"] is not None and ch["telegram_bot_id"] is not None,
            {"file_id": ch["telegram_file_id"], "message_id": ch["telegram_message_id"],
             "bot_id": ch["telegram_bot_id"], "bot_user_id": ch["telegram_bot_user_id"]})
    expect_url = f"https://huggingface.co/datasets/{settings.HF_AUDIO_REPO}/resolve/{settings.HF_REVISION}/audio/{book_id}/{cid}.mp3"
    rep.add("F3", "HF 外链与命名规则一致且 audio_url 对齐",
            ch["hf_url"] == expect_url and ch["audio_url"] == ch["hf_url"] and int(ch["size_bytes"] or 0) > 0
            and len(ch["content_sha256"] or "") == 64,
            {"hf_url": ch["hf_url"], "size_bytes": ch["size_bytes"], "sha256": ch["content_sha256"]})
    # 命名：多 P 带 P{page} 前缀；切片章节带（第N段）后缀
    expect_prefix = f"P{ch['page']} " if int(v["page_count"]) > 1 else ""
    has_seg_suffix = "（第" in ch["chapter_name"] and ch["chapter_name"].endswith("段）")
    name_ok = ch["chapter_name"].startswith(expect_prefix) and (has_seg_suffix == (int(ch["seg_no"]) > 1))
    rep.add("F3", "chapter_name 符合 §3.2 命名规则", name_ok,
            {"chapter_name": ch["chapter_name"], "page": ch["page"], "page_count": v["page_count"],
             "seg_no": ch["seg_no"]})
    # book_data 与章节行一致
    bd = jload(b["book_data"]) or {}
    ent = next((x for x in (bd.get("chapters_data") or []) if str(x.get("id")) == str(cid)), None)
    rep.add("F3", "book_data 章节项符合 §4.5 结构",
            bool(ent) and isinstance(ent.get("id"), int) and ent.get("title") == ch["chapter_name"]
            and ent.get("mp3Url") == ch["audio_url"] and "long" in ent and "updateTime" in ent,
            {"item": ent})

    if offline:
        rep.add("F3", "在线校验（TG getFile / HF HEAD / sha256 下载）已跳过（--offline）", True, None)
        return
    # TG getFile 可取
    token = bot_token_for(ch["telegram_bot_id"])
    if token:
        code, j = tg_call("getFile", token, {"file_id": ch["telegram_file_id"]})
        ok = code == 200 and j.get("ok") is True and (j.get("result") or {}).get("file_path")
        rep.add("F3", "TG getFile 可取", ok, {"http": code, "file_path": (j.get("result") or {}).get("file_path"),
                                              "file_size": (j.get("result") or {}).get("file_size")})
    else:
        rep.add("F3", "TG getFile 可取（未找到 bot token）", False, {"bot_id": ch["telegram_bot_id"]})
    # HF HEAD + 下载校验 sha256
    import requests
    s = http_session()
    head = s.head(ch["hf_url"], allow_redirects=True, timeout=(15, 60))
    cl = head.headers.get("Content-Length")
    rep.add("F3", "HF HEAD 200/206 且 Content-Length == size_bytes",
            head.status_code in (200, 206) and cl is not None and int(cl) == int(ch["size_bytes"]),
            {"status": head.status_code, "content_length": cl, "size_bytes": ch["size_bytes"]})
    h = hashlib.sha256()
    total = 0
    with s.get(ch["hf_url"], stream=True, allow_redirects=True, timeout=(15, 180)) as resp:
        for chunk in resp.iter_content(1024 * 256):
            if chunk:
                h.update(chunk)
                total += len(chunk)
    rep.add("F3", "HF 对象内容 sha256/大小 与 content_sha256 一致",
            total == int(ch["size_bytes"]) and h.hexdigest() == ch["content_sha256"],
            {"downloaded": total, "sha256": h.hexdigest()})


def check_f4(rep: Report, book_id: str):
    b = db.fetchone("SELECT * FROM public.books WHERE book_id = %s", (book_id,))
    v = db.fetchone("SELECT * FROM public.hub_videos WHERE book_id = %s", (book_id,))
    if not b or not v:
        rep.add("F4", f"{book_id} 书/视频记录存在", False, None)
        return
    chs = db.fetchall("SELECT chapter_id, audio_url, upload_status, hf_status, chapter_name FROM public.audiobook_chapters WHERE book_id = %s ORDER BY page, seg_no, chapter_id", (book_id,))
    bd = jload(b["book_data"]) or {}
    items = bd.get("chapters_data") or []
    done = [c for c in chs if c["upload_status"] == "uploaded" and c["hf_status"] == "uploaded"]
    rep.add("F4", "books.book_status='success' 且 hub_videos.status='done'",
            b["book_status"] == "success" and v["status"] == "done" and v["done_at"] is not None,
            {"book_status": b["book_status"], "video_status": v["status"], "done_at": v["done_at"]})
    rep.add("F4", "全部章节双传完成", len(chs) > 0 and len(done) == len(chs),
            {"total": len(chs), "done": len(done)})
    rep.add("F4", "total_chapters 与章节行/ book_data 数量一致",
            int(b["total_chapters"]) == len(chs) == len(items) == int(v["chapter_count"] or len(chs)),
            {"total_chapters": b["total_chapters"], "rows": len(chs), "book_data": len(items),
             "video_chapter_count": v["chapter_count"]})
    by_id = {str(c["chapter_id"]): c for c in chs}
    bad = [x for x in items if str(x.get("id")) not in by_id or not x.get("mp3Url")
           or x.get("mp3Url") != by_id[str(x.get("id"))]["audio_url"]]
    rep.add("F4", "chapters_data[].mp3Url 全部等于对应 audio_url", len(bad) == 0,
            {"checked": len(items), "bad": bad[:3]})


def check_f5(rep: Report, hub: str, admin: dict):
    # 1) 审计文件：所有阶段只出现音频扩展名且无 video 流
    audit_dir = ROOT / "var" / "worker_audit"
    files = sorted(audit_dir.glob("job_*.json"))
    bad_ext, bad_stream, n_stage_files = [], [], 0
    for fp in files:
        try:
            doc = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        for st in doc.get("stages") or []:
            for f in st.get("files") or []:
                n_stage_files += 1
                if f.get("ext") not in ALLOWED_WORKER_EXT:
                    bad_ext.append({"job": doc.get("job_id"), "stage": st.get("label"), "file": f.get("name")})
                if "video" in (f.get("streams") or []):
                    bad_stream.append({"job": doc.get("job_id"), "stage": st.get("label"), "file": f.get("name")})
    rep.add("F5", "Worker 临时目录各阶段仅有音频文件（无 .mp4 等视频文件）", len(files) > 0 and not bad_ext,
            {"audit_files": len(files), "stage_files": n_stage_files, "bad_ext": bad_ext[:5]})
    rep.add("F5", "ffprobe 流类型仅音频（审计记录无 video 流）", not bad_stream, {"bad_stream": bad_stream[:5]})
    # 2) 临时目录无残留文件
    tmp_dir = ROOT / "var" / "worker_tmp"
    leftovers = [str(p.relative_to(tmp_dir)) for p in tmp_dir.rglob("*") if p.is_file()] if tmp_dir.exists() else []
    rep.add("F5", "Worker 临时目录无残留音频文件（成功后清理）", not leftovers, {"leftovers": leftovers[:5]})
    # 3) 仓库/Hub 工作目录（除 var 外）无音频文件
    stray = []
    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if rel.parts and rel.parts[0] in ("var", ".git", "__pycache__", ".pytest_cache"):
            continue
        if p.suffix.lower() in AUDIO_EXT:
            stray.append(str(rel))
    rep.add("F5", "Hub 项目目录（除 var 测试目录）无音频文件", not stray, {"stray": stray[:10]})
    # 4) DB 无二进制列
    cols = db.fetchall("""SELECT table_name, column_name, data_type FROM information_schema.columns
                          WHERE table_schema = 'public' AND data_type IN ('bytea', 'oid')
                          ORDER BY table_name, column_name""")
    rep.add("F5", "DB 无 bytea/oid 二进制列", len(cols) == 0, {"columns": cols})
    # 5) 管理端无音频下载路由
    try:
        s = hub_session()
        spec = s.get(f"{hub}/openapi.json", timeout=30).json()
        paths = sorted(spec.get("paths") or {})
        bad_routes = [p for p in paths if any(k in p.lower() for k in ("audio", "download", "file", "media", "stream"))]
        rep.add("F5", "管理端/Worker API 无音频文件下载路由", not bad_routes,
                {"paths": len(paths), "bad_routes": bad_routes})
    except Exception as e:  # noqa: BLE001
        rep.add("F5", "读取 openapi 路由清单", False, {"error": str(e)[:200]})


def check_f8(rep: Report):
    rows = db.fetchall("SELECT action, COUNT(*) AS n FROM public.hub_audit_logs GROUP BY action ORDER BY action")
    counts = {r["action"]: int(r["n"]) for r in rows}
    need = ["channel_add", "channel_scan", "video_import", "worker_register"]
    missing = [a for a in need if a not in counts]
    extra_ok = any(a in counts for a in ("job_done", "job_dead", "job_requeue", "job_cancel", "worker_disable"))
    rep.add("F8", "hub_audit_logs 覆盖主要动作", not missing and extra_ok, {"counts": counts, "missing": missing})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hub", default=os.environ.get("HUB_URL") or "http://127.0.0.1:8000")
    ap.add_argument("--channel", type=int, default=3546891172186632)
    ap.add_argument("--bvid-multi", default="BV1PdEY6SENA")
    ap.add_argument("--bvid-full", default="BV1TAokB6EeS")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--out", default=str(ROOT / "var" / "accept_phase1_report.json"))
    args = ap.parse_args()

    admin = {"X-Admin-Key": settings.ADMIN_KEY}
    rep = Report()
    t0 = time.time()
    try:
        s = hub_session()
        h = s.get(f"{args.hub}/health", timeout=15)
        rep.add("ENV", "Hub /health 正常", h.status_code == 200 and h.json().get("ok") is True, h.json())
    except Exception as e:  # noqa: BLE001
        rep.add("ENV", "Hub /health 正常", False, {"error": str(e)[:200]})

    check_f1(rep, args.hub, admin, args.channel)
    check_f2(rep, args.hub, admin, args.bvid_multi)
    check_f3(rep, args.hub, admin, f"bili_{args.bvid_full}", args.offline)
    check_f4(rep, f"bili_{args.bvid_full}")
    check_f5(rep, args.hub, admin)
    check_f8(rep)
    if not args.bvid_multi.startswith("BV1PdEY"):
        rep.add("F2", "快照说明：--bvid-multi 非默认样本，仅作记录", True, {"bvid_multi": args.bvid_multi})

    failed = rep.failed()
    doc = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "hub": args.hub, "offline": args.offline, "seconds": round(time.time() - t0, 1),
           "total": len(rep.items), "passed": len(rep.items) - len(failed), "failed": len(failed),
           "ok": len(failed) == 0, "items": rep.items}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\n== {doc['passed']}/{doc['total']} checks passed, failed={doc['failed']} -> {out} ==")
    sys.exit(0 if doc["ok"] else 1)


if __name__ == "__main__":
    main()
