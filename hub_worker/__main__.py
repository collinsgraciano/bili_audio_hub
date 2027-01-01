"""python -m hub_worker —— 启动 Worker（本地阶段一 / 阶段二 Colab 同一入口）。"""
from __future__ import annotations

import argparse
import sys

from . import __version__, env
from .runner import Worker


def main(argv=None):
    env.load_env_file()
    ap = argparse.ArgumentParser(prog="python -m hub_worker", description="bili_audio_hub Worker")
    ap.add_argument("--hub", default=env.env("HUB_URL", "http://127.0.0.1:8000"), help="Hub 地址")
    ap.add_argument("--bootstrap-key", default=env.env("HUB_WORKER_BOOTSTRAP_KEY", ""))
    ap.add_argument("--slots", type=int, default=env.env_int("WORKER_SLOTS", 2))
    ap.add_argument("--runtime", default=env.env("WORKER_RUNTIME", "local"), choices=["local", "colab"])
    ap.add_argument("--display-name", default="")
    ap.add_argument("--local", action="store_true", help="阶段一本地模式：TG/HF 配置从本地 .env/.env.local 读取")
    ap.add_argument("--proxy", default="", help="Worker 出站代理（B站/TG/HF 共用），如 socks5h://127.0.0.1:1081")
    ap.add_argument("--tmp-dir", default="")
    ap.add_argument("--audit-dir", default="")
    ap.add_argument("--df-bin", default="")
    ap.add_argument("--ffmpeg-bin", default="")
    ap.add_argument("--ffprobe-bin", default="")
    ap.add_argument("--poll-interval", type=float, default=2.0)
    ap.add_argument("--idle-exit", type=int, default=0, help="连续 N 次空 claim 后退出（0=常驻）")
    ap.add_argument("--max-jobs", type=int, default=0, help="完成 N 个任务后退出（0=不限制）")
    ap.add_argument("--keep-tmp", action="store_true", help="成功后保留临时目录（仅调试）")
    ap.add_argument("--heartbeat", type=float, default=None, help="覆盖心跳间隔秒数")
    ap.add_argument("--job-timeout", type=int, default=None, help="覆盖单章超时秒数")
    ap.add_argument("--version", action="version", version=f"hub_worker {__version__}")
    a = ap.parse_args(argv)
    if not a.bootstrap_key:
        print("缺少 --bootstrap-key 或环境变量 HUB_WORKER_BOOTSTRAP_KEY", file=sys.stderr)
        return 2
    w = Worker(
        hub_url=a.hub, bootstrap_key=a.bootstrap_key, slots=a.slots, runtime=a.runtime,
        display_name=a.display_name, proxy=a.proxy, local=a.local, tmp_dir=a.tmp_dir or None,
        audit_dir=a.audit_dir or None, df_bin=a.df_bin or None, ffmpeg_bin=a.ffmpeg_bin or None,
        ffprobe_bin=a.ffprobe_bin or None, poll_interval=a.poll_interval, idle_exit=a.idle_exit,
        max_jobs=a.max_jobs, keep_tmp=a.keep_tmp, heartbeat_override=a.heartbeat, job_timeout=a.job_timeout,
    )
    done = w.run()
    return 0 if done >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
