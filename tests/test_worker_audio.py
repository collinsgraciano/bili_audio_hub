"""F5 相关单测：音频校验（仅音频流）、无 DF 转码、DF 缺失报错、真实 DF 处理、sha256、临时目录审计。"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from hub_worker import audio
from hub_worker.runner import Worker

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
DF_BIN = os.environ.get("DF_BIN") or r"C:/tools/deep-filter/deep-filter.exe"


def _wav(path: str, seconds: float = 3.0) -> str:
    subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", "-ac", "1", "-ar", "16000", path],
                   check=True, timeout=120)
    return path


def _m4a_audio_only(wav: str, out: str) -> str:
    # 与 Worker 下载到的 DASH 音频流同构：纯音频容器（audio/mp4, aac）
    subprocess.run([FFMPEG, "-y", "-v", "error", "-i", wav, "-vn", "-c:a", "aac", "-b:a", "64k", out],
                   check=True, timeout=120)
    return out


def _mp4_with_video(wav: str, out: str) -> str:
    subprocess.run([FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=10:duration=3",
                    "-i", wav, "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", out],
                   check=True, timeout=120)
    return out


def test_verify_audio_audio_only_has_zero_video_streams(tmp_path):
    wav = _wav(str(tmp_path / "in.wav"), 3.0)
    m4a = _m4a_audio_only(wav, str(tmp_path / "audio.m4a"))
    info = audio.verify_audio(m4a, expected_duration=3.0, ffprobe_bin=FFPROBE)
    assert info["has_audio"] is True and info["video_streams"] == 0
    assert info["codec"] == "aac" and info["size"] == os.path.getsize(m4a)
    assert 2.0 <= info["duration"] <= 4.0
    pr = audio.probe(m4a, ffprobe_bin=FFPROBE)
    assert [s["codec_type"] for s in pr["streams"]] == ["audio"]


def test_verify_audio_detects_video_stream_and_bad_input(tmp_path):
    wav = _wav(str(tmp_path / "in.wav"), 3.0)
    mp4 = _mp4_with_video(wav, str(tmp_path / "with_video.mp4"))
    info = audio.verify_audio(mp4, ffprobe_bin=FFPROBE)
    assert info["video_streams"] == 1 and info["has_audio"] is True
    empty = tmp_path / "empty.mp3"
    empty.write_bytes(b"")
    with pytest.raises(audio.AudioError) as ei:
        audio.verify_audio(str(empty), ffprobe_bin=FFPROBE)
    assert ei.value.code == "AUDIO_INVALID"
    with pytest.raises(audio.AudioError) as ei2:
        audio.verify_audio(m4a := _m4a_audio_only(wav, str(tmp_path / "a.m4a")), expected_duration=600.0,
                           ffprobe_bin=FFPROBE)
    assert ei2.value.code == "AUDIO_INVALID" and "时长偏差" in ei2.value.message
    assert m4a


def test_process_without_df_produces_audio_only_mp3(tmp_path):
    wav = _wav(str(tmp_path / "in.wav"), 3.0)
    m4a = _m4a_audio_only(wav, str(tmp_path / "audio.m4a"))
    work = tmp_path / "work"
    res = audio.process(m4a, str(work), use_df=False, ffmpeg_bin=FFMPEG, bitrate="64k")
    assert res["df_applied"] is False
    out = res["path"]
    assert os.path.exists(out) and out.endswith("output.mp3") and os.path.getsize(out) > 0
    info = audio.verify_audio(out, expected_duration=3.0, ffprobe_bin=FFPROBE)
    assert info["video_streams"] == 0 and info["codec"] == "mp3"
    assert 2.0 <= info["duration"] <= 4.5


def test_process_df_unavailable_raises_and_never_uploads_raw(tmp_path):
    wav = _wav(str(tmp_path / "in.wav"), 1.0)
    work = tmp_path / "work"
    with pytest.raises(audio.AudioError) as ei:
        audio.process(wav, str(work), df_bin="", use_df=True, ffmpeg_bin=FFMPEG)
    assert ei.value.code == "DF_UNAVAILABLE"
    assert not (work / "output.mp3").exists()
    with pytest.raises(audio.AudioError) as ei2:
        audio.process(wav, str(work), df_bin=str(tmp_path / "not-exists.exe"), use_df=True, ffmpeg_bin=FFMPEG)
    assert ei2.value.code == "DF_UNAVAILABLE"


@pytest.mark.skipif(not os.path.exists(DF_BIN), reason="本机未安装 DeepFilterNet 二进制")
def test_process_with_real_deepfilter(tmp_path):
    wav = _wav(str(tmp_path / "in.wav"), 2.0)
    res = audio.process(wav, str(tmp_path / "work"), df_bin=DF_BIN, use_df=True, ffmpeg_bin=FFMPEG, bitrate="64k")
    assert res["df_applied"] is True and os.path.exists(res["path"]) and os.path.exists(res["df_out"])
    info = audio.verify_audio(res["path"], ffprobe_bin=FFPROBE)
    assert info["video_streams"] == 0 and info["codec"] == "mp3" and info["duration"] > 0.5


def test_sha256_file(tmp_path):
    p = tmp_path / "x.bin"
    p.write_bytes(b"bili-audio-hub" * 1000)
    assert audio.sha256_file(str(p)) == hashlib.sha256(b"bili-audio-hub" * 1000).hexdigest()


def test_worker_record_audit_audio_only_evidence(tmp_path):
    """F5 证据：_record 写入各阶段临时文件清单，纯音频下载文件 streams 仅 ['audio']。"""
    wav = _wav(str(tmp_path / "in.wav"), 2.0)
    tmp = tmp_path / "job_1"
    tmp.mkdir()
    _m4a_audio_only(wav, str(tmp / "audio.m4a"))
    w = Worker("http://127.0.0.1:8000", "k", slots=1, runtime="local", ffprobe_bin=FFPROBE)
    audit: list = []
    w._record(audit, "after_download", tmp)
    assert len(audit) == 1 and audit[0]["label"] == "after_download"
    files = audit[0]["files"]
    assert [f["name"] for f in files] == ["audio.m4a"]
    f = files[0]
    assert f["ext"] == ".m4a" and f["size"] > 0
    assert f["streams"] == ["audio"] and f["codecs"] == ["aac"]
    assert "video" not in f["streams"]
    # 视频文件会被审计识别出 video 流（可用于反证）
    tmp2 = Path(tmp) / "vid"
    tmp2.mkdir()
    _mp4_with_video(wav, str(tmp2 / "movie.mp4"))
    audit2: list = []
    w._record(audit2, "check", tmp2)
    assert "video" in audit2[0]["files"][0]["streams"]
