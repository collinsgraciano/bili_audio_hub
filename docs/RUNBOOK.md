# RUNBOOK — bili_audio_hub 阶段一运维手册

> 适用版本：阶段一本地测试（Hub + `hub_worker --local`，独立库 `bili_hub` / 测试库 `bili_hub_test`）。
> 当前项目 `yt_aduio_book_one_to_all_v2` 在阶段一/二**不被修改**。

## 1. 组件与目录

| 路径 | 作用 |
| --- | --- |
| `hub/` | FastAPI 服务：`/health`、管理台页面 `/admin`（与 `/`）、Worker API `/api/worker/*`、管理 API `/api/hub/*`（`X-Admin-Key`）；启动时执行 `migrations/*.sql`，并起看门狗线程（15s） |
| `hub/web/admin.html` | 管理台单文件前端（无外部依赖，数据全走 `/api/hub/*`） |
| `hub/services/` | `scan.py` 频道全量扫描、`probe.py` 视频提交建书建任务、`jobs.py` 认领/租约/回报/看门狗、`books.py` 聚合与 `book_data`、`workers.py` 注册与令牌、`admin.py` 统计与设置视图、`config.py` 配置中心（白名单 schema / 写回 `.env.local` / 热应用 / 脱敏） |
| `hub_worker/` | Worker：`client.py` 注册/心跳/claim/report、`bili_api.py` 直连 B 站取 playurl、`audio.py` 只下音频 + DeepFilter + mp3 + 切片、`hf.py` 先传 HF 并 HEAD 校验、`tg.py` BotPool 轮换、`runner.py` 线程槽 |
| `migrations/` | `001_init.sql` 建表；`002_tg_bot_id_bigint.sql` 把 `telegram_bot_id` 改 bigint（Bot ID 已超 int32） |
| `tests/` | pytest 全量（76 用例）：扫描翻页、去重幂等、并发认领、租约回收、回报 fencing、聚合、切片、音频处理、API 鉴权、管理台与配置中心、B 站 412 指纹重试、App 投稿接口回退、Colab 生成器（结构/编译/无密钥/CLI） |
| `scripts/gen_colab.py`、`colab/hub_worker_colab.ipynb` | 阶段二 Colab 笔记本生成器与生成物（每次运行 `git fetch + reset --hard` 拉 GitHub 最新代码；校验无明文密钥） |
| `docs/COLAB_GUIDE.md` | Colab Worker 使用指南（Secrets、参数、更新重启、多会话并行、排查） |
| `docs/BILI_RISK_TROUBLESHOOTING.md` | B 站风控（`BILI_RISK` / HTTP 412 / `-352`）排查手册 |
| `scripts/accept_phase1.py` | 阶段一验收脚本（F1~F5 + F8），输出 `var/accept_phase1_report.json` |
| `scripts/db_backup.sh` | `bili_hub` 备份脚本（在共享 PG 主机 `202.93.4.34` 上执行，`pg_dump -Fc` 到 `/root/backups/bili_hub/`，默认保留 14 份） |
| `scripts/run_hub.sh` / `run_worker.sh` | 加载 `.env.local` 后启动 Hub / Worker |
| `var/` | 运行时产物（日志、`worker_audit/job_*.json` 阶段审计、`worker_tmp/` 临时目录），已在 `.gitignore` |

## 2. 环境准备

1. Python 3.11+（本机 `/g/software/miniconda3/python`），`pip install -r requirements.txt`。
2. ffmpeg / ffprobe 在 `PATH`；DeepFilterNet：`C:/tools/deep-filter/deep-filter.exe`（`DF_BIN`）。
3. PostgreSQL（独立库，不碰当前项目库）。`.env.local`（不入库）：

