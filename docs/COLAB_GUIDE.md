# Colab Worker 使用指南（阶段二）

> 笔记本：`colab/hub_worker_colab.ipynb`（由 `scripts/gen_colab.py` 生成，勿手改 `.ipynb`；改内容请改生成器后 `python scripts/gen_colab.py` 重新生成并提交）。
>
> 设计要点：Colab 只做执行面（只下音频 → DeepFilter → mp3 → 切片 → 先 HF 后 TG → 回报指针），**不直连数据库**，笔记本里**不含任何 TG / HF / 数据库 / 管理密钥**；引导密钥 `HUB_WORKER_BOOTSTRAP_KEY` **直接内置在第 ② 单元**（个人自用，环境变量 / Colab Secrets 可覆盖）；**每次运行都从 GitHub 强制同步最新代码**，方便更新调试。

## 1. 打开笔记本

方式 A（推荐，直链）：

```
https://colab.research.google.com/github/collinsgraciano/bili_audio_hub/blob/main/colab/hub_worker_colab.ipynb
```

方式 B：在 Colab 里 `文件 → 打开笔记本 → GitHub`，粘贴 `https://github.com/collinsgraciano/bili_audio_hub` 后选择 `colab/hub_worker_colab.ipynb`。

> 打开的只是「笔记本外壳」；代码本体在第 ① 单元运行时从 GitHub `main` 拉取（`/content/bili_audio_hub`），所以代码改动**不需要**重新上传笔记本。只有 `gen_colab.py` 改了单元格内容时，才需要重新生成并提交 `.ipynb`，或直接上传新的 `.ipynb`。

## 2. 引导密钥（已内置，无需配置）

第 ② 单元已直接写死 `BOOTSTRAP_KEY = "3eb7d388cb45421ecf97dd7ed69c0e91"`（线上 Hub 的 `HUB_WORKER_BOOTSTRAP_KEY`，个人使用场景下不介意明文入库）。

- 覆盖优先级：环境变量 `HUB_WORKER_BOOTSTRAP_KEY` → Colab Secrets（同名）→ 内置值。什么都不配就直接用内置值。
- 如需换密钥：改 `scripts/gen_colab.py` 的 `DEFAULT_BOOTSTRAP_KEY` 后重新生成并提交 `.ipynb`，或生成时传 `--bootstrap-key <值>`；传 `--bootstrap-key ""` 则不在笔记本中内置。
- 旧方式（左侧 🔑 Secrets 添加 `HUB_WORKER_BOOTSTRAP_KEY`）仍然兼容，但不再是必需步骤。

## 3. 运行

`运行时 → 全部运行`（或依次运行 ① → ② → ③）：

| 单元 | 作用 | 说明 |
| --- | --- | --- |
| ① | 拉取最新代码 + 安装依赖 | `git clone --depth 1`（首次）或 `git fetch --depth 1 origin main` + `git reset --hard FETCH_HEAD`（之后每次）；装 `ffmpeg`、`deep-filter 0.5.6` 到 `/opt/deep-filter`、`pip install requests PySocks`；打印同步到的提交与 `hub_worker.__version__` |
| ② | 参数配置 | `HUB_URL` / `SLOTS` / `MAX_JOBS` / `IDLE_EXIT` / `DISPLAY_NAME` / `WORKER_PROXY` / `BILI_PROXY` / `BILI_COOKIE`；读引导密钥并探测 Hub `/health` |
| ③ | 启动 Worker | 后台子进程 `python -u -m hub_worker --hub ... --slots ... --runtime colab --display-name ... --tmp-dir /content/hub_tmp --df-bin /opt/deep-filter --poll-interval 3`；日志 `/content/hub_worker.log`，PID `/content/hub_worker.pid`；等待 8s 后打印最近 25 行日志 |
| ④ | 查看状态与日志 | 进程是否存活 + 最近 40 行日志（可反复运行） |
| ⑤ | **更新代码并重启** | `stop_worker()` → `pull_latest_code()` → `install_deps()` → `start_worker()`，参数沿用第 ② 单元 |
| ⑥ | 优雅停止 | `stop_worker()`：SIGINT 触发 Worker drain（等当前任务收尾，最长 90s），超时 SIGKILL |

上线成功的标志（第 ④ 单元日志第一行）：

```
[HH:MM:SS][colab-xxxxxxxx] online hub=http://117.55.234.219:8000 slots=2 local=False ... hf_repo=PeterllTaylor/tg-aduio tg_chat=-1003687236241 bots=14 hb=30.0s
```

