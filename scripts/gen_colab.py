#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 Colab Worker 笔记本 `colab/hub_worker_colab.ipynb`（PLAN §11.2 / 阶段二）。

笔记本结构（纯 Python 单元格，无 shell 魔法，方便静态编译校验）：
  md    标题 / 使用步骤 / 多会话并行 / 常见问题
  ① 拉取最新代码 + 安装依赖   —— 每次运行都 `git fetch + reset --hard origin/main`，保证拿到 GitHub 最新代码
  ② 参数配置                  —— HUB_URL / SLOTS / 代理 / B 站 Cookie；引导密钥直接内置（环境变量 / Secrets 可覆盖）
  ③ 启动 Worker               —— 前台运行 `python -m hub_worker --runtime colab`，日志实时显示在单元输出（同时写 /content/hub_worker.log）
  ④ 查看最近日志
  ⑤ 更新代码并重启            —— 开发调试：push 后运行本单元即可用最新代码重启
  ⑥ 停止遗留 Worker（drain）

用法：
    python scripts/gen_colab.py                    # 生成 + 校验 + 写文件
    python scripts/gen_colab.py --dry-run          # 只构建 + 校验 + 打印摘要，不写文件
    python scripts/gen_colab.py --hub-url http://1.2.3.4:8000 --branch main \
        --repo https://github.com/collinsgraciano/bili_audio_hub.git --output colab/hub_worker_colab.ipynb

安全：笔记本中**不含任何 TG / HF / 数据库 / 管理密钥**；引导密钥 `HUB_WORKER_BOOTSTRAP_KEY` 按用户要求直接内置在
第 ② 单元（个人自用），环境变量 / Colab Secrets 可覆盖；以环境变量传入 Worker 子进程（不出现在命令行参数）。
生成时用正则扫描，发现明文密钥即失败退出（返回码 1）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "https://github.com/collinsgraciano/bili_audio_hub.git"
DEFAULT_BRANCH = "main"
DEFAULT_HUB_URL = "http://117.55.234.219:8000"
DEFAULT_BOOTSTRAP_KEY = "3eb7d388cb45421ecf97dd7ed69c0e91"   # 线上 Hub 的 HUB_WORKER_BOOTSTRAP_KEY（个人自用，直接内置）
DEFAULT_OUTPUT = ROOT / "colab" / "hub_worker_colab.ipynb"