| 变量 | 说明 |
| --- | --- |
| `HUB_PG_ADMIN_DSN` | 管理员连接串（共享 PG `202.93.4.34:5432` 的 `audiobook_app`），仅用于建库 / 测试库 `bili_hub_test` |
| `HUB_DB_NAME` / `HUB_DB_USER` / `HUB_DB_PASSWORD` | 仅本地 `docker-compose.yml` 开发栈使用（生产与日常开发实测均直连共享 PG `bili_hub`） |
| `HUB_DSN` | Hub / 脚本实际使用的连接串（指向与当前项目同一 PG 实例 `202.93.4.34:5432` 上的独立库 `bili_hub`，角色 `hub_app`） |
| `HUB_ADMIN_KEY` | 管理 API 的 `X-Admin-Key` |
| `HUB_WORKER_BOOTSTRAP_KEY` | Worker 注册引导密钥 |
| `HUB_HOST` / `HUB_PORT` | Hub 监听地址（默认 `127.0.0.1:8000`） |
| `BILI_PROXY` / `BILI_COOKIE` | B 站请求的独立代理（默认空=直连）与登录 Cookie（风控时填） |
| `TG_CHAT_ID` / `TG_BOT_TOKENS` | 目标群与 14 个 Bot（逗号分隔 `id:token`）；阶段一用测试群 |
| `HF_AUDIO_REPO` / `HF_AUDIO_TOKEN` / `HF_REVISION` | HF 数据集仓库（`PeterllTaylor/tg-aduio`）、写 Token、分支 |
| `TEST_PROXY` | 本机访问 TG/HF 的 SOCKS5 代理（`socks5h://127.0.0.1:1081`，由 `tools/vps_socks.py` 提供） |
| `DF_BIN` / `WORKER_SLOTS` | DF 可执行文件、默认并发槽数 |

4. 网络要点（本机实测结论）：
   - B 站 `view`/playurl **直连**可用；经 VPS 出口会 412 风控 → `BiliClient` 在 `BILI_PROXY` 为空时强制 `trust_env=False`，不会被同进程的 TG/HF 代理污染。
   - TG / HF 必须走 `TEST_PROXY`（本机直连不通）。
   - 工作台注入的 `HTTP_PROXY/HTTPS_PROXY=http://127.0.0.1:63781` 要清掉（`tests/conftest.py` 与启动脚本已处理）。

## 3. 启动

```bash
# Hub（后台）—— 首次启动自动建表/迁移
scripts/run_hub.sh                 # 等价：python -u -m hub
curl -s http://127.0.0.1:8000/health

# SOCKS5 隧道（本机访问 TG/HF 用；已有监听则跳过）
python tools/vps_socks.py --listen 127.0.0.1:1081

# Worker（阶段一 --local：从 .env.local 读 TG/HF，不走 /config 下发）
scripts/run_worker.sh --slots 4 --max-jobs 0 --runtime local --display-name local-accept
```

常用管理调用（`K=$HUB_ADMIN_KEY`）：

```bash
# 添加并扫描频道（全量翻页）
curl -s -X POST localhost:8000/api/hub/channels -H "X-Admin-Key: $K" \
  -H 'Content-Type: application/json' -d '{"urls":["https://space.bilibili.com/3546891172186632"]}'
curl -s -X POST localhost:8000/api/hub/channels/3546891172186632/scan -H "X-Admin-Key: $K"

# 提交视频（多 P 链接，自动建 1 本书 + 每 P 1 章 1 任务；重复提交复用）
curl -s -X POST localhost:8000/api/hub/videos/import -H "X-Admin-Key: $K" \
  -H 'Content-Type: application/json' -d '{"url":"https://www.bilibili.com/video/BV1PdEY6SENA/?vd_source=x"}'

# 查队列 / 统计 / 审计 / 手动看门狗
curl -s "localhost:8000/api/hub/jobs?status=queued" -H "X-Admin-Key: $K"
curl -s localhost:8000/api/hub/stats -H "X-Admin-Key: $K"
curl -s localhost:8000/api/hub/audit -H "X-Admin-Key: $K"
curl -s -X POST localhost:8000/api/hub/watchdog/run -H "X-Admin-Key: $K"
```

### 3.1 管理台（网页查看 + 修改配置）

