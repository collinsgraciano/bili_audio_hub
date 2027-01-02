# bili_audio_hub（Bilibili 频道有声书独立入库中台）

独立项目，**不修改、不依赖、不影响** 当前项目 `yt_aduio_book_one_to_all_v2` 的运行；仅阶段三通过受限角色把已完成书籍单向幂等同步进当前项目库。

## 目录

| 文件 | 说明 |
| --- | --- |
| `PLAN.md` | 实施方案 v1（流程 / 命名规则 / 表结构 / 去重幂等 / 状态流转 / 失败重试 / 权限安全 / 兼容迁移 / 验收 / 三阶段） |
| `docs/RUNBOOK.md` | 部署、启动、故障处理、Token 轮换、续跑演练、备份回滚 |
| `docs/COLAB_GUIDE.md` | Colab Worker 使用指南（打开笔记本、Secrets、更新重启、代理、并行会话、排查） |
| `docs/BILI_RISK_TROUBLESHOOTING.md` | B 站风控（`BILI_RISK` / HTTP 412 / `-352`）排查手册：错误码对照、调用链与自动回退、排查步骤、处置阶梯、配置速查 |
| `hub/`、`hub_worker/`、`migrations/` | 阶段一实现（Hub 服务 + Worker + 迁移 SQL） |
| `hub/web/admin.html` | 管理台单文件前端（暗色 UI，无外部依赖）：总览 / 频道 / 视频书籍 / 任务队列 / Worker / 配置中心 / 审计日志 |
| `scripts/gen_colab.py`、`colab/hub_worker_colab.ipynb` | Colab 笔记本生成器与生成物（每次运行强制从 GitHub 拉最新代码，纯 Python 单元） |
| `docker/Dockerfile.hub`、`docker-compose.prod.yml`、`config/.env.example` | 生产镜像与单机编排（postgres + hub）、服务器配置模板 |
| `scripts/deploy/git-server-deploy.sh` | 服务器端一键部署（`git pull` → 检查/生成 `config/.env.local` → 智能构建 → 重启 → 健康检查） |
| `scripts/db_backup.sh` | `bili_hub` 备份脚本（在生产 VPS 上对本机 PG 容器执行 `pg_dump -Fc`，默认保留 14 份） |
| `scripts/run_tests_docker.sh`、`docker/Dockerfile.test` | 服务器上跑 pytest：临时容器挂载仓库源码 + 独立测试库 `bili_hub_test`（首次自动构建「生产镜像 + ffmpeg」的测试镜像，跑完删测试库）；全量约 1 分钟 |
| `scripts/run_tests_tunnel.py` | 本地跑 pytest：经 SSH 隧道连线上 PG 的 `bili_hub_test`（无服务器 shell 时用，全量约 20 分钟） |
| `tests/`、`scripts/accept_phase1.py` | 76 个 pytest 用例 + F1~F5/F8 验收脚本 |

## 生产部署（VPS Docker）

线上实例：**`http://117.55.234.219:8000/admin`**（GitHub 仓库 `collinsgraciano/bili_audio_hub`，公开；服务器 `/root/bili_audio_hub`）。

```bash
# 服务器上（首次）
git clone https://github.com/collinsgraciano/bili_audio_hub.git /root/bili_audio_hub
cd /root/bili_audio_hub
cp config/.env.example config/.env.local   # 填 HUB_DB_PASSWORD/HUB_DSN/HUB_ADMIN_KEY/HUB_WORKER_BOOTSTRAP_KEY 及 TG/HF
bash scripts/deploy/git-server-deploy.sh   # 首次未建 config/.env.local 时会自动生成随机密钥

# 日常更新：本地 git push 后，在服务器上
cd /root/bili_audio_hub && bash scripts/deploy/git-server-deploy.sh
```

- 编排：`postgres`（16-alpine，仅 compose 网络内可达，不暴露公网端口）+ `hub`（8000 端口）。
- 配置：宿主 `./config/.env.local` 挂到容器 `/config/.env.local`（`HUB_ENV_FILE`），管理台配置中心写回的就是这个文件，重建容器不丢。
- 数据库迁移在 Hub 启动时自动执行；`hub` 容器健康检查打 `/health`。

## 管理台（网页）