同时 Hub 管理台「Worker」页出现 `colab-xxxxxxxx online`（`runtime=colab`、槽位数、心跳时间）。

## 4. 更新 / 调试流程（每次运行都取最新代码）

1. 本地改代码 → 本地 `pytest` 通过 → `git push origin main`。
2. Colab 里运行第 ⑤ 单元（或直接 `运行时 → 全部运行` 重跑整本）：会自动停旧 Worker → `git fetch + reset --hard origin/main` → 装依赖 → 用新代码重启。
3. 验证：第 ④ 单元日志第一行会重新打印 `online ...`（新 `worker_id`），`/content/bili_audio_hub` 内 `git log -1` 与 GitHub 最新提交一致。
4. 只调试单个任务：第 ② 单元设 `MAX_JOBS = 1`（完成 1 个即自动退出）或 `IDLE_EXIT = 3`（连续 3 次空 claim 即退出），再跑 ⑤。
5. 彻底重来：`⑥` 停 Worker → 删除 `/content/bili_audio_hub`、`/content/hub_worker.pid` → 重跑 ①~③。

> 第 ① 单元用 `reset --hard FETCH_HEAD`，会丢弃 `/content/bili_audio_hub` 里的本地改动（Colab 上要改代码请走 GitHub，不要只在 Colab 里改）。

## 5. 参数说明（第 ② 单元）

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `HUB_URL` | `http://117.55.234.219:8000` | Hub 地址（不带结尾 `/`）；生成器 `--hub-url` 可改默认值 |
| `SLOTS` | `2` | 并发槽位数（每槽同时处理 1 章）。免费 Colab 2 vCPU 建议 1~2，Pro 3~4；实际吞吐以《Colab 运行基线报告》为准 |
| `MAX_JOBS` | `0` | 完成 N 个任务后自动退出（0=常驻） |
| `IDLE_EXIT` | `0` | 连续 N 次无任务后退出（0=常驻） |
| `DISPLAY_NAME` | 自动 `colab-<主机名后6位>` | 管理台 Worker 列表显示名；同一账号多开时便于区分 |
| `WORKER_PROXY` | 空（直连） | TG / HF 上传代理，如 `socks5h://127.0.0.1:1081`（PySocks 已装） |
| `BILI_PROXY` | 空（直连） | B 站下载代理（`view` / `playurl` / 音频流）。注意 `hub_worker/bili_api.py` 会把该代理同时写入进程环境变量（`HTTP_PROXY/HTTPS_PROXY`），设置后整个 Worker 子进程出站都会走它；若只想代理 B 站，请在 Hub 侧或改用 `BILI_COOKIE` |
| `BILI_COOKIE` | 空 | B 站浏览器 Cookie 字符串（遇 412 / -352 风控时尝试；由环境变量 `BILI_COOKIE` 传入 Worker） |
| `TMP_DIR` | `/content/hub_tmp` | 任务临时目录（`job_<id>/`，成功即删；失败保留到会话结束） |
| `LOG_FILE` / `PID_FILE` | `/content/hub_worker.log`、`/content/hub_worker.pid` | 日志与进程号文件 |

Worker 从 Hub `/api/worker/config` 拉取：`TG_CHAT_ID`、14 个 Bot Token、`HF_AUDIO_REPO`/`HF_AUDIO_TOKEN`/`HF_REVISION`、切片/码率/降噪/超时/租约/心跳等（管理台「配置中心」可改，标「Worker」的项需重启 Worker 或重新拉取才生效）。

## 6. 多会话并行

- 同一 `HUB_WORKER_BOOTSTRAP_KEY` 可在多个 Colab 会话（不同 Google 账号或不同运行时）同时运行，每次注册都得到独立 `worker_id`（`colab-<8hex>`）与独立令牌。
- Hub 用 `FOR UPDATE SKIP LOCKED` 认领 + 唯一索引 `uq_hub_jobs_active_chapter` + 租约（默认 180s，心跳 30s 续租）+ fencing（`job_id+worker_id+attempt`），**不会重复认领、不会重复上传**：HF 同键覆盖幂等（上传前 HEAD 命中跳过）；失败/重试时若 HF 已传只补 TG（或反之）。
- 某会话被回收/断网：心跳停止，租约到期后看门狗（15s 周期）回收任务，其他会话自动接管续跑。
- 注意：Colab 运行时会被回收（数小时限制）；建议多个账号轮换，配合 `SLOTS=2`。