- 浏览器打开 `http://127.0.0.1:8000/admin`（或 `/`），输入 `.env.local` 的 `HUB_ADMIN_KEY` 登录（浏览器 localStorage 保存；`/`、`/admin` 页面本身不含任何密钥与数据，未带 `X-Admin-Key` 调 API 一律 401）。
- 标签页：**总览**（统计 + 最近扫描/审计，5s 自动刷新可关）、**频道**（添加链接 / 触发扫描）、**视频书籍**（筛选分页 / 提交入库 / 重排失败章节 / 详情抽屉：章节指针、HF 试听、任务、日志）、**任务队列**（状态/关键词/BV 过滤、日志、重试/取消）、**Worker**（禁用 / 重新启用）、**配置中心**、**审计日志**。
- 配置中心对应 API：`GET /api/hub/config`、`POST|PUT /api/hub/config`（body `{"values": {KEY: 新值}}`）。
  - 仅白名单 31 项可改（见 `hub/services/config.py` 的 `GROUPS`），未知键或只读项（`HUB_DSN`/`HUB_HOST`/`HUB_PORT`/`HUB_ADMIN_KEY`/`HUB_ENV_FILE`）→ 400 `BAD_CONFIG`。
  - 敏感项（`TG_BOT_TOKENS`/`HF_AUDIO_TOKEN`/`BILI_COOKIE`/`HUB_WORKER_BOOTSTRAP_KEY`）响应只含 `is_set`/`hint`，永不回传明文；提交空串/省略 = 不修改，填 `-` = 清空；`TG_BOT_TOKENS` 支持逗号/换行混排，保存时规整为逗号单行并校验 `id:token` 格式。
  - 写入 `.env.local`（`HUB_ENV_FILE` 可覆盖路径）：保留注释与其他行、已有键就地替换、缺失键追加在 `# ── 由管理台写入 ──` 下；临时文件 + `os.replace` 原子替换、`chmod 0600`。
  - 保存后立即更新 `os.environ` 与 `hub.settings` 属性 → 标 `scope=hub` 的项 Hub 立即生效；标 `scope=worker` 的项已写入配置，**运行中的本地 Worker 需重启（或重新注册/重新拉取 `/config`）后生效**（响应里 `pending_worker` 列出这些键）。`WORKER_SLOTS`/`DF_BIN` 只写 `.env.local`，下次启动 Worker 生效。
  - 审计 `config_update` 的 `detail` 只记 `keys`/`pending_worker`/`env_file`，不记任何值。
  - 批量提交中任一项校验失败 → 整批拒绝（400 `BAD_CONFIG`），不写文件、不改运行时、不写审计。
- 无变化（提交值 == 当前生效值）→ 200 `updated: []`，不写文件不写审计。

### 3.2 生产部署（VPS 单机 Docker Compose）

线上实例：`http://117.55.234.219:8000`（管理台 `/admin`，健康检查 `/health`；服务器 `/root/bili_audio_hub`；GitHub `collinsgraciano/bili_audio_hub` 公开仓库，`git pull` 无需凭据）。

```bash
# 服务器首次部署
git clone https://github.com/collinsgraciano/bili_audio_hub.git /root/bili_audio_hub
cd /root/bili_audio_hub
cp config/.env.example config/.env.local && chmod 600 config/.env.local   # 填 HUB_DSN / 管理密钥 / 引导密钥 / TG/HF
bash scripts/deploy/git-server-deploy.sh     # 若 config/.env.local 不存在会生成随机密钥；HUB_DSN 缺失会报错退出

# 日常更新（本地 git push 后）
cd /root/bili_audio_hub && bash scripts/deploy/git-server-deploy.sh
```