Hub 启动后浏览器打开 **`http://127.0.0.1:8000/admin`**（或 `/`），输入 `.env.local` 的 `HUB_ADMIN_KEY` 登录（只存在浏览器 localStorage，页面本身不含任何密钥/数据，数据全走 `/api/hub/*` + `X-Admin-Key`）：

- **总览**：频道/视频/书籍/任务/章节/Worker 统计、最近扫描、最近审计（5s 自动刷新，可关）。
- **频道**：添加空间链接（自动建频道 + 入队全量扫描）、查看投稿数/状态、手动触发扫描。
- **视频书籍**：按状态/关键词/频道筛选分页；提交单个视频入库、一键重排失败章节；详情抽屉看每个分 P 的 TG/HF 指针、错误信息、在线试听（HF 外链）、任务与日志。
- **任务队列**：按状态/关键词/BV 过滤，查看单任务日志，重试（retry）/取消（cancel）。
- **Worker**：查看槽位、成功率、最后心跳；禁用（旧令牌立即失效）/ 重新启用。
- **配置中心**：8 组配置可视化编辑（命名与分类、租约与重试、扫描与 B 站访问、音频与切片、TG、HF、Worker 启动参数、引导密钥）。敏感项（Bot Token / HF Token / Cookie / 引导密钥）只显示「已设置/未设置」，留空=不修改，填 `-`=清空；保存写回 `.env.local`（保留注释、原子替换、0600）并热更新运行时。标「立即生效」的改完即生效；标「Worker」的写入配置后需重启 Worker（或重新拉取 `/config`）生效。`HUB_DSN` / `HUB_ADMIN_KEY` 等只读项不可在页面改。
- **审计日志**：最近 200 条操作，点开看 detail JSON（配置修改只记键名不记值）。

## 调度（Hub 内置后台线程）

- **看门狗**（`WATCHDOG_INTERVAL_SECONDS`，默认 15s）：回收过期租约、把超时无心跳的 Worker 标 `offline`、删除离线超过 `WORKER_PURGE_AFTER_SECONDS`（默认 3600s = 1 小时）的 Worker 记录（仅 `status='offline'` 且不持有活跃租约；`disabled`/`revoked` 保留；设为 0 关闭）、复位卡死的 `probing` 视频。
- **自动探测入队**（`PROBE_ENABLED`，周期 `PROBE_INTERVAL_SECONDS` 默认 30s，每批 `PROBE_BATCH_SIZE` 默认 3 条）：把频道扫描出的 `discovered` 视频探测 `view` → 建 `books`/`audiobook_chapters`/`hub_jobs(ingest_chapter)`。只处理所属频道 `auto_enqueue=true` 且 `enabled` 的视频；探测失败退回 `discovered` 并写 `error_code`，在 `PROBE_RETRY_BACKOFF_SECONDS`（默认 600s）内不重试；`VIDEO_NOT_FOUND` 直接标 `skipped`。手动触发一批：`POST /api/hub/probe/run {"limit": N}`。以上 4 项均在管理台「配置中心 → 调度、租约与重试」可改，立即生效。

## Colab Worker（阶段二）

笔记本：`colab/hub_worker_colab.ipynb`（由 `scripts/gen_colab.py` 生成，改单元格内容请改生成器后重跑）。

- **打开**：`https://colab.research.google.com/github/collinsgraciano/bili_audio_hub/blob/main/colab/hub_worker_colab.ipynb`
  （或 Colab 里 `文件 → 打开笔记本 → GitHub` 粘贴该仓库地址）。
