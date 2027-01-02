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

_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")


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
                   progress=None, cancel: threading.Event | None = None):
    """跑 DeepFilterNet（`<df_bin> <wav> --output-dir <out_dir>`）。

    - 流式读取 df 输出（stdout/stderr 合并），解析其中的百分比并回调 progress(0.0~1.0)，
      让 Worker 在长时间降噪期间也能持续上报进度（管理台不再长时间停在 32% 像卡死）；
      注意：df 用 `\\r` 刷新同一行进度条，按 `\\r`/`\\n` 切分才能及时拿到百分比。
    - timeout 到期 / cancel 置位时杀掉子进程，分别抛 CMD_TIMEOUT / CANCELLED。
    """
    os.makedirs(out_dir, exist_ok=True)
    cmd = [df_bin, wav, "--output-dir", out_dir]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    except FileNotFoundError:
        raise AudioError("DF_UNAVAILABLE", f"DeepFilter 二进制不存在: {df_bin}")
    last = [-1.0]
    tail: list[str] = []

    def _emit(pct: float):
        if not progress:
            return
        pct = max(0.0, min(1.0, pct))
        if pct - last[0] >= 0.005 or (pct >= 1.0 and last[0] < 1.0):
            last[0] = pct
            try:
                progress(pct)
            except Exception:  # noqa: BLE001  进度回调失败不影响降噪
                pass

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
                        _emit(float(m.group(1)) / 100.0)
        except Exception:  # noqa: BLE001  子进程被杀/管道关闭
            pass
        finally:
            if buf.strip() and _PCT_RE.search(buf):
                _emit(float(_PCT_RE.search(buf).group(1)) / 100.0)
            try:
                p.stdout.close()
            except Exception:
                pass

    rd = threading.Thread(target=_reader, name="df-out", daemon=True)
    rd.start()
    rc = None
    try:
        deadline = time.time() + float(timeout or 3600)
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
    progress(pct) 透传给 run_deepfilter（DF 百分比 0.0~1.0）；cancel 置位时尽快终止 DF。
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
    denoised = run_deepfilter(wav_in, df_dir, df_bin, timeout=df_timeout, progress=progress, cancel=cancel)
    wav_to_mp3(denoised, out_mp3, ffmpeg_bin=ffmpeg_bin, bitrate=bitrate)
    return {"path": out_mp3, "df_applied": True, "df_out": denoised}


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