- 编排文件 `docker-compose.prod.yml`：**仅 `hub`**（`docker/Dockerfile.hub`，映射 `0.0.0.0:8000`，健康检查打 `/health`）。
- 数据库（2027-01-01 起）：**与当前项目 `yt_aduio_book_one_to_all_v2` 共用同一 PostgreSQL 实例**（`202.93.4.34:5432`，容器 `audiobook_postgres`）中的独立库 `bili_hub`（角色 `hub_app`，与 `audiobook` 库物理隔离在不同 database，表名不冲突）。Hub 容器需能出网访问 `202.93.4.34:5432`（启动即连库）。原 VPS 本地容器 `bili_hub_pg` 由 `down --remove-orphans` 移除，命名卷保留作回滚（确认稳定后可 `docker volume rm`）。
- 配置挂载：宿主 `./config` → 容器 `/config`，`HUB_ENV_FILE=/config/.env.local`；管理台配置中心写回的就是宿主 `config/.env.local`（原子替换在挂载目录内完成，重建容器不丢）。
- 智能构建：`requirements.txt`、`docker/Dockerfile.hub`+`docker-compose.prod.yml`、`hub/`+`hub_worker/`+`migrations/`+`scripts/` 任一 hash 变化才 `build`，否则仅 `down/up` 重启（`.cache_*`）。
- 小内存机器（1C/1G）：Hub 镜像 `MALLOC_ARENA_MAX=2`，实测 `bili_hub_api` ≈ 39MB（本机不再跑 postgres）。
- 日志：`docker logs --tail 100 bili_hub_api`（json-file 10m×3 轮转）。
- 数据库：在共享 PG 主机（`202.93.4.34`）上 `docker exec -it audiobook_postgres psql -U hub_app -d bili_hub`（容器内本地 socket 免密；从外部连用 `psql "$HUB_DSN"`）。备份见 §9 / `scripts/db_backup.sh`。

### 3.3 Colab Worker（阶段二，见 `docs/COLAB_GUIDE.md`）

- 笔记本：`colab/hub_worker_colab.ipynb`（生成器 `scripts/gen_colab.py`，`--dry-run` 只校验不写；`--hub-url/--repo/--branch/--output` 可覆盖）。
- 直链打开：`https://colab.research.google.com/github/collinsgraciano/bili_audio_hub/blob/main/colab/hub_worker_colab.ipynb`。
- 第 ① 单元每次运行都 `git fetch --depth 1 origin main` + `git reset --hard FETCH_HEAD`（首次 `git clone --depth 1`），再装 `ffmpeg`、`deep-filter 0.5.6`（`/opt/deep-filter`）、`requests/PySocks`；第 ⑤ 单元「更新代码并重启」= 优雅停旧 → 拉最新 → 装依赖 → 起新。
- 引导密钥走 Colab Secrets（`HUB_WORKER_BOOTSTRAP_KEY`）或 `getpass`，以环境变量传给 Worker 子进程（不出现在命令行参数/笔记本中）；TG/HF 配置由 `/api/worker/config` 下发到 Worker 内存。
- 冒烟（已做）：本机 `HUB_WORKER_BOOTSTRAP_KEY=... python -m hub_worker --hub http://117.55.234.219:8000 --slots 1 --runtime colab --display-name colab-smoke --poll-interval 1 --idle-exit 2` → 注册 `colab-a34811cb`、拉到 `bots=14 hf_repo=PeterllTaylor/tg-aduio tg_chat=-1003687236241`、空 claim 两次退出；线上库留有 `colab-a34811cb`（offline）记录。
- 避免与生产任务抢跑：调试时在 ② 里设 `MAX_JOBS=1` 或 `IDLE_EXIT=3`；注意线上库已有 1 个频道 50 条 `discovered` 视频、暂无 queued 任务。

## 4. 验收与测试

```bash
# 单测（独立测试库 bili_hub_test，每个用例前 TRUNCATE；不碰 bili_hub）
python -m pytest tests/ -q

# 阶段一验收（F1~F5 + F8）
python scripts/accept_phase1.py --hub http://127.0.0.1:8000            # 在线：含 TG getFile / HF HEAD / sha256 下载
python scripts/accept_phase1.py --hub http://127.0.0.1:8000 --offline  # 离线：只查库与本地审计
```

