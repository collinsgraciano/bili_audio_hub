"""Telegram Bot 池：多 Bot 轮换、单 Bot 最小间隔、429 冷却换 Bot、sendAudio 返回 file_id。

移植自 aduio-book-df.ipynb 的 BotPool，去掉写死环境变量，改为显式配置。
"""
from __future__ import annotations

import os
import re
import threading
import time

import requests

_TOKEN_RE = re.compile(r"(bot\d+:)[A-Za-z0-9_\-]+")


def _safe(text: str) -> str:
    """日志脱敏：去掉 requests 异常 URL 中可能携带的 Bot Token。"""
    return _TOKEN_RE.sub(r"\1***", str(text or ""))[:300]


class TgError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class BotPool:
    def __init__(self, tokens: list[str], api_base: str = "https://api.telegram.org",
                 proxy: str = "", min_interval: float = 3.0, max_retries: int = 5,
                 timeout=300.0, log=None):
        self.api_base = (api_base or "https://api.telegram.org").rstrip("/")
        self.min_interval = float(min_interval or 0)
        self.max_retries = int(max_retries or 5)
        # 注意：socks 隧道下 requests 的 (connect, read) 元组会让大文件上传按连接超时判定写超时，
        # 这里统一用标量超时（覆盖连接/写/读）；大文件（≤50MB，实测 ~180kB/s）上传耗时可 > 60s
        self.timeout = float(timeout[1] if isinstance(timeout, (tuple, list)) else timeout)
        self.log = log or (lambda msg: None)
        self._lock = threading.Lock()
        self.s = requests.Session()
        if proxy:
            try:
                from .bili_api import apply_proxy_env
            except Exception:  # noqa: BLE001
                apply_proxy_env = None
            if apply_proxy_env:
                apply_proxy_env(proxy)
            self.s.proxies = {"http": proxy, "https": proxy}
        self.bots: list[dict] = []
        for t in tokens:
            t = str(t or "").strip()
            if not t or ":" not in t:
                continue
            try:
                bid = int(t.split(":", 1)[0])
            except ValueError:
                continue
            self.bots.append({"id": bid, "token": t, "last_used": 0.0, "cooldown_until": 0.0,
                              "dead": False, "ok": 0, "err": 0, "n429": 0})
        if not self.bots:
            raise TgError("TG_AUTH", "没有可用的 Bot Token")

    # ---------- 池状态 ----------
    def _alive(self) -> list[dict]:
        return [b for b in self.bots if not b["dead"]]

    def _pick(self) -> dict | None:
        with self._lock:
            alive = self._alive()
            if not alive:
                return None
            now = time.time()
            ready = [b for b in alive if b["cooldown_until"] <= now]
            if not ready:
                wait = min(b["cooldown_until"] for b in alive) - now
                wait = max(0.0, min(wait, 15.0))
            else:
                wait = 0.0
            if wait > 0:
                time.sleep(wait)
                now = time.time()
                ready = [b for b in alive if b["cooldown_until"] <= now]
                if not ready:
                    ready = alive
            bot = min(ready, key=lambda b: b["last_used"])
            gap = self.min_interval - (now - bot["last_used"])
            if gap > 0:
                time.sleep(gap)
            bot["last_used"] = time.time()
            return bot

    def stats(self) -> dict:
        return {"bots": len(self.bots), "alive": len(self._alive()),
                "ok": sum(b["ok"] for b in self.bots), "err": sum(b["err"] for b in self.bots),
                "n429": sum(b["n429"] for b in self.bots)}

    def _url(self, bot: dict, method: str) -> str:
        return f"{self.api_base}/bot{bot['token']}/{method}"

    # ---------- getMe / getFile ----------
    def get_me(self, bot: dict | None = None) -> dict:
        bot = bot or self._pick()
        if not bot:
            raise TgError("TG_AUTH", "所有 Bot 均不可用")
        try:
            r = self.s.get(self._url(bot, "getMe"), timeout=30)
            j = r.json()
        except Exception as e:  # noqa: BLE001
            raise TgError("TG_NET", _safe(f"getMe 网络异常: {type(e).__name__}: {str(e)[:120]}")) from e
        if not j.get("ok"):
            raise TgError("TG_AUTH", f"getMe 失败: {j.get('description')}")
        return j["result"]

    def get_file(self, file_id: str, bot_user_id: int | None = None) -> dict:
        """按 telegram_bot_user_id 选对 Bot 调 getFile；未指定时用任意可用 Bot。"""
        candidates = []
        if bot_user_id is not None:
            candidates = [b for b in self.bots if int(b["id"]) == int(bot_user_id) and not b["dead"]]
        if not candidates:
            bot = self._pick()
            candidates = [bot] if bot else []
        last = None
        for b in candidates:
            try:
                r = self.s.get(self._url(b, "getFile"), params={"file_id": file_id}, timeout=30)
                j = r.json()
            except Exception as e:  # noqa: BLE001
                last = TgError("TG_NET", f"getFile 网络异常: {type(e).__name__}")
                continue
            if j.get("ok"):
                return j["result"]
            last = TgError("TG_AUTH", f"getFile 失败: {j.get('description')}")
        raise last or TgError("TG_AUTH", "getFile 失败：无可用 Bot")

    # ---------- sendAudio ----------
    def send_audio(self, chat_id, file_path: str, caption: str = "", duration: int | None = None,
                   title: str = "", performer: str = "", filename: str | None = None) -> dict:
        attempts = 0
        last_code, last_msg = "TG_NET", ""
        with open(file_path, "rb") as fh:
            blob = fh.read()  # 本地小文件（≤50MB）一次读入，避免多 Bot 重试时重复读盘
        fname = filename or os.path.basename(file_path)
        while attempts < self.max_retries:
            bot = self._pick()
            if not bot:
                raise TgError("TG_AUTH", "所有 Bot 均不可用（Token 失效或被移除）")
            attempts += 1
            data = {"chat_id": str(chat_id), "caption": (caption or "")[:1024]}
            if duration:
                data["duration"] = str(int(duration))
            if title:
                data["title"] = title[:64]
            if performer:
                data["performer"] = performer[:64]
            try:
                r = self.s.post(self._url(bot, "sendAudio"), data=data,
                                files={"audio": (fname, blob, "audio/mpeg")}, timeout=self.timeout)
                try:
                    j = r.json()
                except Exception:  # noqa: BLE001
                    j = {"ok": False, "description": f"HTTP {r.status_code}: {r.text[:120]}"}
            except Exception as e:  # noqa: BLE001
                last_code, last_msg = "TG_NET", _safe(f"{type(e).__name__}: {str(e)[:160]}")
                bot["err"] += 1
                self.log(f"tg sendAudio bot {bot['id']} network error: {last_msg}")
                time.sleep(1.5 * attempts)
                continue
            if j.get("ok"):
                res = j["result"]
                bot["ok"] += 1
                audio = res.get("audio") or {}
                fid = audio.get("file_id") or (res.get("document") or {}).get("file_id")
                if not fid:
                    last_code, last_msg = "TG_SEND_FAILED", "sendAudio 返回缺少 file_id"
                    bot["err"] += 1
                    continue
                return {"file_id": fid, "file_unique_id": audio.get("file_unique_id"),
                        "message_id": res.get("message_id"), "bot_id": int(bot["id"]),
                        "bot_user_id": int(bot["id"]), "bot_username": None}
            code = int(j.get("error_code") or r.status_code or 0)
            desc = str(j.get("description") or "")
            low = desc.lower()
            if code == 429:
                ra = int(((j.get("parameters") or {}).get("retry_after")) or 5)
                bot["n429"] += 1
                bot["cooldown_until"] = time.time() + ra + 1
                last_code, last_msg = "TG_429", f"rate limited retry_after={ra}"
                self.log(f"tg sendAudio bot {bot['id']} 429 retry_after={ra} -> cooldown & rotate")
                continue
            if code in (401, 404) or "unauthorized" in low:
                bot["dead"] = True
                bot["err"] += 1
                last_code, last_msg = "TG_AUTH", f"bot {bot['id']} 失效: {desc[:100]}"
                self.log(f"tg bot {bot['id']} disabled: {desc[:100]}")
                continue
            if code == 413 or "too big" in low or "too large" in low or "request entity" in low:
                raise TgError("TG_TOO_LARGE", f"{desc[:160]} (size={len(blob)})")
            if code in (400, 403) and any(k in low for k in ("chat not found", "not enough rights", "chat_id", "have no rights", "bot was blocked")):
                raise TgError("TG_SEND_FAILED", f"{desc[:160]}")
            if code >= 500:
                last_code, last_msg = "TG_5XX", f"HTTP {code}: {desc[:120]}"
            else:
                last_code, last_msg = "TG_SEND_FAILED", f"HTTP {code}: {desc[:160]}"
            bot["err"] += 1
            self.log(f"tg sendAudio bot {bot['id']} failed: {last_code} {last_msg}")
            time.sleep(1.5 * attempts)
        raise TgError(last_code, f"sendAudio 重试 {attempts} 次仍失败: {last_msg}")
