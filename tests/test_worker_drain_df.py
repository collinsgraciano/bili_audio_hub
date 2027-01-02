"""Worker 本地单测（不需要数据库 / Hub / 真实网络）：

- d: `_stage` 的 note 只经 progress 写一次日志（不再 progress + log 成对重复）
- b: 进入 drain（stop 置位）后心跳继续续租，直到槽位收尾（_hb_stop）；中断时取消本地任务并主动释放租约
- a: DeepFilter 输出流式解析百分比 → progress 回调；真实 CLI 静默时按耗时估算进度；支持超时与取消
"""
from __future__ import annotations

import os
import threading
import time
import wave

import pytest

from hub_worker import audio
from hub_worker.runner import Worker


class FakeClient:
    def __init__(self):
        self.calls: list[tuple] = []
        self.lock = threading.Lock()

    def progress(self, job_id, attempt, stage, percent=None, note=None):
        with self.lock:
            self.calls.append(("progress", job_id, attempt, stage, percent, note))
        return {"ok": True}

    def log(self, job_id, attempt, level, stage, message):
        with self.lock:
            self.calls.append(("log", job_id, attempt, level, stage, message))

    def heartbeat(self, running, stats=None):
        with self.lock:
            self.calls.append(("heartbeat", [r["job_id"] for r in (running or [])]))
        return {"active_job_ids": [r["job_id"] for r in (running or [])], "drain": False}

    def abandon(self, job_id, attempt):
        with self.lock:
            self.calls.append(("abandon", job_id, attempt))
        return {"ok": True}

    def count(self, kind: str) -> int:
        with self.lock:
            return sum(1 for c in self.calls if c[0] == kind)


def _worker() -> Worker:
    w = Worker("http://127.0.0.1:1", "k", slots=1)
    w.worker_id = "w-test"
    w.client = FakeClient()
    return w


# ────────────────────────── d: 日志不重复 ──────────────────────────

def test_stage_note_is_logged_once_via_progress():
    w = _worker()
    st = {"attempt": 1, "stage": "", "percent": 0.0, "lease_lost": threading.Event(), "last_push": 0.0}
    w._stage({"job_id": 7}, st, "df", 32, note="df start bin=deep-filter")
    prog = [c for c in w.client.calls if c[0] == "progress"]
    assert len(prog) == 1 and prog[0][3] == "df" and prog[0][5] == "df start bin=deep-filter"
    # 以前 progress(note) + client.log(note) 各写一条导致成对重复；现在只经 progress 的 note 落一次
    assert w.client.count("log") == 0


# ────────────────────────── b: drain 心跳 / 主动释放租约 ──────────────────────────

def test_heartbeat_keeps_renewing_after_stop_until_hb_stop():
    w = _worker()
    w.heartbeat_interval = 0.05
    t = threading.Thread(target=w._heartbeat_loop, daemon=True)
    t.start()
    w.stop.set()  # 收到 SIGINT 进入 drain：stop 置位只代表不再领新任务，心跳必须继续
    time.sleep(0.35)
    n_after_stop = w.client.count("heartbeat")
    assert n_after_stop >= 2, "drain 期间心跳不应停止"
    w._hb_stop.set()  # 槽位线程全部退出后才停心跳
    t.join(timeout=2)
    assert not t.is_alive()


def test_abandon_active_cancels_local_task_and_releases_lease():
    w = _worker()
    ev = threading.Event()
    w._active[11] = {"attempt": 2, "stage": "df", "percent": 50.0,
                     "lease_lost": threading.Event(), "cancel": ev}
    w._abandon_active()
    assert ev.is_set(), "中断时应置位 cancel，让 DF 子进程尽快结束"
    assert ("abandon", 11, 2) in w.client.calls


# ────────────────────────── a: DF 流式进度 / 超时 / 取消 ──────────────────────────

def _fake_df(tmp_path, body: str) -> str:
    p = tmp_path / "fake_df.py"
    p.write_text("#!/usr/bin/env python3\nimport os, sys, time\n"
                 "wav = sys.argv[1]\n"
                 "out = sys.argv[sys.argv.index('--output-dir') + 1]\n" + body, encoding="utf-8")
    os.chmod(p, 0o755)
    return str(p)


_FAKE_OK = (
    "for pct in (0, 10, 55, 99):\n"
    "    sys.stderr.write('Denoising [####      ] %d%%\\r' % pct)\n"
    "    sys.stderr.flush()\n"
    "    time.sleep(0.01)\n"
    "sys.stderr.write('done 100%\\n')\n"
    "open(os.path.join(out, 'input_DeepFilterNet3.wav'), 'wb').write(b'RIFF' + b'0' * 64)\n"
)