- 本机 `python` 若缺少依赖（如 `psycopg2`），脚本用 `PYTHON_BIN=/g/software/miniconda3/python bash scripts/run_hub.sh` 等方式指定解释器（`run_hub.sh` / `run_worker.sh` / `accept_phase1.sh` 均支持 `PYTHON_BIN`）。
- 全量 pytest 直连远端 PG 约 20 分钟（RTT ≈ 200ms；`test_concurrent_claim_no_duplicate_no_overlap` 最慢，测试内已放大 `LEASE_SECONDS` 避免高延迟下租约过期干扰，429s 总超时上限）。若本机有本地 PostgreSQL（`docker-compose.yml` 的 `127.0.0.1:55432`），把 `HUB_PG_ADMIN_DSN` 指到本地会快两个数量级。
- 改过 `hub/` 代码后必须重启 Hub 进程（`run_hub.sh`）才生效；正在运行的 Worker 只需重启自身。
- `tests/conftest.py` 把 `WATCHDOG_INTERVAL_SECONDS` 设为 86400（禁用 TestClient lifespan 的后台看门狗线程，回收逻辑由用例直接调 `jobs.watchdog()` 验证），并对 `TRUNCATE` 加死锁重试，避免后台线程与每用例清库争锁导致偶发 `DeadlockDetected`。
- 管理台/配置中心用例：`tests/test_admin_ui.py`（8 用例，约 40s）；配置写入测试用 `HUB_ENV_FILE` 指向 `tmp_path`，不会改项目真实 `.env.local`。

验收样本：频道 `3546891172186632`（50 个投稿）；多 P 样本 `BV1PdEY6SENA`（20 P，只建书建任务，`priority=100` 留在队列）；全书跑完样本 `BV1TAokB6EeS`（29 P / 约 7.9h，`priority=1`，前 3 个 P 为测试时优先入队）。
验收报告：`var/accept_phase1_report.json`（`items[]` 逐条 PASS/FAIL）。

## 5. 状态机与关键约束（排查前先看）

- 任务：`queued → leased → running → done | dead`；认领 `FOR UPDATE SKIP LOCKED` + `attempt+1` + 租约 180s + 心跳 30s 续租；看门狗 15s 回收过期租约（退避 `min(1800, 30*2^(attempt-1))`，`TG_TOO_LARGE/DF_FAILED/AUDIO_INVALID` 至少 120s），`attempt >= max_attempts(4)` 转 `dead` 并聚合书/视频为 `failed`。
- fencing：`heartbeat/progress/split/report` 都校验 `job_id + worker_id + attempt`，失配返回 409 `LEASE_LOST`；旧 Worker 的迟到回报不写任何指针。
- 幂等：同 `(job_id, worker_id, attempt)` 重复 `report` 返回首次结果 + `idempotent_replay:true`；成功回报必须 `tg_ok and hf_ok`，否则降级为可重试 `REPORT_INCOMPLETE`；失败不清空已有指针（保留已上传一侧）。
- 章节指针单调：`COALESCE(新值, 旧值)`，跨 Worker 续跑时已上传侧不丢。
- HF 续跑：上传前 HEAD 同 size 直接 `skipped=True`；上传后 HEAD 复核 `Content-Length == size_bytes`。
- 每本书 1 个 `book_id = bili_<BV>`；每 P 1 章 `chapter_id = str((page-1)*1000+seg_no)`；单段超 45MB 或 90min 自动切片（每段 3600s，章名加 `（第N段）`）。

## 6. 故障处理

