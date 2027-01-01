"""音频处理：ffprobe 校验 → DeepFilter 降噪 → mp3 编码 → 确定性切片 → 指纹。

只处理音频流；不落任何视频文件。
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import shutil
import subprocess
import tempfile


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


def run_deepfilter(wav: str, out_dir: str, df_bin: str):
    os.makedirs(out_dir, exist_ok=True)
    p = subprocess.run([df_bin, wav, "--output-dir", out_dir], capture_output=True, text=True, timeout=3600)
    if p.returncode != 0:
        raise AudioError("DF_FAILED", f"DeepFilter 失败({p.returncode}): {p.stderr.strip()[:300]}")
    base = os.path.splitext(os.path.basename(wav))[0]
    outs = [f for f in glob.glob(os.path.join(out_dir, "*.wav")) if not os.path.basename(f).startswith(base)]
    if not outs:
        outs = glob.glob(os.path.join(out_dir, "*.wav"))
    if not outs:
        raise AudioError("DF_FAILED", "DeepFilter 未生成输出文件")
    return outs[0]


def wav_to_mp3(wav: str, mp3: str, ffmpeg_bin: str = "ffmpeg", bitrate: str = "64k"):
    _run([ffmpeg_bin, "-y", "-v", "error", "-i", wav, "-vn", "-codec:a", "libmp3lame",
          "-b:a", bitrate, "-ac", "1", mp3])
    if not os.path.exists(mp3) or os.path.getsize(mp3) == 0:
        raise AudioError("ENCODE_FAILED", "mp3 编码失败")


def process(input_media: str, work_dir: str, df_bin: str = "", ffmpeg_bin: str = "ffmpeg",
            use_df: bool = True, bitrate: str = "64k") -> dict:
    """输入音频流文件（m4a/webm 等）→ 输出 work_dir/output.mp3。

    use_df=True 时必须真正跑过 DeepFilter（DF 不可用/失败抛 AudioError，不上传未降噪音频）。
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
    denoised = run_deepfilter(wav_in, df_dir, df_bin)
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