@pytest.mark.skipif(os.name == "nt", reason="伪 df 用 shebang 脚本，仅在 Linux 测试容器可执行")
def test_run_deepfilter_streams_percent_progress(tmp_path):
    fake = _fake_df(tmp_path, _FAKE_OK)
    wav = tmp_path / "input.wav"
    wav.write_bytes(b"RIFF")
    seen: list[float] = []
    out = audio.run_deepfilter(str(wav), str(tmp_path / "df_out"), fake, timeout=30, progress=seen.append)
    assert os.path.exists(out)
    assert seen, "应解析到 DF 输出的百分比进度"
    assert seen == sorted(seen) and seen[-1] == 1.0
    assert any(0.09 <= p <= 0.11 for p in seen) and any(0.54 <= p <= 0.56 for p in seen)


@pytest.mark.skipif(os.name == "nt", reason="伪 df 用 shebang 脚本，仅在 Linux 测试容器可执行")
def test_run_deepfilter_timeout_and_cancel(tmp_path):
    fake = _fake_df(tmp_path, "time.sleep(30)\n")
    wav = tmp_path / "input.wav"
    wav.write_bytes(b"RIFF")
    t0 = time.time()
    with pytest.raises(audio.AudioError) as ei:
        audio.run_deepfilter(str(wav), str(tmp_path / "o1"), fake, timeout=0.6)
    assert ei.value.code == "CMD_TIMEOUT" and time.time() - t0 < 8

    ev = threading.Event()
    ev.set()
    with pytest.raises(audio.AudioError) as ei2:
        audio.run_deepfilter(str(wav), str(tmp_path / "o2"), fake, timeout=30, cancel=ev)
    assert ei2.value.code == "CANCELLED"


def _silent_wav(path, seconds: float = 4.0, sr: int = 16000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"\x00\x00" * int(sr * seconds))


_FAKE_SILENT = (
    "time.sleep(float(os.environ.get('FAKE_DF_SLEEP', '2.2')))\n"
    "open(os.path.join(out, 'input_DeepFilterNet3.wav'), 'wb').write(b'RIFF' + b'0' * 64)\n"
)


@pytest.mark.skipif(os.name == "nt", reason="伪 df 用 shebang 脚本，仅在 Linux 测试容器可执行")
def test_run_deepfilter_estimates_progress_by_elapsed_when_cli_silent(tmp_path, monkeypatch):
    """真实 deep-filter 0.5.6 CLI 默认完全静默（不打印任何进度），此时按 已耗时/(时长×RTF) 估算。"""
    monkeypatch.setattr(audio, "_DF_RTF_EST", 0.5)
    monkeypatch.setenv("FAKE_DF_SLEEP", "2.2")
    fake = _fake_df(tmp_path, _FAKE_SILENT)
    wav = tmp_path / "input.wav"
    _silent_wav(wav, 4.0)  # 4s 音频 × est_rtf 0.5 → 预计 2.0s
    seen: list[float] = []
    out = audio.run_deepfilter(str(wav), str(tmp_path / "df_out"), fake, timeout=30,
                               progress=seen.append, est_rtf=0.5)
    assert os.path.exists(out)
    mid = [p for p in seen if p < 1.0]
    assert mid, "静默 df 期间也应有估算进度回调（不再长时间停在 32%）"
    assert seen == sorted(seen), "进度必须单调不减"
    assert seen[-1] == 1.0
    assert all(0.0 < p <= 0.95 for p in mid), mid
    assert max(mid) >= 0.3, f"耗时已超过预计的一半，估算进度应明显推进: {mid}"


@pytest.mark.skipif(os.name == "nt", reason="伪 df 用 shebang 脚本，仅在 Linux 测试容器可执行")
def test_run_deepfilter_updates_rtf_ema_with_observation(tmp_path, monkeypatch):
    monkeypatch.setattr(audio, "_DF_RTF_EST", 0.5)
    monkeypatch.setenv("FAKE_DF_SLEEP", "0.4")
    fake = _fake_df(tmp_path, _FAKE_SILENT)
    wav = tmp_path / "input.wav"
    _silent_wav(wav, 4.0)  # 4s 音频跑 0.4s → 实测 RTF≈0.1
    audio.run_deepfilter(str(wav), str(tmp_path / "df_out"), fake, timeout=30, est_rtf=0.5)
    est = audio._DF_RTF_EST
    # EMA: 0.7*0.5 + 0.3*实测(≈0.1) ≈ 0.38
    assert 0.25 < est < 0.45, est