> 频道扫描 / 下载遇到 B 站风控（`BILI_RISK`、HTTP 412、`-352`）的完整排查流程、容器内探测脚本、处置阶梯与配置速查，见 **`docs/BILI_RISK_TROUBLESHOOTING.md`**。

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `POST /scan` 返回 `blocked` / `BILI_RISK` | B 站风控（-352/-412/-403） | 确认请求是直连（`BILI_PROXY` 留空），稍后重试；仍失败则在 `.env.local` 配 `BILI_COOKIE`（测试账号）后重扫 |
| 机房/ VPS 上 `view`/`playurl` 直接 HTTP 412（HTML 页） | 部分出口 IP 不带匿名指纹 Cookie 时 B 站直接 412 | `hub_worker/bili_api.py` 已处理：`view()`/`playurl_audio()` 请求前先 `ensure_fingerprint()` 取 buvid3/4，`_get()` 遇 412 强制刷新指纹重试一次；若仍 412 则配 `BILI_COOKIE` 或换出口 |
| VPS 上 `POST /scan` 恒 `blocked`/`BILI_RISK`（`x/space/wbi/arc/search` 直接 HTTP 412 HTML，带指纹/WBI 签名/Referer 均无效） | B 站对机房出口 IP 的空间 Web 接口做了 IP 级风控（`view`/`playurl` 同 IP 正常） | `BiliClient.list_space_videos()` 已自动回退：Web 空间接口失败时改用 App 投稿接口 `https://app.bilibili.com/x/v2/space/archive/cursor`（appkey `1d8b6e7d45233436` + md5 签名，`ps` 上限 20，**翻页游标是上一页最后一条的 `aid`（item.`param`），不是 `cursor`/`next_cursor`/`pn`**，后三者在此接口上会被忽略、重复返回第一页）；映射 `duration` 毫秒→秒、`ctime`→`pubdate`、`cover` http→https、`param`→`aid`；扫描日志出现 `回退 App 投稿接口` 与 `src=app`。单测 `tests/test_bili_api_app_fallback.py` |
| 提交视频 502 `BILI_PROBE_FAILED` | `view` 接口取不到分 P | 检查 bvid、网络/风控；稍后重提（幂等，不重复建任务） |
| Worker 日志 `TG_NET ... write operation timed out` | socks 隧道下大文件上传 + requests 元组超时 | 已修为标量 `timeout=300.0`（`hub_worker/tg.py`）；确认 Worker 已用新代码启动 |
| Worker 日志 `TG_429` | Bot 限流 | `BotPool` 自动换 Bot 冷却；频繁 429 则加 Bot 或降 `--slots` |
| `TG_TOO_LARGE` | 单文件超 TG 限制 | 自动切片阈值（45MB / 5400s）是否生效；`DF_REQUIRED` 下 mp3 码率是否 64k 单声道 |
| `HF_5XX` / `HF_COMMIT_CONFLICT` | HF 并发提交冲突 | 重试即可（上传前 HEAD 命中会跳过）；持续冲突则降 `--slots` |
| `report` 500 `NumericValueOutOfRange` | 历史问题：`telegram_bot_id` 为 int32 | 已由 `002_tg_bot_id_bigint.sql` 修复；核对 `schema_migrations` 含 `002_tg_bot_id_bigint` |
| `report`/`claim` 500 `DeadlockDetected` | 锁顺序反转：旧版 `claim()` 先 `hub_workers FOR UPDATE` 再更新 `hub_jobs/audiobook_chapters`，而 `report()` 先锁 job/chapter 后更新 worker 行 | 已统一锁顺序为 `hub_jobs → audiobook_chapters → hub_videos/books → hub_workers`（worker 行永远最后更新，是叶子锁；看门狗批量复位章节用 `FOR UPDATE SKIP LOCKED`；多行认领按 `(book_id, chapter_id)` 固定顺序锁章节）。改代码后重启 Hub；偶发死锁会被 Worker 记为可重试失败自动重排，无需人工介入 |
| 管理台登录提示密钥无效 / 401 | `HUB_ADMIN_KEY` 已改或输入有误 | 重新输入 `.env.local` 的 `HUB_ADMIN_KEY`（管理密钥在配置中心只读，需手工改文件后重启 Hub） |
| 配置中心保存后 Worker 行为未变 | 该项标「Worker」，已写入 `.env.local` 但运行中的 Worker 只在启动/重新拉取 `/config` 时读取 | 重启 Worker（`scripts/run_worker.sh`）；响应 `pending_worker` 会列出待生效键 |
| 配置中心保存报 400 `BAD_CONFIG` | 键不在白名单、类型/范围不合法、`TG_BOT_TOKENS` 格式不对 | 按页面提示修正；批量中有一项非法则整批不保存 |
| 管理台配置改了 `.env.local` 想撤销 | — | 直接编辑 `.env.local` 改回并重启 Hub（或再在配置中心改回原值） |
| 重复提交 `reused=true` 但 `jobs_created>0` | 设计行为（§5 补任务）：未完成且**无活跃任务**的章节会补建 job；例如管理员先取消过任务，再提交就会补建 | 若不需要补建，直接用管理 API 查任务状态；取消后的书 `hub_videos.status='cancelled'`，补建后恢复 `queued` |
| 章节卡 `leased/running` | Worker 被杀/断网 | 等 180s 租约过期由看门狗回收（或 `POST /api/hub/watchdog/run`）；重启 Worker 自动续跑（HF 侧 HEAD 命中不重传） |
| 任务 `dead` | 重试耗尽或 fatal 错误 | 看 `GET /api/hub/jobs/{id}/logs`；修复后 `POST /api/hub/jobs/{id}/retry`（`attempt` 归零） |
| 全书 `book_status='failed'` | 存在 dead 章节 | 重试章节完成后自动聚合回 `partial/success` |
| pytest 很慢/卡住 | 未清工作台代理环境变量或未加载 `.env.local` | 直接 `python -m pytest tests/ -q`（`conftest.py` 会自动加载 `.env.local` 并清代理）；直连远端 PG RTT 约 200ms，全量约数分钟 |
| `schema_migrations` 查版本 | — | `SELECT version FROM public.schema_migrations ORDER BY version` |