## 7. 常见问题排查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| ② 报「缺少 Worker 引导密钥」 | `BOOTSTRAP_KEY` 被清空且未设环境变量/Secret | 直接在第 ② 单元填回引导密钥，或设 `HUB_WORKER_BOOTSTRAP_KEY` |
| ② 显示 `[警告] Hub 暂不可达` | `HUB_URL` 写错 / Hub 未启动 / 网络不通 | 浏览器打开 `HUB_URL/health` 确认；或在服务器 `bash scripts/deploy/git-server-deploy.sh` 检查 |
| ③ 日志 `401 BOOTSTRAP_INVALID` / `WORKER_DISABLED` | 引导密钥不对（线上已轮换），或该 Worker 被管理台禁用 | 从线上 `/root/bili_audio_hub/config/.env.local` 取最新 `HUB_WORKER_BOOTSTRAP_KEY` 更新生成器内置值；Worker 被禁用则在管理台「Worker」页点「启用」或重新注册 |
| 日志 `web 空间接口失败...回退 App 投稿接口` | Hub 侧扫描，不属于 Worker | 正常回退提示，无需处理 |
| Worker 日志 B 站 `HTTP 412` / `-352` / `BILI_RISK` | Colab 出口 IP 被 B 站风控 | ② 填 `BILI_COOKIE`（有效浏览器 Cookie）或 `BILI_PROXY`（可用出口 SOCKS5），重启 Worker |
| `DF_UNAVAILABLE` / `DF_FAILED` | `/opt/deep-filter` 未下载成功或无执行权限 | 重跑 ①（`install_deps()` 会重新下载并 `chmod +x`）；确认 `deep-filter --help` 返回 0/2 |
| TG 上传超时 / 429 | socks 代理慢 / Bot 限流 | `BotPool` 会自动换 Bot 冷却；保持标量超时（代码已处理）；频繁 429 则降 `SLOTS` 或加 Bot |
| 想确认当前跑的是哪份代码 | — | ④ 单元日志首行 `online ...` 前的启动时间 + ① 单元打印的提交号；容器内 `/content/bili_audio_hub` 可 `git log -1` |
| 子进程还在但日志不更新 | 可能卡在下载/DF/上传 | ④ 看最后阶段；等待 `JOB_TIMEOUT_SECONDS`（默认 3600s）或 ⑥ 停止后重跑 ⑤ |

## 8. 生成器与校验

```bash
python scripts/gen_colab.py --dry-run    # 只构建 + 校验 + 打印摘要，不写文件
python scripts/gen_colab.py              # 生成 colab/hub_worker_colab.ipynb
python scripts/gen_colab.py --hub-url http://1.2.3.4:8000 --repo https://github.com/<user>/<repo>.git --branch main
python scripts/gen_colab.py --bootstrap-key ""   # 不内置引导密钥（回退环境变量 / Secrets）
```

- 校验项：nbformat=4、代码单元全部可 `compile()`、必备标记齐全（`fetch`/`reset --hard`/`pull_latest_code`/`start_worker`/`stop_worker`/`HUB_WORKER_BOOTSTRAP_KEY` 等）、**除内置引导密钥外无其他明文密钥**（正则：Telegram Bot Token、`hf_` 令牌、带密码的 `postgres(ql)://` DSN、`HUB_ADMIN_KEY=`/`RELAY_API_KEY=` 赋值）。
- 测试：`tests/test_gen_colab.py`（6 用例）校验结构、编译、自定义参数、密钥泄漏检测、CLI `--dry-run`/写文件、以及**仓库内 `.ipynb` 必须与生成器输出一致**。

## 9. 本机冒烟记录（2027-01-01）

在开发机用与笔记本相同的启动参数对线上 Hub 验证（不含 Colab 专用路径）：

```bash
HUB_WORKER_BOOTSTRAP_KEY=<线上引导密钥> python -u -m hub_worker \
  --hub http://117.55.234.219:8000 --slots 1 --runtime colab \
  --display-name colab-smoke --poll-interval 1 --idle-exit 2
# [22:49:54][colab-a34811cb] online hub=http://117.55.234.219:8000 slots=1 local=False ... bots=14 hf_repo=PeterllTaylor/tg-aduio tg_chat=-1003687236241 hb=30.0s
# [22:49:55][colab-a34811cb] slot0 idle x2 -> exit
# [22:49:55][colab-a34811cb] stopped worker=colab-a34811cb jobs_done=0
```

说明：Worker 注册 → 拉配置（TG/HF/Bot 池）→ 轮询 claim → 正常退出链路已在线上 Hub 打通；真实 Colab 环境的 F6（切片）/ N4（会话接管）/ N5（故障注入）/ N6（吞吐）仍待在 Colab 会话中验证并产出《Colab 运行基线报告》。
