# bili_audio_hub（Bilibili 频道有声书独立入库中台）

独立项目，**不修改、不依赖、不影响** 当前项目 `yt_aduio_book_one_to_all_v2` 的运行；仅阶段三通过受限角色把已完成书籍单向幂等同步进当前项目库。

## 目录

| 文件 | 说明 |
| --- | --- |
| `PLAN.md` | 实施方案 v1（流程 / 命名规则 / 表结构 / 去重幂等 / 状态流转 / 失败重试 / 权限安全 / 兼容迁移 / 验收 / 三阶段） |
| `docs/RUNBOOK.md` | 部署、启动、故障处理、Token 轮换、续跑演练、备份回滚 |
| `hub/`、`hub_worker/`、`migrations/` | 阶段一实现（Hub 服务 + Worker + 迁移 SQL） |
| `hub/web/admin.html` | 管理台单文件前端（暗色 UI，无外部依赖）：总览 / 频道 / 视频书籍 / 任务队列 / Worker / 配置中心 / 审计日志 |
| `docker/Dockerfile.hub`、`docker-compose.prod.yml`、`config/.env.example` | 生产镜像与单机编排（postgres + hub）、服务器配置模板 |
| `scripts/deploy/git-server-deploy.sh` | 服务器端一键部署（`git pull` → 检查/生成 `config/.env.local` → 智能构建 → 重启 → 健康检查） |
| `tests/`、`scripts/accept_phase1.py` | 66 个 pytest 用例 + F1~F5/F8 验收脚本 |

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

## 一句话架构

- **Hub 机器（新 VPS）**：管理端 + Worker API + 独立库 `bili_hub` + 调度（频道全量扫描、探测、看门狗、聚合、阶段三同步）。只存元数据与指针（TG `file_id`、HF 外链），**不存音频**。
- **Colab 实例 × N**：`hub_worker` 主动 HTTPS 拉任务 → 只下音频 → DeepFilter → （超限时）切片 → 先传 HF 再传 TG → 回报指针 → 清理临时文件。
- **当前项目**：阶段一/二零改动；阶段三执行 `migrations/008_bilibili_hub_sync.sql` 后接收已完成书籍。

## 阶段

1. **阶段一 本地测试**：Hub + `hub_worker` 本机跑通（单频道全量、多 P `BV1PdEY6SENA` 全章、幂等/续跑/并发认领测试）。
2. **阶段二 生成 Colab 脚本测试**：`scripts/gen_colab.py` 生成 ipynb，真实 Colab 多会话并行 + 断线恢复 + 吞吐基线。
3. **阶段三 同步到当前项目**：增量迁移 + 受限角色 + 幂等推送 + 现有页面与 pipeline HF 缓存命中验证。

## 状态

- 2027-01-01：方案已输出（`PLAN.md`）；阶段一实现完成，本地验收 F1~F5/F8 通过（报告见 `var/accept_phase1_report.json`），pytest 全绿（56 + 管理台 8 + B 站 412 重试 2 + App 回退 4）；管理台网页（查看 + 配置修改）已上线；已部署到 VPS `117.55.234.219:8000`；待进入阶段二（Colab 脚本生成与测试）。