日志位置：Hub `var/hub.log`；Worker 标准输出（阶段一用 `tee -a var/worker_runN.log`）；每任务阶段审计 `var/worker_audit/job_<id>.json`（各阶段文件、扩展名、流类型、时长）。

## 7. Token / 密钥轮换

1. **Worker Token**：Worker 注册时由 Hub 生成 48 位随机 token，库内只存 sha256。泄露时：管理台 Worker 页「禁用」或 `POST /api/hub/workers/{worker_id}/disable`（旧 token 立即 401 `WORKER_DISABLED`）；误禁用可在管理台「启用」或 `POST /api/hub/workers/{worker_id}/enable`（状态回 `offline`，原 token 恢复可用，写 `worker_enable` 审计）；彻底作废则用 `?revoke=true` 后让 Worker 用 `HUB_WORKER_BOOTSTRAP_KEY` 重新注册。
2. **Bootstrap Key**：管理台配置中心「安全密钥」组直接改（`scope=hub` 立即生效，写回 `.env.local`），或改 `.env.local` 后重启 Hub；所有新 Worker 用新 key（已注册的 Worker 不受影响）。
3. **Admin Key**：配置中心只读；改 `.env.local` 的 `HUB_ADMIN_KEY` → 重启 Hub；同步更新调用方与管理台登录。
4. **HF Token**：在 HF 账号下轮换 Write Token → 管理台配置中心「Hugging Face 上传」组填入新值保存（留空表示不改，写入 `.env.local`，Worker 重启后生效）；验证：`GET /api/hub/settings` 只显示 `HF_AUDIO_TOKEN_SET: true`，`GET /api/hub/config` 只显示「已设置」，均不返回明文。
5. **TG Bot**：在 BotFather `/revoke` 后到配置中心「Telegram 上传」组更新 `TG_BOT_TOKENS`（逗号或换行分隔 `id:token`，保存时规整为单行并校验格式）；Worker 重启生效。日志/异常中 `bot<id>:TOKEN` 已脱敏为 `***`。
6. **B 站 Cookie**：配置中心「频道扫描与 B 站访问」组填 `BILI_COOKIE`（敏感项，留空不改）→ 保存写回 `.env.local`，Worker 重启后生效；`/api/hub/settings` 只显示 `BILI_COOKIE_SET`。

> 任何密钥都不写入代码、不写入日志、不出现在 `GET /api/hub/settings` 明文里；`.env.local` 与 `var/` 已在 `.gitignore`。

## 8. 中断续跑演练（N3）

