"""B 站 Web API 封装：WBI 签名、UP 主投稿全量翻页、视频详情、playurl 音频直链、分片下载音频。

Hub（扫描/探测）与 Worker（下载音频）共用本模块；只做元数据与音频流，不涉及视频画面。
"""
from __future__ import annotations

import hashlib
import os
import random
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
# App 端投稿列表接口（Web WBI 空间接口对机房/部分出口 IP 恒返回 HTTP 412 时的回退）
APP_UA = ("Mozilla/5.0 BiliDroid/6.0.0 (bbcallen@gmail.com) os/android model=Pixel6 "
          "mobi_app=android build=6020000 osver=12 sdk=31 network=wifi")
APP_KEY = "1d8b6e7d45233436"
APP_SECRET = "560c52ccd288fed045859ed18bffd973"
APP_ARCHIVE_CURSOR_URL = "https://app.bilibili.com/x/v2/space/archive/cursor"
APP_PS_MAX = 20
WBI_MIXIN_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9,
                 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1,
                 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52]
BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
AV_RE = re.compile(r"av(\d+)", re.I)
MID_RE = re.compile(r"space\.bilibili\.com/(\d+)")


def apply_proxy_env(proxy: str):
    """把代理写入进程环境（部分运行环境会用环境代理覆盖 session 级代理，必须显式设置）。"""
    proxy = (proxy or "").strip()
    if not proxy:
        return
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ[k] = proxy
    hosts = [x.strip() for x in (os.environ.get("NO_PROXY") or "").split(",") if x.strip()]
    for h in ("127.0.0.1", "localhost", "::1"):
        if h not in hosts:
            hosts.append(h)
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(hosts)
    os.environ.pop("ALL_PROXY", None)


class BiliError(RuntimeError):
    def __init__(self, code, message, stage="bili"):
        super().__init__(f"{stage} code={code} {message}")
        self.code, self.message, self.stage = code, message, stage


def space_mid(url: str) -> str:
    m = MID_RE.search(str(url or ""))
    return m.group(1) if m else ""


def extract_bvid(text: str) -> str:
    m = BV_RE.search(str(text or ""))
    return m.group(0) if m else ""


def canonical_video_url(bvid: str) -> str:
    return f"https://www.bilibili.com/video/{bvid}/"


def canonical_space_url(mid) -> str:
    return f"https://space.bilibili.com/{mid}"


