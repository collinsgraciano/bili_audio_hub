"""Worker 主循环：线程槽 + 心跳续租 + 只下音频 → DeepFilter → mp3 → [切片] → HF → TG → 回报。"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, audio, env
from .bili_api import BiliClient, BiliError
from .client import HubClient, HubError, LeaseLost
from .hf import HfError, HfUploader
from .tg import BotPool, TgError

MEDIA_EXT = (".m4a", ".mp3", ".wav", ".aac", ".ogg", ".flac", ".opus",
             ".mp4", ".mkv", ".webm", ".flv", ".ts", ".m4s", ".mov", ".avi")
# 本地文件清理：worker_audit 只保留最近 N 个任务审计 JSON；启动时清理超过 24h 的遗留任务临时目录
AUDIT_KEEP_FILES = 200
STALE_TMP_SECONDS = 24 * 3600


class JobFailed(Exception):
    def __init__(self, outcome: str, stage: str, code: str, message: str):
        super().__init__(f"{outcome} {stage}/{code}: {message}")
        self.outcome = outcome  # retryable | fatal
        self.stage = stage
        self.code = code
        self.message = message


def tg_caption(bvid: str, chapter_name: str, book_name: str) -> str:
    s = f"bili_{bvid} · {chapter_name} · {book_name}"
    return " ".join(s.split())[:200]


class Worker:
    def __init__(self, hub_url: str, bootstrap_key: str, slots: int = 2, runtime: str = "local",
                 display_name: str = "", proxy: str = "", local: bool = False,
                 tmp_dir: str | None = None, audit_dir: str | None = None,
                 df_bin: str | None = None, ffmpeg_bin: str | None = None, ffprobe_bin: str | None = None,
                 poll_interval: float = 2.0, idle_exit: int = 0, max_jobs: int = 0, keep_tmp: bool = False,
                 heartbeat_override: float | None = None, job_timeout: int | None = None,
                 bili_cookie: str | None = None, log_fn=None):
        self.hub_url = hub_url.rstrip("/")
        self.bootstrap_key = bootstrap_key
        self.slots = max(1, int(slots))
        self.runtime = runtime
        self.display_name = display_name or f"{runtime}-{os.environ.get('COMPUTERNAME') or os.environ.get('HOSTNAME') or 'host'}"
        self.proxy = (proxy or "").strip()
        # Bilibili 下载走独立代理（默认直连）：VPS 出口 IP 会被 B 站 412 风控，不能复用 TG/HF 的代理
        self.bili_proxy = (env.env("BILI_PROXY", "") or "").strip()
        self.local = bool(local)
        self.tmp_root = Path(tmp_dir or (env.ROOT / "var" / "worker_tmp")).resolve()
        self.audit_dir = Path(audit_dir or (env.ROOT / "var" / "worker_audit")).resolve()
        self._df_bin_arg = df_bin or ""
        self.ffmpeg = ffmpeg_bin or env.env("FFMPEG_BIN", "ffmpeg")
        self.ffprobe = ffprobe_bin or env.env("FFPROBE_BIN", "ffprobe")
        self.poll_interval = float(poll_interval or 2.0)
        self.idle_exit = int(idle_exit or 0)
        self.max_jobs = int(max_jobs or 0)
        self.keep_tmp = bool(keep_tmp)
        self.heartbeat_override = heartbeat_override
        self.job_timeout_override = job_timeout
        self.bili_cookie = bili_cookie if bili_cookie is not None else env.env("BILI_COOKIE", "")
        self._log_fn = log_fn

        self.client = HubClient(self.hub_url)
        self.worker_id = ""
        self.stop = threading.Event()
        # 心跳只在 _hb_stop 置位后停（槽位线程全部退出才算收尾完成）；stop 只表示「不再领新任务」，
        # 收到 SIGINT 进入 drain 时仍要继续续租，避免「心跳停了但 DF 还在跑」→ 租约 180s 后被回收重做。
        self._hb_stop = threading.Event()
        self._lock = threading.Lock()
        self._active: dict[int, dict] = {}
        self.jobs_done = 0

        # 以下在 start() 中初始化
        self.cfg: dict = {}
        self.tg: BotPool | None = None
        self.hf: HfUploader | None = None
        self.tg_chat_id = ""
        self.df_bin = ""
        self.df_required = True
        self.bitrate = "64k"
        self.seg_target = 3600
        self.split_mb = 45
        self.split_seconds = 5400
        self.heartbeat_interval = 15.0
        self.lease_seconds = 180
        self.job_timeout = 3600
        self.df_timeout = 5400

    # ────────────────────────── 基础设施 ──────────────────────────
    def _log(self, msg: str):
        line = f"[{datetime.now().strftime('%H:%M:%S')}][{self.worker_id or 'worker'}] {msg}"
        if self._log_fn:
            self._log_fn(line)
        else:
            print(line, flush=True)

    def start(self):
        if self.local:
            env.load_env_file()
        reg = self.client.register(
            self.bootstrap_key, self.display_name, runtime=self.runtime, version=__version__,
            capabilities={"slots": self.slots, "pod": os.environ.get("COLAB_RELEASE_TAG", "")}, slots=self.slots,
        )
        self.worker_id = reg["worker_id"]
        cfg = env.local_worker_config() if self.local else self.client.config()
        self.cfg = cfg or {}
        if not self.proxy:
            self.proxy = env.env("WORKER_PROXY", "") or (env.env("TEST_PROXY", "") if self.local else "")
        tgc = self.cfg.get("tg") or {}
        hfc = self.cfg.get("hf") or {}
        lim = self.cfg.get("limits") or {}
        self.tg_chat_id = str(tgc.get("chat_id") or "")
        tokens = tgc.get("bot_tokens") or []
        self.tg = BotPool(tokens, api_base=tgc.get("api_base") or "https://api.telegram.org",
                          proxy=self.proxy, min_interval=float(tgc.get("min_interval") or 3.0),
                          max_retries=int(tgc.get("max_retries") or 5))
        self.hf = HfUploader(repo=hfc.get("repo") or "PeterllTaylor/tg-aduio", token=hfc.get("token") or "",
                             revision=hfc.get("revision") or "main", proxy=self.proxy)
        self.df_bin = (self._df_bin_arg or env.env("DF_BIN", "") or lim.get("df_bin")
                       or shutil.which("deep-filter") or shutil.which("deep-filter.exe") or "")
        self.df_required = bool(lim.get("df_required", True))
        self.bitrate = str(lim.get("bitrate") or "64k")
        self.seg_target = int(lim.get("seg_target_seconds") or 3600)
        self.split_mb = int(lim.get("split_threshold_mb") or 45)
        self.split_seconds = int(lim.get("split_threshold_seconds") or 5400)
        self.max_download_mb = int(lim.get("max_download_mb") or 4096)
        self.lease_seconds = int(cfg.get("lease_seconds") or reg.get("lease_seconds") or 180)
        self.heartbeat_interval = max(2.0, float(self.heartbeat_override or cfg.get("heartbeat_seconds") or 30))
        self.job_timeout = int(self.job_timeout_override or lim.get("job_timeout_seconds") or 7200)
        self.df_timeout = float(lim.get("df_timeout_seconds") or 5400)
        self.tmp_root.mkdir(parents=True, exist_ok=True)
        self.audit_dir.mkdir(parents=True, exist_ok=True)
        self._sweep_stale_tmp()

    # ────────────────────────── 生命周期 ──────────────────────────
    def run(self):
        self.start()
        self._log(f"online hub={self.hub_url} slots={self.slots} local={self.local} "
                  f"max_jobs={self.max_jobs} idle_exit={self.idle_exit} "
                  f"proxy={'on' if self.proxy else 'off'} df_bin={self.df_bin} "
                  f"hf_repo={(self.cfg.get('hf') or {}).get('repo')} tg_chat={self.tg_chat_id} "
                  f"bots={len((self.cfg.get('tg') or {}).get('bot_tokens') or [])} hb={self.heartbeat_interval}s")
        hb = threading.Thread(target=self._heartbeat_loop, name="hb", daemon=True)
        hb.start()
        threads = [threading.Thread(target=self._slot_loop, args=(i,), name=f"slot{i}") for i in range(self.slots)]
        for t in threads:
            t.start()
        try:
            while any(t.is_alive() for t in threads):
                for t in threads:
                    t.join(timeout=0.5)
        except KeyboardInterrupt:
            # drain：先主动释放租约并取消在跑的本地任务（DF 子进程会被杀），期间心跳线程继续续租直到槽位收尾
            self._log("interrupt -> drain（释放租约 + 取消在跑任务，等待槽位收尾）")
            self.stop.set()
            self._abandon_active()
            for t in threads:
                t.join(timeout=15)
                if t.is_alive():
                    self._log(f"drain timeout: {t.name} 仍在运行，退出时一并结束（租约已释放）")
        self.stop.set()
        self._hb_stop.set()
        self._log(f"stopped worker={self.worker_id} jobs_done={self.jobs_done}")
        return self.jobs_done

    def _abandon_active(self):
        """中断/停机：取消本地 DF 等子进程，并向 Hub 主动释放当前任务租约（立即回队列，不消耗尝试次数）。"""
        with self._lock:
            items = list(self._active.items())
        for _jid, st in items:
            ev = st.get("cancel")
            if ev is not None:
                ev.set()
        for jid, st in items:
            try:
                self.client.abandon(jid, int(st["attempt"]))
                self._log(f"JOB {jid} abandon -> lease released")
            except LeaseLost:
                pass
            except HubError as e:
                self._log(f"JOB {jid} abandon error: {e}")

    def _stats(self) -> dict:
        return {"total_jobs": self.jobs_done, "success_jobs": self.jobs_done, "failed_jobs": 0}

    def _heartbeat_loop(self):
        while not self._hb_stop.wait(self.heartbeat_interval):
            with self._lock:
                running = [{"job_id": jid, "attempt": v["attempt"], "stage": v.get("stage"), "percent": v.get("percent")}
                           for jid, v in self._active.items()]
            try:
                res = self.client.heartbeat(running, self._stats())
            except HubError as e:
                self._log(f"heartbeat error: {e}")
                if e.status == 401:
                    self.stop.set()
                continue
            active_ids = {int(x) for x in (res.get("active_job_ids") or [])}
            with self._lock:
                for jid, v in self._active.items():
                    if jid not in active_ids:
                        v["lease_lost"].set()

    def _slot_loop(self, idx: int):
        idle = 0
        while not self.stop.is_set():
            if self.max_jobs and self.jobs_done >= self.max_jobs:
                self.stop.set()
                break
            try:
                jobs = self.client.claim(1)
            except HubError as e:
                self._log(f"slot{idx} claim error: {e}")
                if e.status == 401:
                    self.stop.set()
                    break
                self.stop.wait(3.0)
                continue
            if not jobs:
                idle += 1
                if self.idle_exit and idle >= self.idle_exit:
                    self._log(f"slot{idx} idle x{idle} -> exit")
                    self.stop.set()
                    break
                self.stop.wait(self.poll_interval)
                continue
            idle = 0
            for job in jobs:
                if self.max_jobs and self.jobs_done >= self.max_jobs:
                    break
                self._process(job)

    # ────────────────────────── 任务处理 ──────────────────────────
    def _stage(self, job: dict, st: dict, stage: str, percent: float, note: str | None = None, quiet: bool = False):
        st["stage"] = stage
        st["percent"] = round(float(percent), 1)
        now = time.time()
        if not quiet or now - st.get("last_push", 0) >= 2.0:
            st["last_push"] = now
            try:
                # note 由 progress 在同一事务里写进 hub_job_logs（jobs.progress），不再额外调 client.log，
                # 否则每条阶段日志都会落两条（此前 claimed / download bvid / df start 均为成对重复）。
                self.client.progress(job["job_id"], st["attempt"], stage, st["percent"], note=note)
            except LeaseLost:
                st["lease_lost"].set()
                raise
            except HubError as e:
                self._log(f"progress error job={job['job_id']}: {e}")

    def _check_lease(self, st: dict):
        if st["lease_lost"].is_set():
            raise LeaseLost(409, "LEASE_LOST", "heartbeat 续租失败")
        t0 = st.get("t0")
        if t0 and self.job_timeout and time.time() - t0 > self.job_timeout:
            raise JobFailed("retryable", "timeout", "JOB_TIMEOUT",
                            f"超过 JOB_TIMEOUT_SECONDS={self.job_timeout}s（stage={st.get('stage')}）")

    def _record(self, audit: list, label: str, tmp: Path):
        """记录临时目录当前文件与音频流信息（F5 验收证据：只存在音频文件、无视频流）。"""
        rec = {"label": label, "at": datetime.now(timezone.utc).isoformat(), "files": []}
        for root, _dirs, files in os.walk(tmp):
            for fn in sorted(files):
                p = os.path.join(root, fn)
                ext = os.path.splitext(fn)[1].lower()
                info = {"name": os.path.relpath(p, tmp).replace("\\", "/"), "size": os.path.getsize(p), "ext": ext}
                if ext in MEDIA_EXT:
                    try:
                        pr = audio.probe(p, ffprobe_bin=self.ffprobe)
                        streams = pr.get("streams") or []
                        info["streams"] = [s.get("codec_type") for s in streams]
                        info["codecs"] = [s.get("codec_name") for s in streams]
                        info["duration"] = float((pr.get("format") or {}).get("duration") or 0)
                    except Exception as e:  # noqa: BLE001
                        info["probe_error"] = str(e)[:120]
                rec["files"].append(info)
        audit.append(rec)

    def _write_audit(self, job_id: int, audit: list, tmp: Path, ok: bool, st: dict):
        try:
            doc = {"job_id": job_id, "worker_id": self.worker_id, "ok": ok,
                   "stage": st.get("stage"), "tmp_dir": str(tmp), "tmp_removed": not tmp.exists(),
                   "at": datetime.now(timezone.utc).isoformat(), "stages": audit}
            (self.audit_dir / f"job_{job_id}.json").write_text(
                json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            self._prune_audit()
        except Exception as e:  # noqa: BLE001
            self._log(f"write audit error: {e}")

    def _prune_audit(self):
        """只保留最近 AUDIT_KEEP_FILES 个 job_*.json 审计文件，防止本地审计目录无限增长。"""
        try:
            files = [p for p in self.audit_dir.glob("job_*.json") if p.is_file()]
            if len(files) <= AUDIT_KEEP_FILES:
                return
            files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
            for p in files[AUDIT_KEEP_FILES:]:
                try:
                    p.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def _sweep_stale_tmp(self):
        """启动时清理上次被强杀遗留的任务临时目录（只删超过 STALE_TMP_SECONDS 的 job_* 目录）。"""
        cutoff = time.time() - STALE_TMP_SECONDS
        removed = 0
        try:
            for p in self.tmp_root.glob("job_*"):
                try:
                    if p.is_dir() and p.stat().st_mtime < cutoff:
                        shutil.rmtree(p, ignore_errors=True)
                        removed += 1
                except OSError:
                    pass
        except OSError:
            pass
        if removed:
            self._log(f"stale tmp swept: {removed} dirs (> {STALE_TMP_SECONDS // 3600}h)")

    def _process(self, job: dict):
        job_id, attempt = int(job["job_id"]), int(job["attempt"])
        st = {"attempt": attempt, "stage": "start", "percent": 0.0,
              "lease_lost": threading.Event(), "cancel": threading.Event(),
              "last_push": 0.0, "t0": time.time()}
        with self._lock:
            self._active[job_id] = st
        tmp = self.tmp_root / f"job_{job_id}"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, exist_ok=True)
        t0 = time.time()
        audit: list = []
        ok = False
        try:
            self._log(f"JOB {job_id} start {job['book_id']}/{job['chapter_id']} attempt={attempt} "
                      f"dur={job.get('duration')}s bvid={job['bvid']} page={job.get('page')} done={job.get('done')}")
            self._process_inner(job, tmp, st, audit, t0)
            ok = True
        except LeaseLost:
            self._log(f"JOB {job_id} LEASE_LOST -> abandon & cleanup")
        except JobFailed as jf:
            self._log(f"JOB {job_id} FAILED outcome={jf.outcome} stage={jf.stage} code={jf.code} msg={jf.message[:200]}")
            self._report_failure(job, jf, t0, st)
        except Exception as e:  # noqa: BLE001
            self._log(f"JOB {job_id} UNEXPECTED {type(e).__name__}: {str(e)[:300]}\n{traceback.format_exc()[-700:]}")
            self._report_failure(job, JobFailed("retryable", st.get("stage") or "unknown", "WORKER_ERROR",
                                                f"{type(e).__name__}: {str(e)[:300]}"), t0, st)
        finally:
            # 无论成功/失败/租约丢失都清理临时目录（含 50MB+ 音频与 wav 中间文件），
            # 仅在显式 keep_tmp（调试）时保留；失败残留由启动时的 stale tmp 清理兜底
            if not self.keep_tmp:
                shutil.rmtree(tmp, ignore_errors=True)
            self._write_audit(job_id, audit, tmp, ok, st)
            with self._lock:
                self._active.pop(job_id, None)
                if ok:
                    self.jobs_done += 1

    def _report_failure(self, job: dict, jf: JobFailed, t0: float, st: dict):
        try:
            self.client.report(job["job_id"], st["attempt"], jf.outcome,
                               error={"stage": jf.stage, "code": jf.code, "message": jf.message[:500]},
                               metrics={"seconds": round(time.time() - t0, 1)})
        except LeaseLost:
            self._log(f"JOB {job['job_id']} lease lost while reporting failure")
        except HubError as e:
            self._log(f"JOB {job['job_id']} report failure error: {e}")

    def _process_inner(self, job: dict, tmp: Path, st: dict, audit: list, t0: float):
        job_id, attempt = int(job["job_id"]), int(job["attempt"])
        done = job.get("done") or {}
        self._stage(job, st, "start", 0, note="claimed")
        if done.get("tg") and done.get("hf"):
            self._log(f"JOB {job_id} both sides already uploaded -> report done without download")
            self.client.report(job_id, attempt, "success", metrics={"seconds": round(time.time() - t0, 1), "skipped": True})
            self._stage(job, st, "done", 100, note="skipped (both sides done)")
            return

        # ── 1. 只下音频（DASH 音频流）──
        self._check_lease(st)
        self._stage(job, st, "download", 2, note=f"download bvid={job['bvid']} cid={job.get('cid')}")
        src = str(tmp / "audio.m4a")
        bili = BiliClient(proxy=self.bili_proxy, cookie=self.bili_cookie, timeout=20)
        try:
            info = bili.download_audio(
                job["bvid"], job["cid"], src, workers=4,
                log=lambda m: self.client.log(job_id, attempt, "INFO", "download", m),
                progress=lambda d, t: self._stage(job, st, "download", 2 + 28.0 * d / max(1, t), quiet=True),
            )
        except BiliError as e:
            fatal = e.code in ("BILI_PRIVILEGE", "NO_AUDIO_STREAM", "VIDEO_NOT_FOUND")
            raise JobFailed("fatal" if fatal else "retryable", "download", e.code or "DL_FAILED", str(e.message)[:300])
        except Exception as e:  # noqa: BLE001
            raise JobFailed("retryable", "download", "DL_FAILED", f"{type(e).__name__}: {str(e)[:200]}")
        self._log(f"JOB {job_id} downloaded {info.get('size')} bytes mime={info.get('mime')}")
        self._record(audit, "after_download", tmp)
        try:
            sinfo = audio.verify_audio(src, expected_duration=job.get("duration") or None, ffprobe_bin=self.ffprobe)
        except audio.AudioError as e:
            raise JobFailed("retryable", "verify", e.code, e.message[:300])
        if sinfo["video_streams"] > 0:
            self.client.log(job_id, attempt, "WARN", "verify", f"源流包含 video stream={sinfo['video_streams']}")

        # ── 2. DeepFilter → mp3 ──
        self._check_lease(st)
        self._stage(job, st, "df", 32,
                    note=f"df start bin={os.path.basename(self.df_bin or '')} timeout={int(self.df_timeout)}s")
        if self.df_required and (not self.df_bin or not os.path.exists(self.df_bin)):
            raise JobFailed("fatal", "df", "DF_UNAVAILABLE", f"DeepFilter 不可用: {self.df_bin!r}")
        try:
            def _df_progress(p: float):
                # DF 百分比 0..1 → df 阶段 32%~75%；顺带在心跳已判定租约丢失时取消 DF，避免白算
                try:
                    self._stage(job, st, "df", 32 + 43.0 * p, quiet=True)
                finally:
                    if st["lease_lost"].is_set():
                        st["cancel"].set()

            proc = audio.process(src, str(tmp), df_bin=self.df_bin, ffmpeg_bin=self.ffmpeg,
                                 use_df=True, bitrate=self.bitrate, df_timeout=self.df_timeout,
                                 progress=_df_progress, cancel=st.get("cancel"))
        except audio.AudioError as e:
            if e.code == "CANCELLED":
                st["lease_lost"].set()
                raise LeaseLost(409, "LEASE_LOST", "worker drain：本地 DF 已取消（租约已主动释放）")
            raise JobFailed("fatal" if e.code == "DF_UNAVAILABLE" else "retryable", "df", e.code, e.message[:300])
        mp3 = proc["path"]
        self._record(audit, "after_df", tmp)
        rtf = proc.get("df_rtf")
        self._stage(job, st, "df", 75, note=(
            f"df done rtf={rtf} audio={int(proc.get('df_audio_seconds') or 0)}s df={proc.get('df_seconds')}s"
            if rtf else None))
        try:
            oinfo = audio.verify_audio(mp3, expected_duration=job.get("duration") or None, ffprobe_bin=self.ffprobe)
        except audio.AudioError as e:
            raise JobFailed("retryable", "df", e.code, e.message[:300])
        total_dur = float(oinfo["duration"])
        size = int(oinfo["size"])
        if size > self.max_download_mb * 1024 * 1024:
            raise JobFailed("fatal", "df", "AUDIO_INVALID", f"成品过大 {size} bytes")
        self._log(f"JOB {job_id} df done dur={total_dur:.1f}s size={size} df_applied={proc.get('df_applied')} rtf={rtf}")

        # ── 3. 超限切片（确定性边界）──
        if int(job.get("seg_count") or 1) <= 1 and (size > self.split_mb * 1024 * 1024 or total_dur > self.split_seconds):
            self._do_split(job, tmp, st, audit, mp3, total_dur, size, t0)
            return

        # ── 4. 上传 HF → TG → 回报 ──
        self._upload_and_report(job, mp3, total_dur, proc.get("df_applied", True), st, t0)

    def _upload_and_report(self, job: dict, local_mp3: str, duration: float, df_applied: bool, st: dict, t0: float):
        job_id, attempt = int(job["job_id"]), int(job["attempt"])
        done = job.get("done") or {}
        size = os.path.getsize(local_mp3)
        sha = audio.sha256_file(local_mp3)
        key = self.hf.key(job["book_id"], job["chapter_id"])

        hf_payload = None
        if not done.get("hf"):
            self._check_lease(st)
            self._stage(job, st, "upload_hf", 80, note=f"hf upload {key}")
            try:
                hres = self.hf.upload(local_mp3, key, size=size, sha256=sha, log=lambda m: self.client.log(job_id, attempt, "INFO", "upload_hf", m))
            except HfError as e:
                raise JobFailed("fatal" if e.code == "HF_AUTH" else "retryable", "upload_hf", e.code, e.message[:300])
            except Exception as e:  # noqa: BLE001
                raise JobFailed("retryable", "upload_hf", "HF_5XX", f"{type(e).__name__}: {str(e)[:200]}")
            hf_payload = {"key": key, "url": hres["url"], "size": size, "sha256": sha}
            self._stage(job, st, "upload_hf", 88,
                        note=f"hf ok skipped={bool(hres.get('skipped'))} verified={bool(hres.get('verified'))}")
            self._log(f"JOB {job_id} hf ok key={key} skipped={hres.get('skipped')}")
        else:
            self._log(f"JOB {job_id} hf already uploaded -> skip")

        tg_payload = None
        if not done.get("tg"):
            self._check_lease(st)
            self._stage(job, st, "upload_tg", 90, note="tg sendAudio")
            caption = tg_caption(job["bvid"], job["chapter_name"], job["book_name"])
            try:
                tres = self.tg.send_audio(
                    self.tg_chat_id, local_mp3, caption=caption, duration=int(round(duration)),
                    title=job["chapter_name"], performer=job["book_name"],
                    filename=f"{job['book_id']}_{job['chapter_id']}.mp3",
                )
            except TgError as e:
                fatal = e.code in ("TG_AUTH", "TG_SEND_FAILED")
                raise JobFailed("fatal" if fatal else "retryable", "upload_tg", e.code, e.message[:300])
            tg_payload = {"file_id": tres["file_id"], "message_id": tres["message_id"],
                          "bot_id": tres["bot_id"], "bot_user_id": tres["bot_user_id"]}
            self._stage(job, st, "upload_tg", 97, note=f"tg ok bot={tres['bot_id']}")
            self._log(f"JOB {job_id} tg ok bot={tres['bot_id']} msg={tres['message_id']}")
        else:
            self._log(f"JOB {job_id} tg already uploaded -> skip")

        self._check_lease(st)
        res = self.client.report(
            job_id, attempt, "success", tg=tg_payload, hf=hf_payload,
            audio={"duration": round(duration, 2), "bitrate": self.bitrate, "df_applied": bool(df_applied), "size": size},
            metrics={"seconds": round(time.time() - t0, 1)},
        )
        # 回报成功后任务已转为 done，后续 progress 必然 409 LEASE_LOST（fencing 正常行为），此处忽略
        try:
            self._stage(job, st, "done", 100, note=f"done {res.get('book')}")
        except LeaseLost:
            pass
        self._log(f"JOB {job_id} DONE book={res.get('book')} ({round(time.time() - t0, 1)}s)")

    def _do_split(self, job: dict, tmp: Path, st: dict, audit: list, mp3: str, total_dur: float, size: int, t0: float):
        job_id, attempt = int(job["job_id"]), int(job["attempt"])
        bounds = audio.seg_bounds(total_dur, self.seg_target)
        k = len(bounds)
        if k < 2 or k > 9:
            raise JobFailed("retryable", "split", "SPLIT_FAILED", f"切片段数异常 {k}")
        self._stage(job, st, "split", 76, note=f"split k={k} seg_target={self.seg_target}s")
        seg_dir = str(tmp / "segs")
        try:
            segs = audio.split_mp3(mp3, seg_dir, total_dur, self.seg_target, ffmpeg_bin=self.ffmpeg, bitrate=self.bitrate)
        except audio.AudioError as e:
            raise JobFailed("retryable", "split", e.code or "SPLIT_FAILED", e.message[:300])
        segments = [{"seg_no": s["seg_no"], "duration": s["duration"], "size": s["size"],
                     "sha256": audio.sha256_file(s["path"]), "start": s["start"], "end": s["end"]} for s in segs]
        self._record(audit, "after_split", tmp)
        self._check_lease(st)
        try:
            res = self.client.split(job_id, attempt, len(segs), segments)
        except LeaseLost:
            raise
        except HubError as e:
            raise JobFailed("retryable", "split", e.code or "SPLIT_FAILED", e.message[:300])
        self._log(f"JOB {job_id} split into {k} segments; seg jobs={[j['job_id'] for j in res.get('jobs') or []]}")
        # 先把 seg 2..k（已租给本 Worker）逐段上传回报
        for sj in (res.get("jobs") or []):
            seg_no = int(sj.get("seg_no") or 1)
            if seg_no < 1 or seg_no > len(segs):
                self._log(f"seg job {sj.get('job_id')} seg_no={seg_no} 越界，跳过")
                continue
            seg = segs[seg_no - 1]
            sst = {"attempt": int(sj["attempt"]), "stage": "start", "percent": 0.0,
                   "lease_lost": threading.Event(), "cancel": threading.Event(),
                   "last_push": 0.0, "t0": time.time()}
            with self._lock:
                self._active[int(sj["job_id"])] = sst
            try:
                sj = dict(sj)
                sj["done"] = {"tg": False, "hf": False}
                self._upload_and_report(sj, seg["path"], float(seg["duration"]), True, sst, time.time())
            except LeaseLost:
                self._log(f"SEG JOB {sj['job_id']} LEASE_LOST")
            except JobFailed as jf:
                self._log(f"SEG JOB {sj['job_id']} FAILED {jf.outcome} {jf.code}")
                self._report_failure(sj, jf, time.time(), sst)
            finally:
                with self._lock:
                    self._active.pop(int(sj["job_id"]), None)
        # 最后完成 seg 1（父任务）
        self._upload_and_report(job, segs[0]["path"], float(segs[0]["duration"]), True, st, t0)