1. 启动 Worker（`--slots 2`），等某章日志出现 `hf ok ... skipped=False verified=True`（或处理中）时直接杀进程：`Stop-Process -Id <pid> -Force`。
2. 观察：租约 180s 过期 → 看门狗把任务回 `queued`（`attempt` 已 +1）→ 日志 `lease expired`。
3. 重启 Worker：同一章被重新认领，HF 上传日志出现 `skipped=True`（HEAD 命中不重传），TG 重新发送，最终 `report ok`。
4. 核对：`hub_jobs.attempt` 递增；`hub_job_logs` 有 `lease_expired`；`hub_audit_logs` 有 `job_done`；章节 `upload_status/hf_status='uploaded'`。

## 9. 备份 / 清理 / 回滚

- **数据库备份**：`bili_hub` 与当前项目 `audiobook` 库同实例（`202.93.4.34` 的 `audiobook_postgres`）。在共享 PG 主机上执行 `bash scripts/db_backup.sh`（输出 `/root/backups/bili_hub/bili_hub_<时间戳>.dump`，默认保留 14 份）；或任意能连库的机器 `pg_dump "$HUB_DSN" -Fc -f var/backup_$(date +%Y%m%d_%H%M).dump`（仅元数据与指针，不含音频）。当前项目侧用 `scripts/db_backup/db_backup.sh` 备份 `audiobook`。
- **恢复**（共享 PG 主机上）：`docker exec -i -e PGPASSWORD=<hub_app口令> audiobook_postgres pg_restore -h 127.0.0.1 -U hub_app -d bili_hub --clean --if-exists --no-owner < bili_hub_xxx.dump`；或 `pg_restore -d "$HUB_DSN" --clean --if-exists xxx.dump`。
- **临时文件清理**：Worker 成功后会删 `var/worker_tmp/job_<id>/`；异常中断残留可手工清 `var/worker_tmp/*`（仅在无 Worker 运行时）。
- **回滚**：阶段一不影响当前项目；若要回滚只需停 Hub/Worker 并 `DROP DATABASE bili_hub`（阶段三同步前无外部影响）。HF 上已上传的 `audio/bili_*` 对象独立于数据库，可按前缀清理。
- **库迁移记录（2027-01-01）**：生产库由 `117.55.234.219` 本地容器 `bili_hub_pg` 迁至共享实例 `202.93.4.34:5432` 的 `bili_hub`（迁移前两端备份在 `var/backup/`：`bili_hub_prod_117.55.234.219_20270101.dump`、`bili_hub_shared_202.93.4.34_20270101.dump`、`hub_vps_env_local_20270101.bak`）；`hub_app` 口令已轮换。VPS 旧本地卷保留作回滚，回滚时把 `config/.env.local` 的 `HUB_DSN` 指回 `postgres:5432` 并恢复旧 compose 即可。
- **重新初始化**：删库重建后启动 Hub 自动跑 `migrations/*.sql`；`schema_migrations` 会记录 `001_init`、`002_tg_bot_id_bigint`。

## 10. 阶段一交付对照（PLAN §14）

| 交付物 | 状态 |
| --- | --- |
| `hub/`（FastAPI：Worker/Admin API + services） | 已完成；管理台网页 `/admin`（总览/频道/视频书籍/任务队列/Worker/配置中心/审计日志）已上线 |
| `hub_worker/`（注册/认领/下载/DF/mp3/切片/HF/TG/回报） | 已完成 |
| `migrations/001_init.sql`、`002_tg_bot_id_bigint.sql` | 已完成并应用 |
| `docker-compose.yml`（dev：postgres:16 + hub） | 已提供 |
| `tests/`（76 用例） | 全部通过（2027-01-01 全量回归 56 passed，14m23s，见 `var/pytest5.log`；管理台新增 8 用例 `tests/test_admin_ui.py` 8 passed，见 `var/pytest_admin.log`；B 站 412 重试 2 用例 `tests/test_bili_api_retry.py` 2 passed；App 回退 4 用例 `tests/test_bili_api_app_fallback.py` 4 passed；Colab 生成器 6 用例 `tests/test_gen_colab.py` 6 passed） |
| `scripts/accept_phase1.py` + 报告 | F1~F5、F8 全 PASS（见 `var/accept_phase1_report.json`） |
| `docs/RUNBOOK.md` | 本文件 |
| `tests/test_sync_sql.py` | 属阶段三（同步迁移） |
