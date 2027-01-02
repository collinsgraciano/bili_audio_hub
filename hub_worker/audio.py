"""音频处理：ffprobe 校验 → DeepFilter 降噪 → mp3 编码 → 确定性切片 → 指纹。

只处理音频流；不落任何视频文件。
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave

_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")

# DeepFilterNet 0.5.6 的 deep-filter CLI 默认完全静默（enhance_wav.rs 里没有任何进度输出，
# `-v` 也只在处理完一个文件后打一行 RTF），且推理单线程（进程 Threads=1，恒定约 1 个核）。
# 所以 DF 阶段进度用「已耗时 / 预计耗时」估算：预计耗时 = 音频时长 × RTF 估计值。
# 实测 RTF：免费 Colab 2 vCPU ≈ 0.52，普通桌面 CPU ≈ 0.12；每次跑完用实测 RTF 做 EMA 校正，
# 同一 Worker 进程后续任务会越来越准（估快了最多停在 95%，等真正完成再跳 100%）。
_DF_RTF_EST = 0.5
_DF_RTF_LOCK = threading.Lock()


def _wav_seconds(path: str) -> float:
    try:
        with wave.open(path, "rb") as w:
            sr = w.getframerate() or 0
            return (w.getnframes() / float(sr)) if sr else 0.0
    except Exception:  # noqa: BLE001  非 wav / 坏文件 → 无法估算
        return 0.0


def _df_rtf_est() -> float:
    with _DF_RTF_LOCK:
        return _DF_RTF_EST


def _update_df_rtf(obs: float):
    global _DF_RTF_EST
    obs = max(0.02, min(5.0, float(obs)))
    with _DF_RTF_LOCK:
        _DF_RTF_EST = round(0.7 * _DF_RTF_EST + 0.3 * obs, 4)


class AudioError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _run(cmd, timeout=1800, cwd=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        raise AudioError("CMD_TIMEOUT", f"命令超时: {' '.join(map(str, cmd[:3]))}")
    if p.returncode != 0:
        raise AudioError("CMD_FAILED", f"命令失败({p.returncode}): {' '.join(map(str, cmd[:4]))} :: {p.stderr.strip()[:300]}")
    return p


def probe(path: str, ffprobe_bin: str = "ffprobe", timeout: int = 60) -> dict:
    p = subprocess.run([ffprobe_bin, "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
                       capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise AudioError("AUDIO_INVALID", f"ffprobe 失败: {p.stderr.strip()[:200]}")
    return json.loads(p.stdout or "{}")


def verify_audio(path: str, expected_duration: float | None = None, ffprobe_bin: str = "ffprobe") -> dict:
    """校验：存在音频流、时长>0.1s、非空；expected 给定时时长偏差 <= max(5s, 2%)。"""
    if not os.path.exists(path) or os.path.getsize(path) <= 0:
        raise AudioError("AUDIO_INVALID", "文件不存在或为空")
    info = probe(path, ffprobe_bin=ffprobe_bin)
    streams = info.get("streams") or []
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise AudioError("AUDIO_INVALID", "文件无音频流")
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    duration = float((info.get("format") or {}).get("duration") or audio_streams[0].get("duration") or 0)
    if duration < 0.1:
        raise AudioError("AUDIO_INVALID", f"音频时长异常: {duration}s")
    if expected_duration and expected_duration > 0:
        tol = max(5.0, 0.02 * float(expected_duration))
        if abs(duration - float(expected_duration)) > tol:
            raise AudioError("AUDIO_INVALID", f"时长偏差过大: {duration:.1f}s vs 期望 {expected_duration:.1f}s")
    return {"duration": duration, "has_audio": True, "audio_streams": len(audio_streams),
            "video_streams": len(video_streams),
            "codec": audio_streams[0].get("codec_name"), "size": os.path.getsize(path)}


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def to_wav(src: str, wav: str, ffmpeg_bin: str = "ffmpeg"):
    _run([ffmpeg_bin, "-y", "-v", "error", "-i", src, "-vn", "-ac", "1", "-ar", "16000", wav])
    if not os.path.exists(wav) or os.path.getsize(wav) == 0:
        raise AudioError("ENCODE_FAILED", "wav 转码失败")


def run_deepfilter(wav: str, out_dir: str, df_bin: str, timeout: float = 3600,
                   progress=None, cancel: threading.Event | None = None,
                   est_rtf: float | None = None):
    """跑 DeepFilterNet（`<df_bin> <wav> --output-dir <out_dir>`）。

    进度回调 progress(0.0~1.0) 有两个来源：
    - 若 df 往输出里打百分比（`\\r`/`\\n` 刷新，按行切分解析）就用真实百分比；
    - 真实 df CLI 默认静默、不打任何进度，此时用「已耗时 / (wav 时长 × RTF 估计)」估算（上限 0.95），
      让 Worker 在几十分钟的降噪期间也能持续上报进度（管理台不再长时间停在 32% 像卡死）。
    timeout 到期 / cancel 置位时杀掉子进程，分别抛 CMD_TIMEOUT / CANCELLED。
    """
    os.makedirs(out_dir, exist_ok=True)
    cmd = [df_bin, wav, "--output-dir", out_dir]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    except FileNotFoundError:
        raise AudioError("DF_UNAVAILABLE", f"DeepFilter 二进制不存在: {df_bin}")
    t_start = time.time()
    audio_sec = _wav_seconds(wav)
    rtf = float(est_rtf) if est_rtf else _df_rtf_est()
    est_total = max(1.0, audio_sec * rtf) if audio_sec > 0 else 0.0
    last = [-1.0]
    seen_real = [False]
    lock = threading.Lock()
    tail: list[str] = []

    def _emit(pct: float):
        if not progress:
            return
        pct = max(0.0, min(1.0, pct))
        with lock:
            if not (pct - last[0] >= 0.005 or (pct >= 1.0 and last[0] < 1.0)):
                return
            last[0] = pct
        try:
            progress(pct)
        except Exception:  # noqa: BLE001  进度回调失败不影响降噪
            pass

    def _emit_estimate():
        if est_total > 0 and not seen_real[0]:
            _emit(min(0.95, (time.time() - t_start) / est_total))

    def _reader():
        fd = p.stdout.fileno() if p.stdout is not None else None
        buf = ""
        try:
            while fd is not None:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                parts = re.split(r"[\r\n]+", buf)
                buf = parts.pop()
                for seg in parts:
                    seg = seg.strip()
                    if not seg:
                        continue
                    tail.append(seg)
                    del tail[:-20]
                    m = _PCT_RE.search(seg)
                    if m:
                        seen_real[0] = True
                        _emit(float(m.group(1)) / 100.0)
        except Exception:  # noqa: BLE001  子进程被杀/管道关闭
            pass
        finally:
            if buf.strip() and _PCT_RE.search(buf):
                seen_real[0] = True
                _emit(float(_PCT_RE.search(buf).group(1)) / 100.0)
            try:
                p.stdout.close()
            except Exception:
                pass

    rd = threading.Thread(target=_reader, name="df-out", daemon=True)
    rd.start()
    rc = None
    try:
        deadline = t_start + float(timeout or 3600)
        while True:
            if cancel is not None and cancel.is_set():
                p.kill()
                raise AudioError("CANCELLED", "DeepFilter 已取消（worker drain）")
            remain = deadline - time.time()
            if remain <= 0:
                p.kill()
                raise AudioError("CMD_TIMEOUT", f"命令超时: {' '.join(map(str, cmd[:3]))}")
            try:
                rc = p.wait(timeout=min(1.0, remain))
                break
            except subprocess.TimeoutExpired:
                _emit_estimate()
                continue
    finally:
        if rc is None:
            try:
                p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=10)
            except Exception:
                pass
        rd.join(timeout=3)
    if rc != 0:
        detail = " | ".join(tail[-5:])[:300]
        raise AudioError("DF_FAILED", f"DeepFilter 失败({rc}): {detail}")
    base = os.path.splitext(os.path.basename(wav))[0]
    outs = [f for f in glob.glob(os.path.join(out_dir, "*.wav")) if not os.path.basename(f).startswith(base)]
    if not outs:
        outs = glob.glob(os.path.join(out_dir, "*.wav"))
    if not outs:
        raise AudioError("DF_FAILED", "DeepFilter 未生成输出文件")
    if audio_sec > 0:
        _update_df_rtf((time.time() - t_start) / audio_sec)
    _emit(1.0)
    return outs[0]


def wav_to_mp3(wav: str, mp3: str, ffmpeg_bin: str = "ffmpeg", bitrate: str = "64k"):
    _run([ffmpeg_bin, "-y", "-v", "error", "-i", wav, "-vn", "-codec:a", "libmp3lame",
          "-b:a", bitrate, "-ac", "1", mp3])
    if not os.path.exists(mp3) or os.path.getsize(mp3) == 0:
        raise AudioError("ENCODE_FAILED", "mp3 编码失败")


def process(input_media: str, work_dir: str, df_bin: str = "", ffmpeg_bin: str = "ffmpeg",
            use_df: bool = True, bitrate: str = "64k", df_timeout: float = 3600,
            progress=None, cancel: threading.Event | None = None) -> dict:
    """输入音频流文件（m4a/webm 等）→ 输出 work_dir/output.mp3。

    use_df=True 时必须真正跑过 DeepFilter（DF 不可用/失败抛 AudioError，不上传未降噪音频）。
    progress(pct) 透传给 run_deepfilter（DF 进度 0.0~1.0，真实百分比或按耗时估算）；
    cancel 置位时尽快终止 DF。返回里带 DF 实测耗时/RTF（df_seconds/df_audio_seconds/df_rtf）便于观测。
    """
    os.makedirs(work_dir, exist_ok=True)
    out_mp3 = os.path.join(work_dir, "output.mp3")
    if not use_df:
        _run([ffmpeg_bin, "-y", "-v", "error", "-i", input_media, "-vn", "-codec:a", "libmp3lame",
              "-b:a", bitrate, "-ac", "1", out_mp3])
        return {"path": out_mp3, "df_applied": False}
    if not df_bin or not os.path.exists(df_bin):
        raise AudioError("DF_UNAVAILABLE", f"DeepFilter 二进制不存在: {df_bin}")
    wav_in = os.path.join(work_dir, "input.wav")
    df_dir = os.path.join(work_dir, "df_out")
    to_wav(input_media, wav_in, ffmpeg_bin=ffmpeg_bin)
    t_df = time.time()
    denoised = run_deepfilter(wav_in, df_dir, df_bin, timeout=df_timeout, progress=progress, cancel=cancel)
    df_sec = time.time() - t_df
    wav_sec = _wav_seconds(wav_in)
    wav_to_mp3(denoised, out_mp3, ffmpeg_bin=ffmpeg_bin, bitrate=bitrate)
    return {"path": out_mp3, "df_applied": True, "df_out": denoised,
            "df_seconds": round(df_sec, 1), "df_audio_seconds": round(wav_sec, 1),
            "df_rtf": round(df_sec / wav_sec, 3) if wav_sec > 0 else None}


def seg_bounds(total_duration: float, seg_seconds: float) -> list[tuple[float, float]]:
    """确定性切片边界：第 i 段 [i*seg, (i+1)*seg)，与 Worker 无关，可从任意 Worker 重算。"""
    if total_duration <= 0 or seg_seconds <= 0:
        return [(0.0, max(0.0, total_duration))]
    out, s = [], 0.0
    while s < total_duration - 1e-6:
        out.append((s, min(total_duration, s + seg_seconds)))
        s += seg_seconds
    return out


def split_mp3(src: str, out_dir: str, total_duration: float, seg_seconds: float,
              ffmpeg_bin: str = "ffmpeg", bitrate: str = "64k") -> list[dict]:
    """按固定边界切片成 mp3 文件列表 [{seg_no, path, start, end, duration, size}]。"""
    os.makedirs(out_dir, exist_ok=True)
    bounds = seg_bounds(total_duration, seg_seconds)
    segs = []
    for i, (start, end) in enumerate(bounds, start=1):
        out = os.path.join(out_dir, f"seg_{i:02d}.mp3")
        dur = max(0.1, end - start)
        _run([ffmpeg_bin, "-y", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
              "-i", src, "-vn", "-codec:a", "libmp3lame", "-b:a", bitrate, "-ac", "1", out])
        segs.append({"seg_no": i, "path": out, "start": round(start, 3), "end": round(end, 3),
                     "duration": int(round(end - start)), "size": os.path.getsize(out)})
    return segs