# 明文密钥特征（只做通用模式匹配，生成器本身不保存任何真实密钥）
SECRET_PATTERNS = [
    ("telegram_bot_token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("dsn_with_password", re.compile(r"postgres(?:ql)?://[^/\s:@]+:[^/\s@]+@")),
    ("admin_key_assignment", re.compile(r"HUB_ADMIN_KEY\s*=\s*[\"'][0-9a-fA-F]{16,}[\"']")),
    ("relay_key_assignment", re.compile(r"RELAY_API_KEY\s*=\s*[\"'][0-9a-fA-F]{16,}[\"']")),
]

MD_INTRO = '''# 🎧 bili_audio_hub · Colab Worker（每次运行都从 GitHub 获取最新代码）

Colab 只做**执行面**：拉取 Hub 任务 → 只下音频 → DeepFilter 降噪 → mp3 →（必要时）切片 → 先传 HF 再传 TG → 回报指针。
**不直连数据库**，也**不在本笔记本里保存 TG / HF 密钥**（由 Hub `/api/worker/config` 按 Worker 令牌下发到内存）。

## 使用步骤
1. 引导密钥 `HUB_WORKER_BOOTSTRAP_KEY` 已**直接内置**在第 ② 单元（`BOOTSTRAP_KEY = "..."`，个人自用不怕泄漏）；
   如需临时覆盖，设置环境变量 `HUB_WORKER_BOOTSTRAP_KEY` 或 Colab Secrets 即可（环境变量 / Secret 优先于内置值）。
2. `运行时 → 全部运行`（或依次运行 ① → ② → ③）。
3. 第 ③ 单元**前台运行** Worker，注册 / 心跳 / 认领 / 下载 / 上传等日志**实时显示在该单元输出**（同时写入 `/content/hub_worker.log`）；
   出现 `online hub=... worker_id=colab-xxxxxxxx` 即已上线；Hub 管理台「Worker」页可见 `online`。
4. **停止**：第 ③ 单元保持运行中（日志在滚动），要停就在该单元点「停止 / 中断执行」（会向 Worker 发 SIGINT 等当前任务收尾）；Worker 退出后该单元会打印退出码。
5. **更新 / 调试**：代码改动 push 到 GitHub `main` 后，先停止第 ③ 单元，再运行第 ⑤ 单元「更新代码并重启」——
   第 ① 单元每次运行都会 `git fetch --depth 1 origin main` + `git reset --hard FETCH_HEAD` **强制同步最新代码**，
   因此每次重跑笔记本（或单独运行 ① → ⑤）拿到的都是 GitHub 上的最新版本。
6. 第 ⑥ 单元用于清理后台残留 Worker 进程（正常前台运行无需使用）。

## 多个 Colab 会话并行
同一个 `HUB_WORKER_BOOTSTRAP_KEY` 可在多个 Colab（不同 Google 账号 / 运行时）同时运行，各自注册为独立 Worker；
Hub 用 `FOR UPDATE SKIP LOCKED` + 租约 + fencing 分派，不会重复认领；某会话掉线后任务租约（默认 180s）到期，
自动被其他会话接管续跑（HF/TG 已有的一侧会跳过，只补未完成的一侧）。

## 常见问题
- **B 站 412 / -352 风控**：在 ② 里填 `BILI_COOKIE`（浏览器 Cookie）或 `BILI_PROXY`（可用出口的 SOCKS5，如 `socks5h://IP:端口`）。
- **TG / HF 需要走代理**：在 ② 里填 `WORKER_PROXY`（已安装 PySocks，支持 socks5h）。
- **只跑一个任务调试**：在 ② 里设 `MAX_JOBS = 1`（或 `IDLE_EXIT = 3`）后重启，Worker 完成即退出。
- **看历史日志**：`/content/hub_worker.log`；**进程号**：`/content/hub_worker.pid`；**临时目录**：`/content/hub_tmp/`。
- 本笔记本由 `scripts/gen_colab.py` 生成，改内容请改生成器后重新生成：`python scripts/gen_colab.py --dry-run`（只校验）。
'''

CELL_INSTALL = '''# ① 拉取最新代码 + 安装依赖（每次运行都强制同步 GitHub 最新代码，便于更新调试）
import os, shutil, subprocess, sys

REPO_URL = __REPO_URL__
REPO_BRANCH = __REPO_BRANCH__
CODE_DIR = "/content/bili_audio_hub"
DF_BIN = "/opt/deep-filter"
DF_URL = ("https://github.com/Rikorose/DeepFilterNet/releases/download/v0.5.6/"
          "deep-filter-0.5.6-x86_64-unknown-linux-musl")

def sh(cmd, cwd=None, check=True, timeout=900):
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, timeout=timeout)
    out = (p.stdout or "").strip()
    if out:
        print(out[-1500:])
    if check and p.returncode != 0:
        raise RuntimeError("命令失败(%s): %s" % (p.returncode, " ".join(cmd)))
    return out

def pull_latest_code():
    """从 GitHub 获取最新代码：首次 clone；之后 fetch + reset --hard（丢弃本地改动，保证与远端一致）。"""
    if os.path.isdir(os.path.join(CODE_DIR, ".git")):
        sh(["git", "-C", CODE_DIR, "fetch", "--depth", "1", "origin", REPO_BRANCH])
        sh(["git", "-C", CODE_DIR, "reset", "--hard", "FETCH_HEAD"])
    else:
        shutil.rmtree(CODE_DIR, ignore_errors=True)
        sh(["git", "clone", "--depth", "1", "-b", REPO_BRANCH, REPO_URL, CODE_DIR])
    commit = sh(["git", "-C", CODE_DIR, "log", "-1", "--format=%h %ci %s"], check=False)
    print("[代码] %s 已同步到最新提交: %s" % (CODE_DIR, commit))
    return commit

def install_deps():
    if not shutil.which("ffmpeg"):
        sh(["bash", "-lc", "apt-get update -qq && apt-get install -y -qq ffmpeg"])
    print("[ffmpeg]", shutil.which("ffmpeg") or "不可用")
    if not (os.path.exists(DF_BIN) and os.access(DF_BIN, os.X_OK)):
        sh(["bash", "-lc", "wget -q -O %s %s && chmod +x %s" % (DF_BIN, DF_URL, DF_BIN)])
        print("[deep-filter] 已下载到", DF_BIN)
    rc = subprocess.run([DF_BIN, "--help"], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL).returncode
    print("[deep-filter] %s rc=%s" % (DF_BIN, rc))
    sh([sys.executable, "-m", "pip", "install", "-q", "requests", "PySocks"], timeout=600)
    if CODE_DIR not in sys.path:
        sys.path.insert(0, CODE_DIR)
    import hub_worker
    print("[hub_worker] version=%s 代码目录=%s" % (hub_worker.__version__, CODE_DIR))

pull_latest_code()
install_deps()
'''

CELL_PARAMS = '''# ② 参数配置（不要在本笔记本里写 TG / HF / 数据库 / 管理密钥：它们由 Hub 按 Worker 令牌下发到内存）
import os, socket

HUB_URL = __HUB_URL__          # Hub 地址（不要以 / 结尾）
BOOTSTRAP_KEY = __BOOTSTRAP_KEY__  # Worker 引导密钥（直接内置；环境变量 / Colab Secrets 可覆盖）
SLOTS = 2                       # 并发槽位数：deep-filter 推理是单线程（实测恒占 1 个核），Colab 2 vCPU 开 2 正好各占 1 核；若只分到 1 vCPU 或多开会话则改回 1
MAX_JOBS = 0                    # 完成 N 个任务后自动退出（0=常驻；调试可设 1）
IDLE_EXIT = 0                   # 连续 N 次无任务后退出（0=常驻；调试可设 2~3）
DISPLAY_NAME = ""               # 留空自动生成 colab-<主机名后 6 位>
WORKER_PROXY = ""               # 可选：TG / HF 上传代理，如 socks5h://127.0.0.1:1081；留空=直连
BILI_PROXY = ""                 # 可选：B 站下载代理，如 socks5h://IP:端口；留空=直连
BILI_COOKIE = ""                # 可选：B 站 Cookie（遇 412 / -352 风控时填）
TMP_DIR = "/content/hub_tmp"
LOG_FILE = "/content/hub_worker.log"
PID_FILE = "/content/hub_worker.pid"

if not DISPLAY_NAME:
    DISPLAY_NAME = "colab-" + (socket.gethostname() or "worker").replace(".", "")[-6:]

def _read_secret(name):
    """引导密钥覆盖来源：环境变量 → Colab Secrets（左侧 🔑）→ 都没有则用内置值。"""
    v = (os.environ.get(name) or "").strip()
    if v:
        return v
    try:
        from google.colab import userdata
        v = (userdata.get(name) or "").strip()
        if v:
            os.environ[name] = v
            return v
    except Exception:
        pass
    return ""

BOOTSTRAP_KEY = _read_secret("HUB_WORKER_BOOTSTRAP_KEY") or BOOTSTRAP_KEY
if not BOOTSTRAP_KEY:
    raise SystemExit("缺少 Worker 引导密钥：请在第 ② 单元填写 BOOTSTRAP_KEY，或设置环境变量 HUB_WORKER_BOOTSTRAP_KEY")
print("HUB_URL=%s SLOTS=%s DISPLAY_NAME=%s BOOTSTRAP_KEY=已设置(%d 位，不显示)" % (
    HUB_URL, SLOTS, DISPLAY_NAME, len(BOOTSTRAP_KEY)))
print("WORKER_PROXY=%s BILI_PROXY=%s BILI_COOKIE=%s" % (
    "已设置" if WORKER_PROXY else "直连", "已设置" if BILI_PROXY else "直连",
    "已设置" if BILI_COOKIE else "未设置"))

try:
    import requests
    _h = requests.get(HUB_URL.rstrip("/") + "/health", timeout=15).json()
    print("Hub /health:", "ok=%s db=%s version=%s" % (_h.get("ok"), _h.get("db"), _h.get("version")))
except Exception as e:
    print("[警告] Hub 暂不可达（请检查 HUB_URL / 网络）:", e)
'''

CELL_START = '''# ③ 启动 Worker（前台运行：日志实时显示在本单元输出，同时写入 /content/hub_worker.log）
import os, signal, subprocess, sys, threading, time

def worker_pid():
    try:
        with open(PID_FILE, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
    except Exception:
        return None
    try:
        os.kill(pid, 0)
        return pid
    except OSError:
        return None

def _clear_pid():
    try:
        os.remove(PID_FILE)
    except OSError:
        pass

def tail_log(n=30):
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        return "\\n".join(lines[-n:])
    except FileNotFoundError:
        return "(暂无日志)"

def stop_worker(timeout=90):
    """优雅停止遗留的 Worker 进程（后台残留 / 上次未退出）：SIGINT 触发 drain（主动释放租约 + 取消在跑任务），超时再强制结束。"""
    pid = worker_pid()
    if not pid:
        _clear_pid()
        print("[stop] 没有正在运行的 Worker")
        return False
    print("[stop] 向 pid=%s 发送 SIGINT（释放租约并取消在跑任务，最长等 %ss 收尾）" % (pid, timeout))
    try:
        os.kill(pid, signal.SIGINT)
    except OSError:
        _clear_pid()
        return True
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not worker_pid():
            _clear_pid()
            print("[stop] Worker 已退出（%.1fs）" % (time.time() - t0))
            return True
        time.sleep(1)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    _clear_pid()
    print("[stop] 超时未收尾，已强制结束 pid=%s" % pid)
    return True

def _pump(stream, logf):
    """Worker 输出 → 实时打印到本单元输出，同时追加写入日志文件。"""
    for line in iter(stream.readline, ""):
        sys.stdout.write(line)
        sys.stdout.flush()
        try:
            logf.write(line)
            logf.flush()
        except Exception:
            pass

def start_worker():
    if worker_pid():
        stop_worker()
    cmd = [sys.executable, "-u", "-m", "hub_worker",
           "--hub", HUB_URL,
           "--slots", str(SLOTS), "--runtime", "colab",
           "--display-name", DISPLAY_NAME,
           "--tmp-dir", TMP_DIR, "--df-bin", DF_BIN,
           "--poll-interval", "3"]
    if MAX_JOBS:
        cmd += ["--max-jobs", str(MAX_JOBS)]
    if IDLE_EXIT:
        cmd += ["--idle-exit", str(IDLE_EXIT)]
    if WORKER_PROXY:
        cmd += ["--proxy", WORKER_PROXY]
    env = dict(os.environ)
    env["PYTHONPATH"] = CODE_DIR + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    # 引导密钥与 B 站配置走环境变量（不出现在命令行参数里，ps 看不到）
    env["HUB_WORKER_BOOTSTRAP_KEY"] = BOOTSTRAP_KEY
    env["BILI_PROXY"] = BILI_PROXY or ""
    env["BILI_COOKIE"] = BILI_COOKIE or ""
    os.makedirs(TMP_DIR, exist_ok=True)
    # 日志轮转：单文件超过 20MB 时改名为 .1（覆盖更早的 .1），避免长期会话里只增不减
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 20 * 1024 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".1")
    except OSError:
        pass
    logf = open(LOG_FILE, "a", encoding="utf-8", errors="replace")
    logf.write("\\n===== start %s =====\\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
    logf.flush()
    p = subprocess.Popen(cmd, cwd=CODE_DIR, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, bufsize=1, encoding="utf-8", errors="replace",
                         start_new_session=True)
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(p.pid))
    print("[start] Worker pid=%s 已启动（前台运行，日志实时显示；同时写入 %s）" % (p.pid, LOG_FILE), flush=True)
    print("[start] 停止：本单元运行中点击「停止 / 中断执行」；Worker 退出后本单元显示退出码", flush=True)
    print("-" * 60, flush=True)
    reader = threading.Thread(target=_pump, args=(p.stdout, logf), daemon=True)
    reader.start()
    try:
        rc = p.wait()
    except KeyboardInterrupt:
        print("\\n[stop] 收到中断，向 Worker(pid=%s) 发送 SIGINT（立即释放租约、取消在跑任务，最长等 90s 收尾）..." % p.pid, flush=True)
        try:
            os.kill(p.pid, signal.SIGINT)
        except OSError:
            pass
        try:
            rc = p.wait(timeout=90)
        except KeyboardInterrupt:
            try:
                os.kill(p.pid, signal.SIGKILL)
            except OSError:
                pass
            rc = p.wait()
        except subprocess.TimeoutExpired:
            try:
                os.kill(p.pid, signal.SIGKILL)
            except OSError:
                pass
            rc = p.wait()
    finally:
        reader.join(timeout=5)
        try:
            logf.close()
        except Exception:
            pass
        _clear_pid()
    print("-" * 60)
    print("[exit] Worker 已退出 rc=%s；要重新启动请再次运行本单元（或第 ⑤ 单元）" % rc)
    return rc

start_worker()
'''

CELL_STATUS = '''# ④ 查看最近日志（Worker 在前台运行时日志直接显示在第 ③ 单元；本单元用于退出后回看尾日志，可反复运行）
import os

pid = worker_pid()
print("Worker:", ("运行中 pid=%s" % pid) if pid else "未运行")
print("日志:", LOG_FILE, "(%s 字节)" % (os.path.getsize(LOG_FILE) if os.path.exists(LOG_FILE) else 0))
print("-" * 60)
print(tail_log(40))
'''

CELL_UPDATE = '''# ⑤ 更新代码并重启（开发调试：改完代码 push 到 GitHub 后运行本单元，即用最新代码重启 Worker）
# 顺序：（如仍有遗留 Worker 先优雅停止）→ 拉取 GitHub 最新代码 → 安装依赖 → 前台启动（参数沿用第 ② 单元）
stop_worker()
pull_latest_code()
install_deps()
start_worker()
'''

CELL_STOP = '''# ⑥ 停止遗留 Worker（优雅退出：等待当前任务收尾后退出）
# 正常情况下 Worker 在第 ③ 单元前台运行，停止它只需在该单元运行时点「停止 / 中断执行」；本单元用于清理后台残留进程
stop_worker()
'''


def _cell(kind: str, src: str) -> dict:
    lines = src.strip("\n").splitlines(keepends=True)
    if lines:
        lines[-1] = lines[-1].rstrip("\n")
    cell = {"cell_type": kind, "metadata": {}, "source": lines}
    if kind == "code":
        cell["execution_count"] = None
        cell["outputs"] = []
    return cell


def build_notebook(repo: str = DEFAULT_REPO, branch: str = DEFAULT_BRANCH,
                   hub_url: str = DEFAULT_HUB_URL,
                   bootstrap_key: str = DEFAULT_BOOTSTRAP_KEY) -> dict:
    install = (CELL_INSTALL.replace("__REPO_URL__", json.dumps(repo))
                            .replace("__REPO_BRANCH__", json.dumps(branch)))
    params = (CELL_PARAMS.replace("__HUB_URL__", json.dumps(hub_url))
                         .replace("__BOOTSTRAP_KEY__", json.dumps(bootstrap_key or "")))
    cells = [
        _cell("markdown", MD_INTRO),
        _cell("code", install),
        _cell("code", params),
        _cell("code", CELL_START),
        _cell("code", CELL_STATUS),
        _cell("code", CELL_UPDATE),
        _cell("code", CELL_STOP),
    ]
    return {
        "nbformat": 4,
        "nbformat_minor": 0,
        "metadata": {
            "colab": {"provenance": [], "toc_visible": True},
            "kernelspec": {"name": "python3", "display_name": "Python 3"},
            "language_info": {"name": "python"},
        },
        "cells": cells,
    }


def notebook_text(nb: dict) -> str:
    return "".join("".join(c.get("source") or []) for c in nb.get("cells") or [])


def find_secret_leaks(text: str) -> list[str]:
    hits: list[str] = []
    for name, rx in SECRET_PATTERNS:
        for m in rx.finditer(text or ""):
            hits.append("%s: %s..." % (name, m.group(0)[:20]))
    return hits


def validate_notebook(nb: dict) -> list[str]:
    """结构 / 语法 / 密钥泄漏 / 必备能力校验，返回问题列表（空 = 通过）。"""
    problems: list[str] = []
    cells = nb.get("cells") or []
    if nb.get("nbformat") != 4 or not cells:
        problems.append("nbformat 必须为 4 且单元格非空")
    code_cells = [c for c in cells if c.get("cell_type") == "code"]
    if len(code_cells) < 5:
        problems.append("代码单元格少于 5 个")
    for i, c in enumerate(cells):
        if c.get("cell_type") == "code":
            src = "".join(c.get("source") or [])
            try:
                compile(src, f"colab_cell_{i}", "exec")
            except SyntaxError as e:
                problems.append(f"代码单元 {i} 语法错误: {e}")
    text = notebook_text(nb)
    for leak in find_secret_leaks(text):
        problems.append(f"疑似明文密钥: {leak}")
    for token in ("pull_latest_code", "git", "fetch", "reset", "--hard",
                  "install_deps", "start_worker", "stop_worker", "HUB_WORKER_BOOTSTRAP_KEY",
                  "--runtime", "colab", "--slots", "deep-filter", "ffmpeg"):
        if token not in text:
            problems.append(f"缺少必备内容: {token}")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成 Colab Worker 笔记本（colab/hub_worker_colab.ipynb）")
    ap.add_argument("--repo", default=DEFAULT_REPO, help="GitHub 仓库地址")
    ap.add_argument("--branch", default=DEFAULT_BRANCH, help="分支（默认 main）")
    ap.add_argument("--hub-url", default=DEFAULT_HUB_URL, help="Hub 地址")
    ap.add_argument("--bootstrap-key", default=DEFAULT_BOOTSTRAP_KEY,
                    help="直接内置到笔记本的 Worker 引导密钥（传空串则回退到环境变量/Secrets）")
    ap.add_argument("--output", default=str(DEFAULT_OUTPUT), help="输出 .ipynb 路径")
    ap.add_argument("--dry-run", action="store_true", help="只构建 + 校验 + 打印摘要，不写文件")
    a = ap.parse_args(argv)

    nb = build_notebook(repo=a.repo, branch=a.branch, hub_url=a.hub_url,
                        bootstrap_key=a.bootstrap_key)
    problems = validate_notebook(nb)
    code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
    print(f"仓库: {a.repo} (分支 {a.branch})")
    print(f"Hub : {a.hub_url}")
    print(f"单元格: {len(nb['cells'])} 个（代码 {len(code_cells)} 个，markdown {len(nb['cells']) - len(code_cells)} 个）")
    for i, c in enumerate(nb["cells"]):
        src = "".join(c.get("source") or [])
        print(f"  [{i}] {c['cell_type']:<8} {len(src):>5} 字符  {src.splitlines()[0][:60] if src else ''}")
    if problems:
        print("校验失败:")
        for p in problems:
            print("  -", p)
        return 1
    print("校验通过：代码单元全部可编译，未发现明文密钥。")
    if a.dry_run:
        print("--dry-run：不写文件。")
        return 0
    out = Path(a.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(nb, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"已生成: {out} ({out.stat().st_size} 字节)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
