"""Colab 笔记本生成器 scripts/gen_colab.py 的测试（纯本地，不访问网络 / 数据库）。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_gen():
    spec = importlib.util.spec_from_file_location("gen_colab", ROOT / "scripts" / "gen_colab.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load_gen()


def _text(nb: dict) -> str:
    return "".join("".join(c.get("source") or []) for c in nb["cells"])


def test_build_notebook_structure_compile_and_markers():
    nb = gen.build_notebook()
    assert nb["nbformat"] == 4
    assert nb["metadata"]["kernelspec"]["name"] == "python3"
    cells = nb["cells"]
    assert cells[0]["cell_type"] == "markdown"
    code = [c for c in cells if c["cell_type"] == "code"]
    assert len(code) >= 6
    # 所有代码单元都能编译（纯 Python，不含 shell 魔法）
    for i, c in enumerate(code):
        compile("".join(c["source"]), f"cell{i}", "exec")
    text = _text(nb)
    # 每次运行都从 GitHub 拉最新代码：fetch + reset --hard（不是只 clone 一次）
    for marker in ("git", "fetch", "--depth", "1", "reset", "--hard", "FETCH_HEAD",
                   "pull_latest_code", "install_deps"):
        assert marker in text, marker
    # 默认仓库 / 分支 / Hub 地址
    assert "https://github.com/collinsgraciano/bili_audio_hub.git" in text
    assert 'REPO_BRANCH = "main"' in text
    assert 'HUB_URL = "http://117.55.234.219:8000"' in text
    # Worker 启动参数与可调项
    for marker in ("start_worker", "stop_worker", "--runtime", '"colab"', "--slots",
                   "--tmp-dir", "--df-bin", "deep-filter", "ffmpeg",
                   "HUB_WORKER_BOOTSTRAP_KEY", "MAX_JOBS", "IDLE_EXIT",
                   "WORKER_PROXY", "BILI_PROXY", "BILI_COOKIE", "tail_log"):
        assert marker in text, marker
    # 引导密钥走环境变量传给子进程，不出现在命令行参数里
    assert 'env["HUB_WORKER_BOOTSTRAP_KEY"] = BOOTSTRAP_KEY' in text
    assert '"--bootstrap-key"' not in text
    # ③ 前台运行 Worker，日志实时显示在本单元（不再重定向到后台日志文件）
    for marker in ("前台运行", "日志实时显示", "stdout=subprocess.PIPE", "threading.Thread", "_pump"):
        assert marker in text, marker
    assert "stdout=lf" not in text and "start_new_session=True" in text
    # 引导密钥直接内置在第 ② 单元（个人自用），默认值已写入
    assert f'BOOTSTRAP_KEY = "{gen.DEFAULT_BOOTSTRAP_KEY}"' in text
    assert gen.DEFAULT_BOOTSTRAP_KEY in text
    # 笔记本内不得包含 TG / HF / DB 密钥字样
    for forbidden in ("TG_BOT_TOKENS", "HF_AUDIO_TOKEN", "POSTGRES", "HUB_ADMIN_KEY", "HUB_DSN"):
        assert forbidden not in text, forbidden


def test_validate_notebook_passes_and_custom_args_reflected():
    nb = gen.build_notebook(repo="https://github.com/example/demo.git", branch="dev",
                            hub_url="http://10.0.0.5:9000", bootstrap_key="demo-bootstrap-key")
    assert gen.validate_notebook(nb) == []
    text = _text(nb)
    assert 'REPO_URL = "https://github.com/example/demo.git"' in text
    assert 'REPO_BRANCH = "dev"' in text
    assert 'HUB_URL = "http://10.0.0.5:9000"' in text
    assert 'BOOTSTRAP_KEY = "demo-bootstrap-key"' in text
    # 传空串 = 不内置，回退到环境变量 / Colab Secrets
    nb_empty = gen.build_notebook(bootstrap_key="")
    assert 'BOOTSTRAP_KEY = ""' in _text(nb_empty)


def test_find_secret_leaks_detects_tokens_and_clean_notebook_is_clean():
    assert gen.find_secret_leaks(_text(gen.build_notebook())) == []
    assert gen.find_secret_leaks("http://117.55.234.219:8000 colab-abc123") == []
    leaks = gen.find_secret_leaks("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
    assert any(x.startswith("telegram_bot_token") for x in leaks)
    leaks = gen.find_secret_leaks("token = hf_" + "a" * 34)
    assert any(x.startswith("hf_token") for x in leaks)
    leaks = gen.find_secret_leaks("postgresql://hub_app:secret@db:5432/bili_hub")
    assert any(x.startswith("dsn_with_password") for x in leaks)
    leaks = gen.find_secret_leaks('HUB_ADMIN_KEY = "0123456789abcdef0123456789abcdef"')
    assert any(x.startswith("admin_key_assignment") for x in leaks)


def test_validate_rejects_syntax_error_and_leak():
    nb = gen.build_notebook()
    nb["cells"][1]["source"] = ["def broken(:\n", "    pass\n"]
    problems = gen.validate_notebook(nb)
    assert any("语法错误" in p for p in problems)

    nb2 = gen.build_notebook()
    nb2["cells"][2]["source"] = nb2["cells"][2]["source"] + [
        '\nBOT = "1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"\n']
    problems2 = gen.validate_notebook(nb2)
    assert any("疑似明文密钥" in p for p in problems2)


def test_cli_dry_run_does_not_write_and_normal_run_writes(tmp_path):
    out = tmp_path / "nested" / "hub_worker_colab.ipynb"
    assert gen.main(["--output", str(out), "--dry-run"]) == 0
    assert not out.exists()
    assert gen.main(["--output", str(out)]) == 0
    assert out.exists()
    nb = json.loads(out.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4 and len(nb["cells"]) == 7
    assert gen.validate_notebook(nb) == []


def test_committed_notebook_is_up_to_date():
    """仓库里的 colab/hub_worker_colab.ipynb 必须与生成器输出一致（改生成器后要重新生成并提交）。"""
    committed_path = ROOT / "colab" / "hub_worker_colab.ipynb"
    assert committed_path.exists(), "缺少 colab/hub_worker_colab.ipynb（运行 python scripts/gen_colab.py）"
    committed = json.loads(committed_path.read_text(encoding="utf-8"))
    assert committed == gen.build_notebook()