class BiliClient:
    """匿名可用的 B 站客户端：spi 拿 buvid3/4 绕过空间接口的 -352 风控校验。"""

    def __init__(self, proxy: str = "", cookie: str = "", timeout: int = 15):
        self.timeout = timeout
        self.proxy = (proxy or "").strip()
        self.extra_cookie = (cookie or "").strip()
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Origin": "https://www.bilibili.com",
        })
        if self.proxy:
            apply_proxy_env(self.proxy)
            self.s.proxies = {"http": self.proxy, "https": self.proxy}
        else:
            # 直连模式必须忽略进程环境代理：同进程内 TG/HF 上传会把环境代理写成 socks（VPS 出口），
            # B 站接口走该出口会返回 412 风控
            self.s.trust_env = False
        self._mixin = ""
        self._mixin_ts = 0.0
        self._fingerprinted = False

    # ---------- 基础 ----------
    def _get(self, url, params=None, headers=None, timeout=None, allow_redirects=True):
        h = {"Referer": "https://www.bilibili.com/"}
        if headers:
            h.update(headers)
        r = self.s.get(url, params=params, headers=h, timeout=timeout or self.timeout,
                       allow_redirects=allow_redirects)
        if r.status_code == 412 and "finger/spi" not in url:
            # 部分出口 IP（VPS/机房）不带匿名指纹 Cookie 时接口直接 412；取一次 buvid3/4 后重试
            self.ensure_fingerprint(force=True)
            r = self.s.get(url, params=params, headers=h, timeout=timeout or self.timeout,
                           allow_redirects=allow_redirects)
        return r

    def _json(self, r):
        try:
            return r.json()
        except Exception:
            raise BiliError(-1, f"非 JSON 响应 HTTP {r.status_code}: {r.text[:120]!r}", "http")

    def ensure_fingerprint(self, force=False):
        """取 buvid3 / buvid4（匿名设备指纹）并挂到会话 Cookie。"""
        if self._fingerprinted and not force:
            return
        try:
            d = self._get("https://api.bilibili.com/x/frontend/finger/spi", timeout=10)
            data = (d.json() or {}).get("data") or {}
            if data.get("b_3"):
                self.s.cookies.set("buvid3", data["b_3"], domain=".bilibili.com")
                self.s.cookies.set("buvid4", data.get("b_4", ""), domain=".bilibili.com")
                self.s.cookies.set("b_nut", str(int(time.time())), domain=".bilibili.com")
        except Exception:
            pass
        self._fingerprinted = True

    def mixin_key(self, force=False) -> str:
        now = time.time()
        if not force and self._mixin and now - self._mixin_ts < 3600:
            return self._mixin
        self.ensure_fingerprint()
        j = self._json(self._get("https://api.bilibili.com/x/web-interface/nav", timeout=12))
        wbi = ((j.get("data") or {}).get("wbi_img") or {})
        img = (wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
        sub = (wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
        orig = img + sub
        if len(orig) < 64:
            raise BiliError(-1, "nav 未返回 wbi_img", "wbi")
        self._mixin = "".join(orig[i] for i in WBI_MIXIN_TAB if i < len(orig))[:32]
        self._mixin_ts = now
        return self._mixin

    def wbi_sign(self, params: dict, mixin: str | None = None) -> dict:
        mixin = mixin or self.mixin_key()
        p = {k: v for k, v in params.items() if k not in ("wts", "w_rid")}
        p["wts"] = int(time.time())
        p = dict(sorted(p.items()))
        clean = {k: "".join(ch for ch in str(v) if ch not in "!'()*") for k, v in p.items()}
        query = urllib.parse.urlencode(clean)
        p["w_rid"] = hashlib.md5((query + mixin).encode("utf-8")).hexdigest()
        return p

    # ---------- 频道列表（全量翻页） ----------
    def space_video_page(self, mid, pn: int = 1, ps: int = 50, order: str = "pubdate") -> dict:
        """取某一页投稿；-352 风控时重建指纹并重试。返回 {total, vlist}。"""
        last = None
        for attempt in range(4):
            if attempt:
                time.sleep(1.5 + attempt * 1.5)
                self.ensure_fingerprint(force=True)
                self.mixin_key(force=True)
            params = {"mid": str(mid), "ps": ps, "pn": pn, "tid": 0, "order": order,
                      "platform": "web", "web_location": 1550101}
            signed = self.wbi_sign(params)
            r = self._get("https://api.bilibili.com/x/space/wbi/arc/search", params=signed,
                          headers={"Referer": f"https://space.bilibili.com/{mid}",
                                   "Origin": "https://space.bilibili.com"})
            j = self._json(r)
            code = j.get("code")
            if code == 0:
                data = j.get("data") or {}
                page = data.get("page") or {}
                vlist = ((data.get("list") or {}).get("vlist")) or []
                return {"total": int(page.get("count") or 0), "ps": int(page.get("ps") or ps),
                        "vlist": vlist}
            last = BiliError(code, j.get("message", ""), "space")
            if code not in (-352, -412, -799):
                break
        raise last or BiliError(-1, "space 列表失败", "space")

    def list_space_videos(self, mid, max_count: int = 0, page_size: int = 50,
                          delay=(1.2, 2.6), max_pages: int = 200, log=None):
        """翻页取该 UP 主全部投稿。

        返回 dict: {total, videos:[{bvid,title,length,...,duration?}], pages_fetched}
        max_count>0 时只取前 max_count 条（仍翻页到够数为止）。
        先走 Web WBI 空间接口；该接口对机房/部分出口 IP 返回 HTTP 412 / -352 等风控时，
        回退到 App 端投稿接口（appkey 签名 + aid 游标翻页）。
        """
        try:
            return self._list_space_web(mid, max_count=max_count, page_size=page_size,
                                        delay=delay, max_pages=max_pages, log=log)
        except Exception as e:  # noqa: BLE001
            if log:
                log(f"scan mid={mid} web 空间接口失败({type(e).__name__}: {str(e)[:160]})，回退 App 投稿接口")
            return self._list_space_app(mid, max_count=max_count, delay=delay,
                                        max_pages=max_pages, log=log)

    def _list_space_web(self, mid, max_count: int = 0, page_size: int = 50,
                        delay=(1.2, 2.6), max_pages: int = 200, log=None):
        videos, seen = [], set()
        pages_fetched, total = 0, 0
        for pn in range(1, max_pages + 1):
            page = self.space_video_page(mid, pn=pn, ps=page_size)
            pages_fetched += 1
            total = page["total"]
            vlist = page["vlist"]
            for v in vlist:
                bv = str(v.get("bvid") or "").strip()
                if not bv or bv in seen:
                    continue
                seen.add(bv)
                videos.append(v)
                if max_count and len(videos) >= max_count:
                    break
            if log:
                log(f"scan mid={mid} page={pn} got={len(vlist)} total={total} collected={len(videos)}")
            if not vlist or len(vlist) < page_size:
                break
            if total and len(videos) >= total:
                break
            if max_count and len(videos) >= max_count:
                break
            time.sleep(random.uniform(delay[0], delay[1]))
        return {"total": total, "videos": videos, "pages_fetched": pages_fetched}

    # ---------- App 端投稿列表（Web 412 回退） ----------
    def app_sign(self, params: dict) -> dict:
        """App 接口签名：md5(urlencode(sorted(参数+appkey+ts)) + APP_SECRET)。"""
        p = {k: str(v) for k, v in params.items()}
        p["appkey"] = APP_KEY
        p["ts"] = str(int(time.time()))
        query = urllib.parse.urlencode(sorted(p.items()))
        p["sign"] = hashlib.md5((query + APP_SECRET).encode("utf-8")).hexdigest()
        return p

    @staticmethod
    def _app_item_to_video(it: dict) -> dict:
        """App item 映射为与 Web vlist 字段对齐的结构（duration 毫秒→秒，ctime→pubdate）。"""
        dur_ms = int(it.get("duration") or 0)
        cover = str(it.get("cover") or "")
        if cover.startswith("http://"):
            cover = "https://" + cover[len("http://"):]
        try:
            aid = int(it.get("param") or it.get("aid") or 0) or None
        except (TypeError, ValueError):
            aid = None
        return {
            "bvid": str(it.get("bvid") or "").strip(),
            "aid": aid,
            "title": str(it.get("title") or ""),
            "author": str(it.get("author") or ""),
            "pic": cover,
            "duration": dur_ms // 1000 if dur_ms > 0 else 0,
            "length": "",
            "pubdate": int(it.get("ctime") or 0) or None,
            "tname": str(it.get("tname") or ""),
            "videos": int(it.get("videos") or 0),
            "description": str(it.get("desc") or ""),
        }

    def space_archive_cursor_page(self, mid, aid=None, ps: int = APP_PS_MAX,
                                  order: str = "pubdate") -> dict:
        """App 端一页投稿（游标：上一页最后一条的 aid 作为下一页起点）。

        返回 {total, has_next, items:[vlist 兼容结构], last_aid}。
        """
        ps = max(1, min(int(ps or APP_PS_MAX), APP_PS_MAX))
        params = {"build": "6020000", "mobi_app": "android", "platform": "android",
                  "vmid": str(mid), "ps": str(ps), "order": order}
        if aid:
            params["aid"] = str(aid)
        r = self._get(APP_ARCHIVE_CURSOR_URL, params=self.app_sign(params),
                      headers={"User-Agent": APP_UA, "Referer": "https://www.bilibili.com/"})
        j = self._json(r)
        code = j.get("code")
        if code != 0:
            raise BiliError(code, j.get("message", ""), "space-app")
        data = j.get("data") or {}
        items = [self._app_item_to_video(x) for x in (data.get("item") or [])]
        last_aid = None
        if items:
            last_aid = items[-1].get("aid")
        return {"total": int(data.get("count") or 0), "has_next": bool(data.get("has_next")),
                "items": items, "last_aid": last_aid}

    def _list_space_app(self, mid, max_count: int = 0, delay=(1.2, 2.6),
                        max_pages: int = 200, log=None):
        videos, seen = [], set()
        pages_fetched, total, aid = 0, 0, None
        for page_no in range(1, max_pages + 1):
            page = self.space_archive_cursor_page(mid, aid=aid, ps=APP_PS_MAX)
            pages_fetched += 1
            total = page["total"] or total
            items = page["items"]
            for v in items:
                bv = str(v.get("bvid") or "").strip()
                if not bv or bv in seen:
                    continue
                seen.add(bv)
                videos.append(v)
                if max_count and len(videos) >= max_count:
                    break
            if log:
                log(f"scan mid={mid} page={page_no} src=app got={len(items)} total={total} collected={len(videos)}")
            if not items or not page["has_next"] or not page["last_aid"]:
                break
            if total and len(videos) >= total:
                break
            if max_count and len(videos) >= max_count:
                break
            aid = page["last_aid"]
            time.sleep(random.uniform(delay[0], delay[1]))
        return {"total": total, "videos": videos, "pages_fetched": pages_fetched}

    # ---------- 视频详情 ----------
    def view(self, bvid: str) -> dict:
        self.ensure_fingerprint()
        j = self._json(self._get("https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid},
                                 timeout=max(self.timeout, 12)))
        code = j.get("code")
        if code != 0:
            msg = j.get("message", "")
            if code in (62002, 62004, -404):
                raise BiliError("VIDEO_NOT_FOUND", msg, "view")
            raise BiliError(code, msg, "view")
        return j.get("data") or {}

    # ---------- 音频流 ----------
    def playurl_audio(self, bvid: str, cid: int) -> dict:
        """取该分 P 的最佳音频流（DASH）。返回 {url, backup_urls, bandwidth, mime, codecs}。"""
        self.ensure_fingerprint()
        params = {"bvid": bvid, "cid": cid, "fnval": 16, "fourk": 1, "qn": 0, "fnver": 0}
        j = self._json(self._get("https://api.bilibili.com/x/player/playurl", params=params,
                                 headers={"Referer": f"https://www.bilibili.com/video/{bvid}/"}))
        code = j.get("code")
        if code != 0:
            msg = j.get("message", "")
            if code in (-10403, 87007, 87008):
                raise BiliError("BILI_PRIVILEGE", msg, "playurl")
            raise BiliError(code, msg, "playurl")
        data = j.get("data") or {}
        dash = data.get("dash") or {}
        audios = dash.get("audio") or []
        if not audios:
            raise BiliError("NO_AUDIO_STREAM", "playurl 未返回音频流（可能需要登录或视频无音轨）", "playurl")
        # 优先 mp4/m4a 且码率最高
        def score(a):
            mime = str(a.get("mimeType") or a.get("mime_type") or "")
            return (1 if "mp4" in mime else 0, int(a.get("bandwidth") or 0))
        best = sorted(audios, key=score, reverse=True)[0]
        urls = [best.get("baseUrl") or best.get("base_url") or ""]
        urls += list(best.get("backupUrl") or best.get("backup_url") or [])
        urls = [u for u in urls if u]
        if not urls:
            raise BiliError("NO_AUDIO_URL", "playurl 音频流缺少 URL", "playurl")
        return {"url": urls[0], "backup_urls": urls[1:],
                "bandwidth": int(best.get("bandwidth") or 0),
                "mime": best.get("mimeType") or best.get("mime_type") or "",
                "codecs": best.get("codecs") or "", "cid": cid, "bvid": bvid}

    def download_audio(self, bvid: str, cid: int, dest_path: str, workers: int = 4,
                       chunk_bytes: int = 2 * 1024 * 1024, max_retries: int = 3,
                       info: dict | None = None, log=None, progress=None) -> dict:
        """只下载音频流到 dest_path。Range 分片 + 多路并发 + 单片重试 + backup url 兜底。"""
        info = info or self.playurl_audio(bvid, cid)
        referer = f"https://www.bilibili.com/video/{bvid}/"
        headers = {"Referer": referer, "Origin": "https://www.bilibili.com", "User-Agent": UA}
        urls = [info["url"]] + list(info.get("backup_urls") or [])
        last_err = None

        for url_index, url in enumerate(urls):
            try:
                total = self._probe_total(url, headers)
                if total <= 0:
                    # 服务器不支持 Range 或未给长度：整文件流式下载
                    self._stream_to_file(url, headers, dest_path, timeout=600)
                    out = os.path.getsize(dest_path)
                    return {"path": dest_path, "size": out, "url_index": url_index,
                            "bandwidth": info.get("bandwidth"), "mime": info.get("mime")}
                if total <= chunk_bytes:
                    chunks = [(0, total - 1)]
                else:
                    chunks = [(s, min(s + chunk_bytes - 1, total - 1))
                              for s in range(0, total, chunk_bytes)]
                if log:
                    log(f"audio stream size={total} chunks={len(chunks)} workers={workers} url#{url_index}")
                part_dir = dest_path + ".parts"
                os.makedirs(part_dir, exist_ok=True)

                def fetch(idx_range):
                    idx, (start, end) = idx_range
                    part = os.path.join(part_dir, f"{idx:05d}.part")
                    want = end - start + 1
                    if os.path.exists(part) and os.path.getsize(part) == want:
                        return part
                    err = None
                    for attempt in range(max_retries):
                        try:
                            r = self.s.get(url, headers={**headers, "Range": f"bytes={start}-{end}"},
                                           timeout=60, stream=True)
                            if r.status_code not in (200, 206):
                                raise RuntimeError(f"HTTP {r.status_code}")
                            with open(part + ".tmp", "wb") as f:
                                for b in r.iter_content(256 * 1024):
                                    if b:
                                        f.write(b)
                            r.close()
                            got = os.path.getsize(part + ".tmp")
                            if got != want:
                                raise RuntimeError(f"size mismatch {got}/{want}")
                            os.replace(part + ".tmp", part)
                            return part
                        except Exception as e:  # noqa
                            err = e
                            time.sleep(1.5 * (attempt + 1))
                    raise RuntimeError(f"chunk {idx} failed: {err}")

                done = 0
                with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                    futures = [ex.submit(fetch, (i, rg)) for i, rg in enumerate(chunks)]
                    for fut in futures:
                        fut.result()
                        done += 1
                        if progress:
                            progress(done, len(chunks))

                with open(dest_path, "wb") as out_f:
                    for i in range(len(chunks)):
                        part = os.path.join(part_dir, f"{i:05d}.part")
                        with open(part, "rb") as pf:
                            while True:
                                b = pf.read(1024 * 1024)
                                if not b:
                                    break
                                out_f.write(b)
                for i in range(len(chunks)):
                    try:
                        os.remove(os.path.join(part_dir, f"{i:05d}.part"))
                    except OSError:
                        pass
                try:
                    os.rmdir(part_dir)
                except OSError:
                    pass
                got = os.path.getsize(dest_path)
                if got != total:
                    raise RuntimeError(f"audio size mismatch {got}/{total}")
                return {"path": dest_path, "size": got, "url_index": url_index,
                        "bandwidth": info.get("bandwidth"), "mime": info.get("mime")}
            except Exception as e:  # noqa
                last_err = e
                if log:
                    log(f"audio download url#{url_index} failed: {type(e).__name__}: {str(e)[:180]}")
                continue
        raise BiliError("DL_FAILED", f"音频下载失败: {type(last_err).__name__}: {str(last_err)[:200]}", "download")

    def _probe_total(self, url, headers) -> int:
        try:
            r = self.s.get(url, headers={**headers, "Range": "bytes=0-0"}, timeout=30, stream=True)
            r.close()
            if r.status_code == 206:
                cr = r.headers.get("Content-Range", "")
                m = re.search(r"/(\d+)$", cr)
                if m:
                    return int(m.group(1))
            if r.status_code == 200 and r.headers.get("Content-Length"):
                return int(r.headers["Content-Length"])
        except Exception:
            pass
        return 0

    def _stream_to_file(self, url, headers, dest, timeout=600):
        r = self.s.get(url, headers=headers, timeout=timeout, stream=True)
        r.raise_for_status()
        with open(dest, "wb") as f:
            for b in r.iter_content(256 * 1024):
                if b:
                    f.write(b)