- **每次运行都从 GitHub 取最新代码**：第 ① 单元执行 `git clone --depth 1` 或 `git fetch --depth 1 origin main` + `git reset --hard FETCH_HEAD`（强制与远端一致），再装 `ffmpeg`、`deep-filter 0.5.6`（`/opt/deep-filter`）、`requests/PySocks`。
- **引导密钥**：`HUB_WORKER_BOOTSTRAP_KEY` 已直接内置在笔记本第 ② 单元（`scripts/gen_colab.py` 的 `DEFAULT_BOOTSTRAP_KEY`，个人自用；环境变量 / Colab Secrets 可覆盖）；笔记本内**不写任何 TG/HF/DB/管理密钥**（TG/HF 配置由 Hub `/api/worker/config` 下发到 Worker 内存），密钥以环境变量传给 Worker 子进程（`ps` 不可见），Worker 令牌只在内存。
- **单元**：① 拉代码+装依赖 → ② 参数（`HUB_URL/BOOTSTRAP_KEY/SLOTS/MAX_JOBS/IDLE_EXIT/WORKER_PROXY/BILI_PROXY/BILI_COOKIE`）→ ③ 后台启动 `python -m hub_worker --runtime colab`（日志 `/content/hub_worker.log`、PID `/content/hub_worker.pid`）→ ④ 看状态/日志 → ⑤ **更新代码并重启**（停旧 → 拉最新 → 装依赖 → 起新，调试用）→ ⑥ 优雅停止（SIGINT drain）。
- **重新生成**：`python scripts/gen_colab.py [--dry-run] [--hub-url URL] [--repo URL] [--branch main] [--bootstrap-key KEY] [--output PATH]`；生成时校验所有代码单元可编译、无明文密钥（正则扫描 Bot Token / `hf_` / 带密码 DSN / 管理密钥赋值；内置引导密钥除外）。
- 详细说明见 `docs/COLAB_GUIDE.md`。已用该启动参数对线上 Hub 冒烟：本地执行 `python -m hub_worker --hub http://117.55.234.219:8000 --runtime colab --slots 1 --idle-exit 2` 注册成功（`online ... bots=14 hf_repo=PeterllTaylor/tg-aduio tg_chat=-1003687236241`）并正常退出。

## 一句话架构

- **Hub 机器（新 VPS）**：管理端 + Worker API + 独立库 `bili_hub` + 调度（频道全量扫描、探测、看门狗、聚合、阶段三同步）。只存元数据与指针（TG `file_id`、HF 外链），**不存音频**。
- **Colab 实例 × N**：`hub_worker` 主动 HTTPS 拉任务 → 只下音频 → DeepFilter → （超限时）切片 → 先传 HF 再传 TG → 回报指针 → 清理临时文件。
- **当前项目**：阶段一/二零改动；阶段三执行 `migrations/008_bilibili_hub_sync.sql` 后接收已完成书籍。

## 阶段

1. **阶段一 本地测试**：Hub + `hub_worker` 本机跑通（单频道全量、多 P `BV1PdEY6SENA` 全章、幂等/续跑/并发认领测试）。
2. **阶段二 生成 Colab 脚本测试**：`scripts/gen_colab.py` 生成 ipynb，真实 Colab 多会话并行 + 断线恢复 + 吞吐基线。
3. **阶段三 同步到当前项目**：增量迁移 + 受限角色 + 幂等推送 + 现有页面与 pipeline HF 缓存命中验证。

## 状态

- 2027-01-01：方案已输出（`PLAN.md`）；阶段一实现完成，本地验收 F1~F5/F8 通过（报告见 `var/accept_phase1_report.json`），pytest 全绿（56 + 管理台 8 + B 站 412 重试 2 + App 回退 4 + Colab 生成器 6 = 76）；管理台网页（查看 + 配置修改）已上线；已部署到 VPS `117.55.234.219:8000`（频道扫描已切 App 接口回退，线上扫通 50 条）；阶段二开始：Colab 笔记本 `colab/hub_worker_colab.ipynb`（每次运行拉 GitHub 最新代码）与 `docs/COLAB_GUIDE.md` 已交付，待真实 Colab 会话验证 F6/N4~N6。2027-01-02：生产库保持独立部署（VPS 本机独立容器 `bili_hub_pg`，与 yt 项目实例无关）；原放在 `202.93.4.34` 实例的本地/测试库 `bili_hub`、`bili_hub_test` 与 `hub_app` 角色已删除，本地测试停用，以后统一在线上实例测试。
- 2027-01-02（补充）：修复 `POST /api/worker/claim` 空队列 204 带 body（`b"null"`）导致 h11 `LocalProtocolError` 的 bug（改 `Response(status_code=204)`）；新增**自动探测入队调度**（`probe.probe_batch` + Hub 后台 `hub-probe` 线程 + `POST /api/hub/probe/run`），补上「扫描 → discovered → 探测 → 建章建任务」缺失的一环；pytest 新增 `tests/test_probe_scheduler.py` 6 例（本地经 SSH 隧道连线上 PG 的 `bili_hub_test` 跑，`scripts/run_tests_tunnel.py`）。
