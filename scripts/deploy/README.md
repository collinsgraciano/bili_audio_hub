# 部署脚本（bili_audio_hub）

| 文件 | 说明 |
| --- | --- |
| `git-server-deploy.sh` | 服务器端一键部署：`git pull` → 检查/生成 `config/.env.local` → 智能构建 → 重启 → 健康检查 |
| `docker/Dockerfile.hub` | Hub 生产镜像（python:3.12-slim + requirements + `hub/` `hub_worker/` `migrations/` `scripts/`） |
| `docker-compose.prod.yml` | 生产编排：`postgres`（16-alpine，不暴露端口）+ `hub`（8000 端口，`./config:/config` 挂载） |
| `config/.env.example` | 服务器配置模板（复制为 `config/.env.local`，含密钥不入 Git） |

## 用法

在服务器上执行：

```bash
cd /root/bili_audio_hub
bash scripts/deploy/git-server-deploy.sh
```

流程：`[1/3] git pull` → `[2/3] 检查 config/.env.local（首次自动生成随机密钥）` → `[3/3] 智能构建 + down/up` → `[4/4] 健康检查`。

智能构建：`requirements.txt`、`docker/Dockerfile.hub` + `docker-compose.prod.yml`、`hub/` + `hub_worker/` + `migrations/` + `scripts/` 任一 hash 变化才 `build`，否则只重启容器（`.cache_*` 记录上次 hash）。

## 配置说明

- 运行时配置在服务器 `config/.env.local`（权限 600），容器内路径 `/config/.env.local`（`HUB_ENV_FILE` 注入）。
- 管理台「配置中心」写回的就是这个文件：宿主 `./config` 目录整体挂载到 `/config`，重建/重启容器不丢配置。
- `postgres` 只在 compose 网络内可达（服务名 `postgres:5432`），公网只开放 `8000`（Hub：管理台 + Worker API）。
- 数据库迁移在 Hub 启动时自动执行（`migrations/*.sql`，记录在 `schema_migrations`）。

## 日常更新

开发机推送代码后，在服务器执行 `bash scripts/deploy/git-server-deploy.sh` 即可（约 10~30 秒；有代码变更时重建镜像约 1 分钟）。
