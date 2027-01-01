# Bilibili 频道有声书独立入库中台（bili_audio_hub）实施方案 v1

> 文档日期：2027-01-01　|　状态：方案待评审（仅方案，未写代码）
> 输入样例
> - 频道：`https://space.bilibili.com/3546891172186632`
> - 多 P 视频：`https://www.bilibili.com/video/BV1PdEY6SENA/?vd_source=c305387424fe8841a3f77126f7202473`
> 参考脚本：`xdd视频搬运.ipynb`（频道列表 / bilix 下载 / DF 管线）、`aduio-book-df.ipynb`（Colab Worker：认领 / 下载 / DF / 多 Bot 上传 TG / 回写 DB）
>
> 一句话：**新建一台只存元数据与分派任务的 Hub 机器（独立库 bili_hub + 独立管理端 + Worker API），多台 Colab 实例通过 HTTPS 主动拉取任务，完成「只下音频 → df 降噪 → 先传 HF 再传 TG → 回写指针」；Hub 与数据库不保存任何音频本体；三期推进：本地测试 → 生成 Colab 脚本测试 → 成功数据单向幂等同步进当前项目。**

---

## 0. 结论摘要（先看这张表）

| # | 决策点 | 结论 | 理由 |
| --- | --- | --- | --- |
| 1 | 项目边界 | 新建独立项目 `bili_audio_hub`，部署在**另一台机器**（新 VPS），独立 PostgreSQL 库 `bili_hub`，独立管理端与 Worker API | 不碰当前项目库、容器、端口、代码；当前项目零风险 |
| 2 | 控制面 / 执行面 | Hub 只做：频道枚举、视频探测、建书记录、队列分派、状态聚合、管理端、审计、同步；Colab 只做：下载音频、df、切片、双传、回报 | Colab 无公网入站，必须 **pull 模型**（主动拉任务） |
| 3 | 通信协议 | Colab → Hub 走 **HTTPS REST + 每 Worker 独立 Token**；Colab **不直连数据库** | 相比 `aduio-book-df.ipynb` 直连 PG 5432：不暴露库端口、可限权、可审计、可吊销、可水平扩容 |
| 4 | 书 / 章节粒度 | **1 个 BV 视频 = 1 本书；1 个分 P = 1 个上传章节**（超限时自动切片为多章） | 「把每个分 P 分别上传 TG/HF」映射为 `audiobook_chapters` 一行一个上传单元；同一视频的分 P 天然归属同一本书 |
| 5 | `book_id` / `chapter_id` | `book_id = bili_<BV>`；`chapter_id = (page-1)*1000 + seg_no`（整数，默认 `seg_no=1`） | 全局稳定、可排序、可预分配；与现有 `pipeline` 的 `chapter_id = chapter["id"]` 及 HF 路径 `audio/<book_id>/<chapter_id>.mp3` 完全兼容 |
| 6 | 上传顺序 | **先 HF、后 TG** | HF 同键覆盖幂等，可无限重试；TG `sendAudio` 无幂等键，放最后可把「重试导致重复消息」窗口压到最小 |
| 7 | 音频本体 | Hub 硬盘 / 数据库 / 管理端**均无音频文件**；仅存 `telegram_file_id`、`message_id`、`bot_user_id`、HF 外链、`size_bytes`、`content_sha256` 等指针与元数据 | 需求硬约束；Hub 磁盘无需大容量 |
| 8 | 与当前项目关系 | 阶段一、二：**零改动**；阶段三：当前项目仅执行 1 个纯增量迁移 `008_bilibili_hub_sync.sql` + 1 个受限同步角色，由 Hub 单向幂等推送已完成书籍 | 兼容、可回滚、不影响存量书与在跑任务 |
| 9 | 类型/来源标识 | `source='bilibili'`、`category='B站有声书'`、`tags=['bilibili','up_<mid>']`、`book_id` 前缀 `bili_`、`status=''` 五重隔离 | 列表可筛、统计可分、不会被现有频道 pipeline 误跑 |

---

## 1. 目标与范围

### 1.1 目标

1. 输入频道链接（`space.bilibili.com/<mid>`）→ **翻页拉取该 UP 主全部投稿视频**（可按标题正则、最短时长过滤），全部落成「待入库视频」。
2. 输入多 P 视频链接（`bilibili.com/video/BV.../?vd_source=...`）→ 解析出全部 `pages[]`，**每个分 P 生成一个上传任务**。
3. 每个分 P 在 Colab 上执行：**只下载音频 → ffprobe 校验 → DeepFilter 降噪 → mp3 编码 →（必要时）切片 → 上传 HF → 上传 TG → 回报指针**。
4. 全程**防重复、幂等、可中断续跑**：重复提交、重复扫描、Worker 崩溃、Colab 掉线、TG 限流、HF 冲突，都不会产生重复书/重复章/「假完成」，任务自动回到队列由任意 Worker 续跑。
5. 复用当前项目书籍字段、展示与管理流程；新增来源/类型/命名规则，支持按来源、频道、状态筛选，统计看板，审计日志，批量重试/取消/跳过/软删。
6. 阶段三把已完成（TG + HF 双成功）的书籍记录**单向幂等**同步进当前项目 `audiobook` 库，现有书籍列表直接可见，现有 pipeline 按 `(book_id, chapter_id)` 命中 HF 缓存时**跳过下载与降噪**。

### 1.2 非目标（本期不做）

- 不下载视频画面、不做视频合并/转码/抽帧/缩略图/上传 YouTube（`xdd视频搬运.ipynb` 的 YouTube 链路、封面、视频合并全部不迁移）。
- 不在 Hub 上跑 ffmpeg / DeepFilter / 下载器；Hub 不建任何音频临时目录。
- 不提供音频在线播放、下载代理、文件预览；管理端只展示指针与元数据。
- 不把「频道」自动合并成一本书（一个频道多本书；频道仅作为分组与筛选维度）。
- 不反向同步：当前项目对 bili 书的改名、标签、软删等编辑不回写 Hub；仅 `deleted_at`（软删）在同步时被尊重。
- 不做 B 站收藏夹/合集/番剧/直播；只支持 UP 主空间投稿列表与单个视频链接。
- 不承诺多账号 B 站 Cookie 池的自动扫码登录（Cookie 由管理员在 Hub 设置页粘贴；扫码登录工具可选，不列入本期验收）。

### 1.3 参考脚本拆解（借鉴 / 改造 / 弃用）

| 来源 | 模块 | 处置 |
| --- | --- | --- |
| `xdd视频搬运.ipynb` | WBI 翻页取 UP 主投稿列表（`_get_space_video_list_wbi`、`_space_mid`、`_wbi_sign`） | **借鉴**：移植到 `hub/services/bili_scan.py`；改为「翻页取全量」而非「取最新 N 条」；Cookie 存 Hub 设置项 |
| 同上 | `bilix`（`djhx-bilix==1.8.0`）+ 分片传输补丁 + 代理池 + 画质降级阶梯 | **改造**：只保留音频下载路径（音频流无画质阶梯），移植代理池/重试/超时；下载器优先 `bilix`，备选「playurl DASH 音频直下（Cookie+Referer+Range 分片）」与 `yt-dlp -f ba` |
| 同上 | `extract_audio` / `split_m4a_to_wav` / `df_and_merge_wav_files` / `_process_wav_file` | **借鉴**：DF 调用方式（v0.5.6 musl 二进制）迁入 `hub_worker/audio.py`；分段策略改为「按需切片」 |
| 同上 | YouTube 认证/上传、缩略图、视频合并、标题黑名单、已处理 URL 文件锁（`PROCESSED_URLS_FILE`） | **弃用**：防重复由数据库唯一约束 + 任务队列承担，不再用 Drive 文本文件 |
| `aduio-book-df.ipynb` | `BotPool`（随机选 Bot、429 冷却、最小间隔、统计） | **几乎原样迁移**到 `hub_worker/tg.py` |
| 同上 | `claim_next_chapter`（`FOR UPDATE SKIP LOCKED`）、`record_upload`、`check_and_mark_book_complete` | **借鉴思路、重写 SQL**：认领改 `hub_jobs` 队列 + 租约 + 尝试计数；回写改「带 Worker fencing 的单事务指针写入」，**禁止**原脚本「失败时把 file_id 覆盖为 NULL」的写法 |
| 同上 | `download_audio_file` / `verify_audio_file` / `convert_to_wav` / `run_deepfilter` / `convert_to_mp3` | **迁移**到 `hub_worker/audio.py`，补充「下载前查库跳过已完成」「输出指纹」「超限切片」 |
| 同上 | 直连 `POSTGRES_DSN`、多 Bot Token 写死环境变量 | **替换**：Worker 不拿 DB 连接串；TG/HF 配置由 Hub 在 claim/config 接口下发，Worker Token 可吊销 |

---

## 2. 总体架构

### 2.1 部署拓扑

```
                       ┌──────────────────────────── Hub 机器（新 VPS，2C4G，40G 盘，无 GPU）────────────────────────────┐
                       │                                                                                              │
  管理员浏览器 ──HTTPS──▶  Caddy (TLS 443)                                                                                  │
                       │   ├── /            → hub-web  (FastAPI + Jinja, 独立登录密码)                                 │
                       │   ├── /api/hub/*   → 管理端 API（session cookie）                                              │
                       │   └── /api/worker/*→ Worker API（X-Worker-Key）                                                │
                       │   hub-web / hub-scheduler / hub-sync（同一镜像，不同入口命令）                                    │
                       │        │                                                                                     │
                       │        ├── PostgreSQL 16（bili_hub，独立容器/卷）：books、audiobook_chapters、hub_* 表        │
                       │        ├── 定时：频道扫描、看门狗（回收过期租约）、日志清理、增量同步                             │
                       │        └── B 站 Web API 出站（WBI 列表 / view 详情）——仅元数据，几十 KB JSON                    │
                       └──────────────────────────────────────────────────────────────────────────────────────────────┘
                                 ▲   HTTPS 出站拉取（claim / heartbeat / report）        │ 阶段三：受限角色 PG 连接（只 INSERT/UPDATE books、audiobook_chapters）
                                 │                                                           ▼
   ┌─────────────┐   ┌─────────────┐   ┌─────────────┐                    ┌──────────────────────────────┐
   │ Colab 实例 A │   │ Colab 实例 B │   │ Colab 实例 N │   …               │ 当前项目（不动，仅增量迁移）      │
   │ hub_worker   │   │ hub_worker   │   │ hub_worker   │                    │ audiobook 库（202.93.4.34）   │
   │ 2~4 线程槽   │   │ 2~4 线程槽   │   │ 2~4 线程槽   │                    │ 现有 Web / pipeline / HF 缓存 │
   └──────┬──────┘   └──────┬──────┘   └──────┬──────┘                    └──────────────────────────────┘
          │ 只下音频→df→切片→传 HF/TG（产物直传，不经 Hub）                                     ▲
          └────────────────────────────────────────────── HF: PeterllTaylor/tg-aduio    TG: Bot API ─┘
```

关键点：

- **Hub 无入站到 Colab 的连接**：Colab 跑在 Google 临时容器里，没有稳定公网入口，所以一切由 Worker 主动轮询（长轮询可选，默认 5s 短轮询 + 指数退避到 15s）。
- **产物不过 Hub**：音频从 Colab 直传 HF 与 TG；Hub 只收指针。
- **Hub 是唯一事实源（阶段三之前）**：书/章/任务/Worker 状态都在 `bili_hub`；当前项目库不被写入，直到阶段三显式开启同步。

### 2.2 职责边界

| 能力 | Hub 机器 | Colab Worker | 当前项目 |
| --- | --- | --- | --- |
| 频道链接解析、全量列表抓取（WBI 翻页） | ✅ | 仅兜底（`scan_channel` 任务，Hub 被风控时） | — |
| 视频详情 / `pages[]` 探测 | ✅ | — | — |
| 建 `books` / `audiobook_chapters` / `hub_jobs` | ✅ | — | — |
| 音频下载、ffprobe、DF、mp3、切片 | ❌（永不） | ✅ | — |
| 上传 HF、上传 TG | ❌ | ✅ | — |
| 指针回写、状态聚合、重试调度、看门狗 | ✅ | 只上报 | — |
| 管理端页面 / 统计 / 审计 / 批量管理 | ✅ | — | 现有书籍页（同步后可见） |
| 音频文件存储 | **无** | 仅本机 `/content/hub_tmp`，成功即删 | 无（沿用 HF/TG 缓存） |
| 现有 pipeline 消费（YouTube） | — | — | ✅（HF 缓存直接命中） |

### 2.3 技术选型

| 层 | 选型 | 说明 |
| --- | --- | --- |
| Hub 后端 | Python 3.12 + FastAPI + Uvicorn + Jinja2 + psycopg2 | 与当前项目同栈，页面样式与交互可直接复用，维护成本最低 |
| Hub 数据库 | PostgreSQL 16（docker，独立卷、独立库 `bili_hub`） | 事务 + `FOR UPDATE SKIP LOCKED` + 部分唯一索引 + JSONB |
| 反代 / TLS | Caddy（自动 Let's Encrypt；无域名时用 Cloudflare Tunnel 或自签 + 固定指纹） | Colab 出站 443 可用；HTTPS 为硬要求（Token 与 Bot Token 在链路里） |
| 调度 | 独立进程 `hub-scheduler`（APScheduler 或 10s 轮询循环） | 频道扫描、看门狗、清理、同步；不依赖外部 Redis/Celery |
| Worker 运行时 | 纯 Python 包 `hub_worker`（requests + psycopg2 不需要），Colab 上 `pip install -q` 后运行 | 与本地测试**同一份代码**，Colab 只是换环境变量 |
| Colab 脚本 | `scripts/gen_colab.py` 生成单文件 `.ipynb`（安装 → 注册 → 拉取循环 → 回报） | 生成物只含引导代码（从 Hub 下载 `hub_worker` wheel 或 Git 仓库），不把 Token 写进 ipynb |
| 同步 | `hub-sync`（同镜像子命令），PG → PG 直连，受限角色 | 见 §12 |

---

### 2.4 端到端流程（文字版）

**A. 频道 → 全量视频列表（Hub）**

1. 管理端「添加频道」：粘贴 `https://space.bilibili.com/3546891172186632`（可一次粘贴多行）→ 仅提取 `mid`，`hub_channels` upsert（`mid` 唯一）。
2. 立即扫描或定时扫描（`auto_scan` + 间隔）→ 写一条 `hub_scan_runs(status=running)`。
3. `bili_scan.scan_channel(mid)`：WBI 签名 + Cookie 调 `x/space/wbi/arc/search?mid=<mid>&pn=1..&ps=50&order=pubdate`，**循环翻页直到返回为空/不足一页**（安全上限 200 页 ≈ 10000 条），页间 sleep 1.5~3s 随机抖动；失败（-352/-412/-799/HTTP 5xx）重试 2 次，仍失败则 `hub_scan_runs.status='blocked'`、`error_code='BILI_RISK'`，并触发告警。
4. 对每条投稿：按频道规则过滤（`title_include`/`title_exclude` 正则、`min_duration_seconds`、`max_videos`）；通过的 `INSERT INTO hub_videos ... ON CONFLICT (bvid) DO UPDATE`（已存在只刷新标题等元数据，**不改状态、不重复建书**）。
5. 对新视频执行 `probe_video`：`x/web-interface/view?bvid=` 取 `title/desc/owner/duration/pubdate/pic/pages[]`（每页含 `cid/part/duration`），在一个事务里：写 `hub_videos`、`hub_parts`、`books`（`book_status='pending'`）、`audiobook_chapters`（每 P 一行，`chapter_id=(page-1)*1000+1`）、`hub_jobs`（每章一条 `ingest_chapter`）。
6. `hub_scan_runs` 收尾：`videos_seen / videos_new / videos_enqueued / videos_skipped`，频道 `last_scan_*` 更新，写审计日志。

**B. 手动提交单个多 P 视频链接（Hub）**

1. 管理端粘贴 `https://www.bilibili.com/video/BV1PdEY6SENA/?vd_source=...` → 正则抽 `BV[0-9A-Za-z]{10}`（兼容 `av<数字>` 时经 view 接口归一为 BV；兼容 `b23.tv` 短链仅跟随 ≤3 跳且域名白名单）。
2. 已存在同 `bvid`：返回已有书与进度；只为「尚无指针且无活跃任务」的章节补建 job（幂等）；`force=true` 才把 `failed/dead` 章节重置重排。
3. 不存在：建 `hub_videos`（`channel_id=NULL`，`discover_source='manual'`）→ `probe_video` → 同 A-5。

**C. Colab Worker 处理单章（执行面核心）**

```
register → config → loop:
  claim(最多 slots 条) ─▶ 对每章起线程:
     ① 查本地/库状态：TG 已 uploaded 且 HF 已 uploaded → 直接 report done（不下载）
     ② 下载音频（只音频）：bilix audio-only（失败→playurl DASH 音频直下→yt-dlp -f ba）
        ├ 临时文件 /content/hub_tmp/job_<id>/audio.m4a
        └ ffprobe：存在音频流、时长>0.1s、与 B站分P时长差 ≤ max(5s, 2%)；不符→判损坏重下
     ③ df：ffmpeg → 16k 单声道 wav → deep-filter → wav → mp3（libmp3lame CBR 64k 单声道）
        └ DF 不可用 → 报 DF_UNAVAILABLE（DF_REQUIRED=true 时不上传未降噪音频）
     ④ 切片判定：mp3 > TG_SPLIT_THRESHOLD_MB(45) 或 时长 > TG_SPLIT_THRESHOLD_SECONDS(5400)
        └ 需要 → 固定边界切 k 段（segment i = [i*SEG_TARGET_SECONDS, (i+1)*SEG_TARGET_SECONDS)），
                 report split(k) → Hub 落库 seg 2..k 的章节行并把任务租给本 Worker（见 §6.3）
     ⑤ 每段：sha256、size；先 HF：
        ├ 目标键 audio/<book_id>/<chapter_id>.mp3，HEAD resolve：已存在且大小一致 → 跳过上传直接记指针
        └ 否则 huggingface_hub.upload_file(路径, 仓库, 键)（LFS 自动），再 HEAD 校验 200/206 + Content-Length
     ⑥ 后 TG：BotPool.sendAudio（caption 带 book_id / chapter_id / 标题），拿 file_id、message_id、bot_user_id
     ⑦ report(success)：一次提交两套指针；Hub 校验 fencing → 写指针（单调）→ 重算书状态
     ⑧ 清理 /content/hub_tmp/job_<id>
```

**D. 书完成 → 聚合 → 同步**

- 全部章节 `upload_status='uploaded' AND hf_status='uploaded'` → `books.book_status='success'`、`hub_videos.status='done'`、`done_at=now()`；部分成功 `partial`；存在终态失败 `failed`。
- 阶段三：`hub-sync` 增量推送 `book_status='success'` 且 `sync_hash` 变化的书（见 §12.4）。

---

## 3. 命名、类型、来源标识规则

### 3.1 五重隔离（与掌阅书 / 现有频道书区分）

| 维度 | 规则 | 示例 |
| --- | --- | --- |
| `books.source` | 固定 `'bilibili'`（当前项目迁移后原有数据默认 `'zhangyue'`） | `bilibili` |
| `books.category` | 固定 `'B站有声书'`（配置 `HUB_CATEGORY`）；**不写入**任何现有频道的 `TARGET_CATEGORY` | `B站有声书` |
| `books.book_id` | `bili_<BV>`，正则 `^bili_BV[0-9A-Za-z]{10}$` | `bili_BV1PdEY6SENA` |
| `books.tags` | `['bilibili', 'up_<mid>']`（`up_<mid>` 用于按频道聚合筛选）；**禁止**写 `bad` 等现有业务标记 | `['bilibili','up_3546891172186632']` |
| `books.status` | 恒 `''`（不写频道 PROJECT_FLAG，避免被现有频道任务误认领） | — |
| `source_url` | canonical：`https://www.bilibili.com/video/<BV>/`（多 P 记录本身不拆 URL，分 P 在章节上） | — |
| `external_id` | `BV` 号（唯一去重键） | `BV1PdEY6SENA` |

### 3.2 书 / 章命名

| 对象 | 规则 | 示例 |
| --- | --- | --- |
| 书名 `book_name` | `title` 去首尾空白与控制字符、压缩连续空白、截断 120 字；不加前后缀 | `《三体》有声书 第01集` |
| 作者 `author` | UP 主昵称 `owner.name`；为空回落 `UP_<mid>` | `某某有声书` |
| 章节 ID `chapter_id` | `(page-1)*1000 + seg_no`（十进制字符串，整数语义）；未切片 `seg_no=1` | P1→`"1"`，P2→`"1001"`，P3 第 2 段→`"2002"` |
| 章节名 `chapter_name` | 单 P：`{part_title or title}`；多 P：`P{page} {part_title}`；切片追加 `（第{seg_no}段）` | `P2 第二章 黑暗森林`、`P3 第三章（第2段）` |
| `books.note` | `B站·UP:<owner>·分P:<page_count>·时长:HH:MM:SS·<BV>`（只读提示） | — |
| HF 对象键 | `audio/<book_id>/<chapter_id>.mp3`（与现有 `pipeline/hf_audio.build_hf_audio_url` 完全一致） | `audio/bili_BV1PdEY6SENA/1001.mp3` |
| HF 外链 `audio_url` / `mp3Url` | `https://huggingface.co/datasets/PeterllTaylor/tg-aduio/resolve/main/audio/<book_id>/<chapter_id>.mp3` | — |
| TG caption | `bili_<BV> · <chapter_name> · <book_name>` 截断 200 字 | 便于群内人工对账 |
| Worker 临时目录 | `/content/hub_tmp/job_<job_id>/`，成功即删；失败保留至会话结束/24h | 仅在 Colab |
| Web 路由 | `/bili-hub`（频道）、`/bili-hub/videos`（视频/书）、`/bili-hub/jobs`（任务）、`/bili-hub/workers`、`/bili-hub/audit`、`/bili-hub/settings` | Hub 独立后台 |

**关于 `chapter_id` 公式的说明**：用整数 `(page-1)*1000+seg_no` 而不是 `p1`/`p1-2` 这类字符串，原因有三：① 现有 `pipeline/state.py` 取 `chapter_id = chapter.get("id", source_index)`，`pipeline/audio.py` 用它拼 HF 路径，非数字 ID 在 `chapters_data[].id` 排序与旧页面展示上有兼容风险；② 每个 P 预留 999 个段位，切片不需要重排已有 ID（重排会打断已上传指针与 HF 键）；③ 升序即 P 序，同步后章节顺序天然正确。

### 3.3 过滤与跳过规则（可配置）

- `title_include` 非空：标题须命中正则才算有声书；`title_exclude` 命中即跳过（`skip_reason='TITLE_EXCLUDED'`）。
- `min_duration_seconds`：低于阈值跳过（`TOO_SHORT`）。
- 视频为付费/充电专属/地区限制导致 `view` 或音频流取不到：章节失败码 `BILI_PRIVILEGE`，视频 `failed`，不自动重试，管理端可标记跳过。
- 单 P 时长 0 或 `pages=[]`：视频 `skipped`。

---

## 4. 数据字段与表结构

### 4.1 关系概览

```
hub_channels 1──n hub_videos 1──1 books 1──n audiobook_chapters
                     │                  │              │
                     └──n hub_parts     └──n hub_jobs ─┘ (book_id, chapter_id)
hub_channels 1──n hub_scan_runs          hub_workers 1──n hub_jobs
hub_audit_logs（全部实体审计）            hub_sync_log（阶段三按书同步台账）
```

- Hub 库中的 `books` / `audiobook_chapters` **列名与当前项目对齐**（便于同步时同名列搬运、页面组件复用），只比当前项目多出少量扩展列。
- `hub_videos` 是 B 站视频维度元数据 + 任务编排状态；`hub_parts` 是 B 站分 P 维度元数据；`audiobook_chapters` 是**上传单元**（默认 1:1 于 `hub_parts`，切片时 1:n）。

### 4.2 `hub/migrations/001_init.sql`（草案，全部 `IF NOT EXISTS`，可重复执行）

```sql
-- ═══ 0. 设置（敏感项 is_secret=true；等价当前项目 global_settings 的最小版） ═══
CREATE TABLE IF NOT EXISTS public.hub_settings (
    setting_key   text PRIMARY KEY,
    setting_value text,
    is_secret     boolean NOT NULL DEFAULT false,
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- ═══ 1. 频道源（UP 主） ═══
CREATE TABLE IF NOT EXISTS public.hub_channels (
    id                    bigserial PRIMARY KEY,
    mid                   bigint NOT NULL UNIQUE,
    name                  text NOT NULL DEFAULT '',
    space_url             text NOT NULL,
    enabled               boolean NOT NULL DEFAULT true,
    auto_scan             boolean NOT NULL DEFAULT true,
    scan_interval_minutes integer NOT NULL DEFAULT 360,
    max_videos            integer NOT NULL DEFAULT 0,      -- 0=全部（需求默认）
    title_include         text NOT NULL DEFAULT '',       -- 正则，空=不过滤
    title_exclude         text NOT NULL DEFAULT '',
    min_duration_seconds  integer NOT NULL DEFAULT 0,
    auto_enqueue          boolean NOT NULL DEFAULT true,   -- 新视频自动探测+建任务
    last_scan_at          timestamptz,
    last_scan_status      varchar(16),                     -- success/failed/blocked
    last_scan_error       text,
    video_total           integer NOT NULL DEFAULT 0,      -- 最近一次扫描 B 站返回总数
    book_total            integer NOT NULL DEFAULT 0,      -- 本频道 Hub 内书数
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now()
);

-- ═══ 2. 扫描运行记录（审计 / 告警 / 增量对照） ═══
CREATE TABLE IF NOT EXISTS public.hub_scan_runs (
    run_id          bigserial PRIMARY KEY,
    channel_mid     bigint NOT NULL,
    trigger         varchar(16) NOT NULL DEFAULT 'manual', -- manual/schedule/retry
    status          varchar(16) NOT NULL DEFAULT 'running',-- running/success/failed/blocked
    pages_fetched   integer NOT NULL DEFAULT 0,
    videos_seen     integer NOT NULL DEFAULT 0,
    videos_new      integer NOT NULL DEFAULT 0,
    videos_enqueued integer NOT NULL DEFAULT 0,
    videos_skipped  integer NOT NULL DEFAULT 0,
    error_code      varchar(32),
    error_message   text,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);
CREATE INDEX IF NOT EXISTS idx_hub_scan_runs_channel ON public.hub_scan_runs (channel_mid, run_id DESC);

-- ═══ 3. 视频（= 书，1:1） ═══
CREATE TABLE IF NOT EXISTS public.hub_videos (
    id               bigserial PRIMARY KEY,
    bvid             varchar(20) NOT NULL UNIQUE,
    aid              bigint,
    book_id          text NOT NULL UNIQUE,                 -- bili_<BV>
    channel_id       bigint REFERENCES public.hub_channels(id),
    mid              bigint,
    owner_name       text,
    title            text,
    description      text,
    cover_url        text,
    pubdate          timestamptz,
    duration_seconds integer,
    tname            text,
    source_url       text NOT NULL,
    discover_source  varchar(16) NOT NULL DEFAULT 'channel', -- channel/manual/import
    status           varchar(16) NOT NULL DEFAULT 'discovered',
    -- discovered → probing → queued → running → done | partial | failed | skipped | cancelled
    page_count       integer NOT NULL DEFAULT 0,
    chapter_count    integer NOT NULL DEFAULT 0,
    priority         smallint NOT NULL DEFAULT 100,
    skip_reason      varchar(32),
    error_code       varchar(32),
    error_message    text,
    meta             jsonb NOT NULL DEFAULT '{}'::jsonb,   -- 原始 view 快照(裁剪)/统计
    synced_at        timestamptz,                          -- 阶段三：最近成功推送时间
    sync_hash        varchar(64),                          -- 阶段三：推送内容指纹
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    probed_at        timestamptz,
    done_at          timestamptz
);
CREATE INDEX IF NOT EXISTS idx_hub_videos_channel ON public.hub_videos (channel_id, status);
CREATE INDEX IF NOT EXISTS idx_hub_videos_status  ON public.hub_videos (status, priority);

-- ═══ 4. 分P（B 站原生维度：page/cid/part_title） ═══
CREATE TABLE IF NOT EXISTS public.hub_parts (
    id               bigserial PRIMARY KEY,
    video_id         bigint NOT NULL REFERENCES public.hub_videos(id) ON DELETE CASCADE,
    bvid             varchar(20) NOT NULL,
    page             integer NOT NULL,
    cid              bigint,
    part_title       text NOT NULL DEFAULT '',
    duration_seconds integer,
    chapter_count    smallint NOT NULL DEFAULT 1,          -- 切片后回填
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (bvid, page)
);

-- ═══ 5. 书籍主表（列名对齐当前项目 books + 来源扩展） ═══
CREATE TABLE IF NOT EXISTS public.books (
    book_id          text PRIMARY KEY,
    book_name        text NOT NULL,
    author           text,
    category         text NOT NULL DEFAULT 'B站有声书',
    total_chapters   integer NOT NULL DEFAULT 0,
    book_data        jsonb,
    tags             jsonb NOT NULL DEFAULT '[]'::jsonb,
    status           text NOT NULL DEFAULT '',             -- 恒 ''
    book_status      varchar(50) NOT NULL DEFAULT 'pending',-- pending/partial/success/failed
    note             text,
    source           varchar(20) NOT NULL DEFAULT 'bilibili',
    source_url       text,
    external_id      varchar(64),
    duration_seconds integer,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    deleted_at       timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_books_external ON public.books (external_id)
    WHERE external_id IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_books_source_created ON public.books (source, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_books_deleted_at ON public.books (deleted_at);

-- ═══ 6. 上传单元（章节；默认 1 分P = 1 行，切片时 1 分P = n 行） ═══
CREATE TABLE IF NOT EXISTS public.audiobook_chapters (
    book_id                text NOT NULL,
    chapter_id             varchar(24) NOT NULL,           -- (page-1)*1000 + seg_no
    book_name              text NOT NULL,
    chapter_name           text NOT NULL,
    audio_url              text,                           -- = HF resolve 外链
    page                   integer NOT NULL DEFAULT 1,
    seg_no                 smallint NOT NULL DEFAULT 1,
    duration_seconds       integer,
    segment_start_seconds  integer,
    segment_end_seconds    integer,
    -- TG 指针（列名沿用当前项目）
    telegram_file_id       text,
    telegram_message_id    bigint,
    telegram_bot_id        integer,                        -- 池内索引，仅参考
    telegram_bot_user_id   bigint,                         -- Bot 永久 ID（下载匹配用）
    upload_status          varchar(20) NOT NULL DEFAULT 'pending',  -- pending/processing/uploaded/failed
    uploaded_at            timestamptz,
    -- HF 指针
    hf_url                 text,
    hf_status              varchar(20) NOT NULL DEFAULT 'pending',  -- pending/uploaded/failed
    hf_uploaded_at         timestamptz,
    -- 产物指纹（审计 / 去重提示）
    size_bytes             bigint,
    content_sha256         varchar(64),
    -- 执行态（冗余镜像，供管理端查询；权威在 hub_jobs）
    stage                  varchar(20),                    -- download/df/split/upload_hf/upload_tg
    worker_id              varchar(64),
    claimed_at             timestamptz,
    attempt_count          smallint NOT NULL DEFAULT 0,
    error_message          text,
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (book_id, chapter_id)
);
CREATE INDEX IF NOT EXISTS idx_chapters_book ON public.audiobook_chapters (book_id);
CREATE INDEX IF NOT EXISTS idx_chapters_incomplete ON public.audiobook_chapters (book_id)
    WHERE NOT (upload_status = 'uploaded' AND hf_status = 'uploaded');

-- ═══ 7. 任务队列（ingest_chapter / scan_channel / probe_video） ═══
CREATE TABLE IF NOT EXISTS public.hub_jobs (
    job_id           bigserial PRIMARY KEY,
    job_type         varchar(24) NOT NULL DEFAULT 'ingest_chapter',
    book_id          text,
    chapter_id       varchar(24),
    bvid             varchar(20),
    channel_mid      bigint,
    payload          jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {bvid,page,cid,part_title,duration,title,owner,chapter_name}
    status           varchar(16) NOT NULL DEFAULT 'queued',-- queued/leased/running/done/failed/dead/cancelled
    priority         smallint NOT NULL DEFAULT 100,
    attempt          smallint NOT NULL DEFAULT 0,
    max_attempts     smallint NOT NULL DEFAULT 4,
    worker_id        varchar(64),
    claimed_at       timestamptz,
    heartbeat_at     timestamptz,
    lease_expires_at timestamptz,
    next_run_at      timestamptz NOT NULL DEFAULT now(),
    error_stage      varchar(20),
    error_code       varchar(32),
    error_message    text,
    result           jsonb,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    finished_at      timestamptz
);
CREATE INDEX IF NOT EXISTS idx_hub_jobs_ready   ON public.hub_jobs (job_type, status, priority, next_run_at);
CREATE INDEX IF NOT EXISTS idx_hub_jobs_worker  ON public.hub_jobs (worker_id, status);
CREATE INDEX IF NOT EXISTS idx_hub_jobs_book    ON public.hub_jobs (book_id, chapter_id);
-- 同一章节同一时刻只允许 1 条活跃任务
CREATE UNIQUE INDEX IF NOT EXISTS uq_hub_jobs_active_chapter
    ON public.hub_jobs (job_type, book_id, chapter_id)
    WHERE job_type = 'ingest_chapter' AND status IN ('queued', 'leased', 'running');
-- 同一频道同一时刻只允许 1 条活跃扫描任务
CREATE UNIQUE INDEX IF NOT EXISTS uq_hub_jobs_active_scan
    ON public.hub_jobs (job_type, channel_mid)
    WHERE job_type = 'scan_channel' AND status IN ('queued', 'leased', 'running');

-- ═══ 8. Worker 注册表（Colab 实例） ═══
CREATE TABLE IF NOT EXISTS public.hub_workers (
    worker_id       varchar(64) PRIMARY KEY,               -- colab-<8hex>，注册时签发
    display_name    text NOT NULL DEFAULT '',
    token_hash      varchar(64) NOT NULL,                  -- sha256(worker_token)，明文只下发一次
    runtime         varchar(16) NOT NULL DEFAULT 'colab',  -- colab/local/other
    version         varchar(40),
    capabilities    jsonb NOT NULL DEFAULT '{}'::jsonb,    -- {"df":true,"hf":true,"tg":true,"slots":2}
    slots           smallint NOT NULL DEFAULT 1,
    status          varchar(16) NOT NULL DEFAULT 'online', -- online/offline/disabled
    total_jobs      integer NOT NULL DEFAULT 0,
    success_jobs    integer NOT NULL DEFAULT 0,
    failed_jobs     integer NOT NULL DEFAULT 0,
    last_seen_at    timestamptz,
    last_job_at     timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);

-- ═══ 9. 任务日志（Worker 进度/错误行；保留 14 天） ═══
CREATE TABLE IF NOT EXISTS public.hub_job_logs (
    id         bigserial PRIMARY KEY,
    job_id     bigint NOT NULL,
    worker_id  varchar(64),
    attempt    smallint,
    level      varchar(8) NOT NULL DEFAULT 'INFO',
    stage      varchar(20),
    message    text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_hub_job_logs_job ON public.hub_job_logs (job_id, id);

-- ═══ 10. 审计日志（全部写操作） ═══
CREATE TABLE IF NOT EXISTS public.hub_audit_logs (
    id          bigserial PRIMARY KEY,
    actor       varchar(80) NOT NULL,        -- admin:<user>/worker:<id>/system/scheduler/sync
    action      varchar(48) NOT NULL,        -- channel.add / video.import / job.retry / book.soft_delete / worker.disable / sync.push ...
    entity_type varchar(24),
    entity_id   text,
    book_id     text,
    detail      jsonb NOT NULL DEFAULT '{}'::jsonb,
    ip          inet,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_hub_audit_book ON public.hub_audit_logs (book_id, id);
CREATE INDEX IF NOT EXISTS idx_hub_audit_time ON public.hub_audit_logs (created_at DESC);

-- ═══ 11. 同步台账（阶段三） ═══
CREATE TABLE IF NOT EXISTS public.hub_sync_log (
    id            bigserial PRIMARY KEY,
    book_id       text NOT NULL,
    action        varchar(16) NOT NULL DEFAULT 'push',  -- push/skip_deleted/skip_conflict/error
    content_hash  varchar(64),
    chapters      integer NOT NULL DEFAULT 0,
    error_message text,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_hub_sync_book ON public.hub_sync_log (book_id, id DESC);

-- ═══ 12. 受限角色（DBA 手工执行；口令不入迁移文件） ═══
-- CREATE ROLE hub_app LOGIN PASSWORD '<strong-pass>';
-- GRANT CONNECT ON DATABASE bili_hub TO hub_app;
-- GRANT USAGE ON SCHEMA public TO hub_app;
-- GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO hub_app;
-- GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO hub_app;
```

### 4.3 `books` 字段映射（沿用当前项目展示）

| 字段 | B 站书取值 | 当前项目页面/流程如何消费 |
| --- | --- | --- |
| `book_id` | `bili_BV1PdEY6SENA` | 主键；详情/编辑/删除路由 |
| `book_name` | 视频标题（≤120 字） | 列表标题、搜索 |
| `author` | UP 昵称 | 列表作者列 |
| `category` | `B站有声书` | 分类筛选、分类统计、按分类批量删除 |
| `total_chapters` | 章节数（切片后的上传单元数） | 列表章节数、进度 `ch_uploaded/ch_total` |
| `book_data` | §4.5 标准结构 | 详情查看、`_count_chapters_from_book_data` 回退、pipeline 解析章节 |
| `tags` | `['bilibili','up_<mid>']` | 标签展示/筛选；不写 `bad` |
| `status` | `''` | 现有频道标记逻辑不命中 |
| `book_status` | `pending`（建书）→ `partial`（部分完成，Hub 用）→ `success`（同步的必要条件）→ `failed`（终态失败） | 列表状态徽标、现有统计 |
| `note` | `B站·UP:<owner>·分P:<n>·时长:HH:MM:SS·<BV>` | 备注列 |
| `source/source_url/external_id/duration_seconds` | 见 §3.1 | 迁移 008 新增列；来源徽标/筛选、去重索引 |
| `deleted_at` | 软删/回收站（Hub 与当前项目各自维护；同步时尊重当前项目的 `deleted_at`） | 回收站 |

### 4.4 `audiobook_chapters` 每行约定

- 主键 `(book_id, chapter_id)`；`chapter_name` 同 §3.2；`audio_url` = HF resolve 外链（与 `book_data` 的 `mp3Url` 同值，保证现有 `fetch_tg_cache_map(book_id, audio_urls)` 与 `hf_audio` 两条缓存匹配路径都能命中）。
- TG 指针：`telegram_file_id / telegram_message_id / telegram_bot_id / telegram_bot_user_id`；`telegram_bot_user_id` 是下载时选对 Bot Token 的永久依据（沿用当前项目约定）。
- HF 指针：`hf_url / hf_status / hf_uploaded_at`；`audio_url` 完成时与 `hf_url` 写同值。
- 指纹：`size_bytes / content_sha256`（mp3 成品，用于幂等与跨书重复提示）。
- `upload_status`（TG 维度）与 `hf_status` 相互独立：允许 `upload_status='uploaded'` 而 `hf_status='pending'` 的中间态，续跑只补缺的一侧。

### 4.5 `book_data` 标准结构（同步后与现有 pipeline 兼容）

```json
{
  "bookId": "bili_BV1PdEY6SENA",
  "bookName": "《三体》有声书 第01集",
  "picUrl": "https://i0.hdslb.com/bfs/archive/xxx.jpg",
  "chapters_data": [
    {
      "id": 1,
      "title": "P1 第一章 科学边界",
      "long": "32:10",
      "mp3Url": "https://huggingface.co/datasets/PeterllTaylor/tg-aduio/resolve/main/audio/bili_BV1PdEY6SENA/1.mp3",
      "updateTime": "2027-01-01 12:00:00"
    },
    {
      "id": 1001,
      "title": "P2 第二章 台球",
      "long": "28:45",
      "mp3Url": "https://huggingface.co/datasets/PeterllTaylor/tg-aduio/resolve/main/audio/bili_BV1PdEY6SENA/1001.mp3",
      "updateTime": "2027-01-01 12:20:00"
    }
  ],
  "bilibili": {
    "bvid": "BV1PdEY6SENA", "aid": 114514, "mid": 3546891172186632, "owner_name": "某某有声书",
    "title": "《三体》有声书 第01集", "page_count": 2, "duration": 3655,
    "pubdate": 1700000000, "cover_url": "https://i0.hdslb.com/...", "tname": "人文历史",
    "source_url": "https://www.bilibili.com/video/BV1PdEY6SENA/",
    "channel_space": "https://space.bilibili.com/3546891172186632",
    "df": {"enabled": true, "bin": "deep-filter-0.5.6", "applied": true},
    "audio": {"codec": "mp3", "bitrate": "64k", "channels": 1},
    "completed_at": "2027-01-01T04:20:00Z"
  }
}
```

> `chapters_data[].id` 为**整数**（等于 `int(chapter_id)`），`chapter_id` 为同值的十进制字符串；现有 `pipeline/state.py` 取 `chapter.get("id", source_index)`，因此 HF 路径段与 `chapter_id` 严格一致，缓存必命中。

### 4.6 「不保存音频本体」的落点

| 位置 | 约束 |
| --- | --- |
| Hub 数据库 | 无 `bytea` 列、无文件路径列；仅有指针、指纹、元数据 |
| Hub 磁盘 | 不安装 ffmpeg/bilix/df；不创建音频目录；Caddy 对 `/api/*` 请求体上限 2 MB |
| Hub 管理端 | 不代理音频流、不提供上传/下载音频的接口；仅展示指针、大小、时长、sha256 前 12 位 |
| Colab | 音频只存在于 `/content/hub_tmp/job_<id>/`，成功即删；失败保留供当次会话重试，会话结束随实例销毁 |
| 持久产物 | 仅在 HF 数据集 `PeterllTaylor/tg-aduio` 与 TG 群消息（由现有基础设施持有） |

### 4.7 写库一致性约束（必须遵守）

1. **先成功、后写指针**：TG `sendAudio` 返回 `file_id` 才写 TG 列；HF `upload_file` 成功且 resolve `HEAD` 返回 200/206 且 `Content-Length == size_bytes` 才写 `hf_url/hf_status='uploaded'`。
2. **指针只增不减**：任何失败/重试路径 **禁止** 把已有 `telegram_file_id` / `hf_url` 覆盖为 NULL（与 `aduio-book-df.ipynb` 的 `record_upload` 不同）；统一用 `COALESCE(旧值, 新值)` 或仅在「列 IS NULL」时写入。
3. **fencing**：Worker 的所有写操作（进度、切片、回报）都走 Hub API，Hub 在事务内先 `UPDATE hub_jobs ... WHERE job_id=%s AND worker_id=%s AND attempt=%s AND status IN ('leased','running') RETURNING ...`；影响 0 行 → 返回 409 `LEASE_LOST`，不做任何章节写入。Worker 收到 409 立即放弃该任务并删除临时目录。
4. **书状态由 SQL 聚合**：不依赖 Worker 端 `check_and_mark_book_complete` 容易出错的「剩余数=0」判断，统一在回报事务末尾执行聚合 SQL（见 §6.2）。
5. **同事务**：单章回报的「job 完成 + 章节指针 + 书状态重算 + 审计」在同一事务内提交。
6. 写 `books` / `audiobook_chapters` 只允许 Hub 进程（受限角色 `hub_app`），Worker 无 DB 凭据。

---

## 5. 去重与幂等

| 层级 | 机制 | 重复/并发时的结果 |
| --- | --- | --- |
| 频道 | `hub_channels.mid UNIQUE`；添加时 upsert | 重复粘贴同一频道不产生第二条 |
| 扫描 | 视频按 `bvid` upsert（`ON CONFLICT (bvid) DO UPDATE` 只刷新元数据）；`hub_scan_runs` 每次一条 | 重复扫描只补新视频；已存在视频状态/任务不动 |
| 视频/书 | `hub_videos.bvid UNIQUE`、`hub_videos.book_id UNIQUE`、`books.book_id PK`、`books.source_url` 规范化；同一 mid 下重复投稿不重复建书 | 重复提交链接返回 `{reused:true, book_id, status}`；仅当章节缺指针且无活跃 job 时补建 job |
| 章节 | `audiobook_chapters (book_id, chapter_id)` PK；章节行只在 `probe_video`/切片时创建 | 重复探测 `ON CONFLICT DO NOTHING` |
| 任务 | `uq_hub_jobs_active_chapter` 部分唯一索引 + `INSERT ... ON CONFLICT DO NOTHING RETURNING job_id` | 并发提交同章只产生 1 条活跃 job |
| HTTP | 管理端提交接口支持 `Idempotency-Key`（存 `hub_jobs.payload.client_request_id` 或 `hub_audit_logs`）；Worker 上报按 `(job_id, attempt)` 幂等（重复上报直接返回首次结果） | 客户端重试不放大 |
| 认领 | `FOR UPDATE SKIP LOCKED` + 租约 + `attempt+1` | 两个 Worker 绝不同时拿到同一 job |
| 续跑（章级） | 领取时 payload 附带 `done:{tg:bool,hf:bool}`（读自章节行）；TG 已有 `file_id` 跳过 TG，HF 已有且 HEAD 一致跳过 HF，两者都有直接 `done` | Colab 掉线/被杀，另一实例领到只补未完成的一侧 |
| HF 上传 | 目标键由 `(book_id, chapter_id)` 决定，同键覆盖即幂等；上传前 `HEAD` 比对 `Content-Length`（相等直接跳过）；上传后 `HEAD` 复核 | 重传不产生新对象；并发写同键后写覆盖、内容一致 |
| TG 上传 | Bot API 无幂等键 → 「先查库、后发送、发后立即落库」；caption 固定带 `book_id`/`chapter_id`；同一 Bot 对同一文件重复发送会被记录在 `hub_job_logs` 供人工核销，但 DB 以最后落库 `file_id` 为准；**优先顺序 HF→TG 已把重试重复窗口压到最小** | 极端情况下群内可能出现 1 条重复消息（可识别、可删），DB 不产生重复章节 |
| 切片重算 | 切片边界固定（`[i*SEG_TARGET_SECONDS, ...)`，与 Worker 无关），seg 任务被另一 Worker 领取时重新下载→同参数重切→得到同一分段字节（mp3 编码需固定参数以保证确定性）；已上传的段跳过 | 切片任务可跨 Worker 续跑 |
| 内容重复提示 | `content_sha256` 落库；完成时若同 sha 已存在于其他 `bili_` 书，写 `book_data.bilibili.duplicate_content_of` 提示，不阻断 | 人工可复核搬运/重复投稿 |
| 同步到当前项目 | 目标表按 `book_id` / `(book_id, chapter_id)` upsert；`hub_videos.sync_hash` 记录推送时内容指纹，未变跳过 | 重复运行同步不产生重复行、不覆盖人工编辑之外的数据 |
| 防误删 | 当前项目软删（`deleted_at IS NOT NULL`）的书，同步 `ON CONFLICT DO UPDATE ... WHERE books.deleted_at IS NULL` 不复活 | 用户主动删除不会被同步悄悄还原 |

---

## 6. 状态流转

### 6.1 扫描（`hub_scan_runs.status`）

```
running ──成功──▶ success
   │
   ├─ B站风控/接口失败（重试2次仍失败）──▶ blocked  （频道 last_scan_status=blocked，告警，下轮重试）
   └─ 其它异常 ──▶ failed
```

### 6.2 视频 / 书级（`hub_videos.status` ↔ `books.book_status`）

```
discovered ─▶ probing ─▶ queued ─▶ running ─┬─▶ done      （全部章节 TG+HF 成功）      books.book_status = success
     │            │                  │        ├─▶ partial   （部分完成且有章节在队列/重试）  books.book_status = pending（或 partial）
     │            │                  │        └─▶ failed    （存在 dead 章节）             books.book_status = failed
     │            ├─ 规则过滤 ─▶ skipped（skip_reason）
     └─ 探测被风控 ─▶ failed (BILI_RISK)
任意非终态 ─(管理端取消)─▶ cancelled
failed ─(批量重试)─▶ queued
```

聚合 SQL（每次章节回报事务末尾执行，幂等）：

```sql
WITH agg AS (
  SELECT
    COUNT(*)                                                          AS total,
    COUNT(*) FILTER (WHERE upload_status = 'uploaded' AND hf_status = 'uploaded') AS done,
    COUNT(*) FILTER (WHERE upload_status = 'failed'   OR hf_status = 'failed')    AS failed,
    COUNT(*) FILTER (WHERE upload_status <> 'uploaded' OR hf_status <> 'uploaded') AS remaining
  FROM public.audiobook_chapters WHERE book_id = %(book_id)s
)
UPDATE public.books b
SET book_status = CASE
      WHEN agg.total > 0 AND agg.done = agg.total      THEN 'success'
      WHEN agg.failed > 0 AND agg.remaining = agg.failed THEN 'failed'
      WHEN agg.done > 0 OR agg.failed > 0              THEN 'pending'
      ELSE 'pending' END,
    total_chapters = agg.total,
    updated_at = now()
FROM agg WHERE b.book_id = %(book_id)s
RETURNING b.book_status, agg.total, agg.done, agg.failed;
```

> 书级仅用 `pending/success/failed` 三态（与当前项目一致）；`partial` 只作为 `hub_videos.status` 的展示细分，不写入 `books.book_status`。

### 6.3 章节 / 上传单元级

字段：`upload_status`（TG 维度，沿用现列）、`hf_status`（HF 维度）、`stage`（当前子阶段）、`hub_jobs.status`（任务租约维度）。

```
                      ┌──────────────────────────── 章节主链（stage） ───────────────────────────┐
pending ─claim→ processing(lease) ─▶ download ─▶ df ─▶ [split] ─▶ upload_hf ─▶ upload_tg ─▶ done
   ▲                    │                 │          │        │            │            │
   │                    │                 └──────────┴────────┴────────────┴── 可重试错误 → retry_wait(next_run_at) ─┘
   │                    │                                                          │
   │                    └─ 租约过期（Worker 失联）──▶ 回 queued（attempt+1）         ├─ 不可重试 / 次数耗尽 ─▶ failed(dead)
   └──────── 管理端「重试」────────────── failed/dead ──┘
```

| 阶段（`stage`） | 进入条件 | 退出（成功） | 落库字段 |
| --- | --- | --- | --- |
| `download` | claim 成功 | 音频文件 ffprobe 校验通过 | `hub_job_logs` 进度 |
| `df` | 下载成功 | DF 输出 wav→mp3，ffprobe 校验通过 | `hub_job_logs` |
| `split`（可选） | `size > 45MB` 或 `duration > 5400s` | Hub 建 seg 行与 seg 任务 | `hub_parts.chapter_count`、章节行 |
| `upload_hf` | 有本地 mp3 | HEAD 200/206 且长度一致 | `hf_url/hf_status='uploaded'/hf_uploaded_at/size_bytes/content_sha256/audio_url` |
| `upload_tg` | HF 已 uploaded（或 HF 被跳过的已完成态） | `sendAudio` 返回 `file_id` | `telegram_*/upload_status='uploaded'/uploaded_at` |
| `done` | 两套指针齐全 | — | 触发书聚合 |

**切片流程（罕见路径，规则确定）**：某 P 在 `df` 后判定超限 → Worker 调 `POST /api/worker/jobs/{id}/split {worker_id, attempt, seg_count:k, segments:[{seg_no,duration,size,sha256}]}` → Hub 单事务：`UPDATE hub_jobs ... RETURNING` 校验归属 → `INSERT audiobook_chapters (chapter_id=(page-1)*1000+seg_no, seg_no=seg_no, ...) ON CONFLICT DO NOTHING`（seg 2..k）→ `INSERT hub_jobs(...) ON CONFLICT DO NOTHING` 并把这些 job **直接租给同一 Worker**（`status='leased', worker_id=同, attempt=1`）→ 返回任务列表；Worker 逐段按 `upload_hf → upload_tg → report` 完成。若该 Worker 中途失联，租约过期后 seg 任务被任意 Worker 领取：重新下载同一 P、同参数重切（`-ss/-t` 固定边界、mp3 固定参数），已 uploaded 的段跳过。`k` 上限 9（受 999 段位与 TG 单条限制的常识约束）。

### 6.4 任务（`hub_jobs.status`）

```
queued ──claim──▶ leased ──首个 progress──▶ running ──report(success)──▶ done
  ▲                  │                          │
  │                  ├─ report(retryable) ─▶ queued（next_run_at = now()+backoff，attempt 保留）
  │                  ├─ report(fatal) ─▶ failed（达到 max_attempts 或不可重试）
  │                  └─ 租约过期（lease_expires_at < now()）
  └──────────────────── 看门狗回收：attempt < max_attempts → queued；否则 dead
任意非终态 ─(管理端取消)─▶ cancelled
```

- `attempt` 在 **claim** 时 `+1`（含崩溃回收），`max_attempts` 默认 4：防止「毒任务」被无限重领。
- 可重试错误 `report(retryable)` 不增加 `attempt` 之外的惩罚，只设 `next_run_at` 退避；`error_stage/error_code/error_message` 记录最近一次失败。
- `dead` 为终态死信：管理端单条/批量重试（`attempt=0, status='queued', next_run_at=now()`）。
- 扫描任务 `scan_channel` 同理，但 `max_attempts=2`。

### 6.5 租约 / 心跳 / 看门狗 / fencing

| 参数（默认） | 值 | 说明 |
| --- | --- | --- |
| `LEASE_SECONDS` | 180 | 认领即写 `lease_expires_at = now()+180s` |
| `HEARTBEAT_SECONDS` | 30 | Worker 每 30s 批量心跳（含当前 slot 任务与进度阶段）并续租；0 行续租 → 立即停手 |
| `WORKER_OFFLINE_SECONDS` | 120 | 看门狗把 `last_seen_at` 超过 120s 的 Worker 置 `offline` |
| `WATCHDOG_INTERVAL_SECONDS` | 15 | 看门狗周期 |
| `MAX_ATTEMPTS` | 4 | 含崩溃回收 |

看门狗（纯 SQL，15s 一轮）：

```sql
-- 1) 过期租约回收
WITH expired AS (
  SELECT job_id, attempt, max_attempts FROM public.hub_jobs
  WHERE status IN ('leased','running') AND lease_expires_at < now()
  FOR UPDATE SKIP LOCKED
)
UPDATE public.hub_jobs j
SET status = CASE WHEN e.attempt >= e.max_attempts THEN 'dead' ELSE 'queued' END,
    worker_id = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
    next_run_at = now() + make_interval(secs => LEAST(1800, 30 * power(2, GREATEST(e.attempt-1,0)))),
    error_code = COALESCE(j.error_code, 'LEASE_EXPIRED'), error_stage = COALESCE(j.error_stage, 'lease'),
    error_message = COALESCE(j.error_message, 'worker lease expired'),
    finished_at = CASE WHEN e.attempt >= e.max_attempts THEN now() ELSE NULL END,
    updated_at = now()
FROM expired e WHERE j.job_id = e.job_id;

-- 2) Worker 离线
UPDATE public.hub_workers SET status='offline', updated_at=now()
WHERE status='online' AND (last_seen_at IS NULL OR last_seen_at < now() - interval '120 seconds');

-- 3) 章节执行态随任务回收复位（保留已有指针）
UPDATE public.audiobook_chapters c SET worker_id=NULL, claimed_at=NULL, stage=NULL, updated_at=now()
WHERE c.upload_status='processing'
  AND NOT EXISTS (SELECT 1 FROM public.hub_jobs j
                  WHERE j.job_type='ingest_chapter' AND j.book_id=c.book_id AND j.chapter_id=c.chapter_id
                    AND j.status IN ('leased','running'));
```

认领 SQL（`POST /api/worker/claim`，`slots` 条为一批）：

```sql
WITH candidate AS (
  SELECT j.job_id
  FROM public.hub_jobs j
  WHERE j.job_type = 'ingest_chapter'
    AND j.attempt < j.max_attempts
    AND (
      (j.status = 'queued'  AND j.next_run_at <= now())
      OR (j.status IN ('leased','running') AND j.lease_expires_at < now())
    )
  ORDER BY j.priority ASC, j.job_id ASC
  LIMIT %(limit)s
  FOR UPDATE SKIP LOCKED
)
UPDATE public.hub_jobs j
SET status = 'leased',
    worker_id = %(worker_id)s,
    attempt = j.attempt + 1,
    claimed_at = now(),
    heartbeat_at = now(),
    lease_expires_at = now() + make_interval(secs => %(lease)s),
    updated_at = now()
FROM candidate c
WHERE j.job_id = c.job_id
RETURNING j.job_id, j.book_id, j.chapter_id, j.attempt, j.payload;
```

> 同事务内把这些 `(book_id, chapter_id)` 的 `audiobook_chapters` 置 `upload_status='processing'`（仅当仍为 `pending`；已有 `uploaded` 的不动）、`worker_id`、`claimed_at`，并查回 `done:{tg,hf}` 与已上传指针一并返回，供 Worker 跳过已完成侧。

---

## 7. 失败重试

### 7.1 错误分类矩阵

| 阶段 | `error_code` | 判定 | 重试策略 | 备注 |
| --- | --- | --- | --- | --- |
| scan | `BILI_RISK` | -352/-412/403/验证码 | 退避 10min 重试 1 次 → `blocked`，告警；可切 `scan_channel` Worker 兜底 | 换 Cookie / 降低频率 |
| scan | `BILI_NET` / `BILI_5XX` | 超时/5xx | 3 次指数退避（2s/8s/30s） | |
| probe | `VIDEO_NOT_FOUND` | 62002/62004 等 | 不重试，视频 `skipped` | 已删/私有 |
| download | `BILI_AUTH` | 未登录/需要大会员/付费 | 不重试（`BILI_PRIVILEGE`） | 视频 `failed`，人工处理 |
| download | `DL_TIMEOUT` / `DL_INCOMPLETE` / `DL_HTTP_5XX` | 超时/大小不符/5xx | 单任务内 3 次（5s/15s/45s ±20% jitter） | bilix → playurl 直下 → yt-dlp 逐级降级 |
| download | `DL_PROXY_BAD` | 代理不通/出口被限 | 换代理出口重试 2 次 | Worker 侧代理池轮换 |
| verify | `AUDIO_INVALID` | 无音频流/时长偏差超阈 | 重下 2 次，仍失败 → job retryable | 阈值 `max(5s, 2%)` |
| df | `DF_UNAVAILABLE` | 二进制缺失/无法执行 | 重下 df 二进制 1 次；仍失败 → fatal（`DF_REQUIRED=true`） | **不上传未降噪音频** |
| df | `DF_FAILED` | 非零退出/无输出 | 重试 1 次 | |
| upload_hf | `HF_AUTH` | 401/403 | **fatal**，告警 | 不消耗重试次数，等管理员换 Token |
| upload_hf | `HF_5XX` / `HF_TIMEOUT` / `HF_COMMIT_CONFLICT` | 5xx/超时/409 | 先 HEAD 复查是否已被写入；未写入则 3 次退避后 job retryable | 409 多为并发提交同键 |
| upload_tg | `TG_429` | `retry_after` | 按 `retry_after` 冷却该 Bot 并换 Bot，**不计任务失败** | BotPool 内处理 |
| upload_tg | `TG_TOO_LARGE` | 413/400 file too big | 触发切片重做（§6.3） | 兜底规则 |
| upload_tg | `TG_5XX` / `TG_NET` | 5xx/网络 | 换 Bot 重试 3 次后 job retryable | |
| upload_tg | `TG_AUTH` | 401 token 失效 | 把该 Bot 移出池并告警；换 Bot；全池失效 → fatal | |
| 任意 | `LEASE_EXPIRED` | 看门狗 | attempt+1 回队列 | 崩溃回收 |
| 任意 | `WORKER_LOST` / `WORKER_DRAIN` | 心跳失败（0 行）/ 管理端踢下线 | Worker 自行停止并清理；租约过期回收 | |
| 同步 | `SYNC_DB_DOWN` / `SYNC_CONFLICT` | 连接失败/冲突 | 下轮重试；冲突记录 `hub_sync_log` | 见 §12 |

**重试计数规则**：只有 `job retryable` 与崩溃回收计入 `attempt`；`TG_429` 冷却、`LEASE` 回收在 `attempt<max_attempts` 内；`fatal` 直接 `failed`（`attempt` 不再增加，管理员修复后可批量重试）。

### 7.2 单任务内重试（Worker 侧）

- 下载：3 次（退避 5/15/45s）；每次换代理出口（若启用代理池）。
- df：失败重试 1 次；成功后做 `ffprobe` 时长/流校验。
- HF：`upload_file` 失败退避 3 次；每次前 `HEAD` 复查（避免 409 后实际已成功）。
- TG：BotPool 轮换最多 `MAX_RETRIES=5` 次；单 Bot 连续 429 冷却 `retry_after`；单 Bot 最小间隔 3s。
- 整章处理超时（`JOB_TIMEOUT_SECONDS=3600`）：Worker 自行上报 retryable 并释放；避免长挂占用 slot。
- 所有重试都会 `POST /api/worker/jobs/{id}/log`（只留 stage/错误摘要，不写 Token/Cookie）。

### 7.3 任务级重试与跨 Worker 续跑

- 失败 → `queued`（`next_run_at` 退避 30s → 60s → 120s → 240s，封顶 30min）→ 任意 Worker claim。
- 续跑依据章节行指针：`tg uploaded` 跳过 TG，`hf uploaded` 跳过 HF；两者都齐则 `report(done)` 不下载（若该章 job 是被错误重排的）。
- 切片重算见 §6.3。

### 7.4 死信与告警

- `dead` 任务在管理端「死信」页集中展示（`error_code/error_stage/最近日志`），支持按错误码筛选、批量重试、批量跳过（章节 `skipped` 需管理员确认）。
- 告警渠道：Hub 设置项 `ALERT_TG_BOT_TOKEN` + `ALERT_TG_CHAT_ID`（可复用生产 Bot 发文本消息），触发条件：① 频道扫描 `blocked`；② 连续 10 条 `TG_AUTH/HF_AUTH/DF_UNAVAILABLE`；③ 死信数 > 阈值；④ 无在线 Worker 且存在 `queued` 任务超过 30min。

---

## 8. 权限与安全

### 8.1 三个平面的鉴权

| 平面 | 入口 | 凭据 | 规则 |
| --- | --- | --- | --- |
| 管理端 | `https://<hub>/`、`/api/hub/*` | 管理员账号密码（`HUB_ADMIN_USER`/`HUB_ADMIN_PASSWORD_HASH`，bcrypt；session Cookie `HttpOnly; Secure; SameSite=Lax`，HMAC 签名类似当前 relay 面板） | 失败 5 次 / 5 分钟限流；CSRF token 于所有写请求；仅管理员可登录 |
| Worker | `/api/worker/*` | `X-Worker-Key: <worker_token>`（注册接口用一次性 `WORKER_BOOTSTRAP_KEY` + 会话名） | Token 只存 `sha256`；可禁用/吊销（`hub_workers.status='disabled'`，Token 立即失效）；按 worker_id 限流（claim 5s 一次、report 60 次/分） |
| 同步链路（阶段三） | Hub → 当前项目 PostgreSQL 5432 | 受限角色 `bili_sync`（仅 `SELECT/INSERT/UPDATE` 于 `books`、`audiobook_chapters`；**无 DELETE/DDL/其他表**） | `pg_hba.conf` 仅放行 Hub 出口 IP（`host audiobook bili_sync <hub-ip>/32 scram-sha-256`）；连接串只存 Hub 侧 `hub_settings`（`is_secret=true`）；首选 TLS（`sslmode=require`，若当前 PG 未开 TLS 则至少白名单 IP） |

> Worker **不能**访问管理端接口；管理员 Cookie 不能访问 Worker 接口；三个前缀由不同依赖注入校验，互不复用。

### 8.2 密钥管理矩阵

| 密钥 | 存放位置 | 下发方式 | 轮换 |
| --- | --- | --- | --- |
| B 站 Cookie（SESSDATA 等） | Hub `hub_settings`（`is_secret`） | 仅 Hub 内部使用；兜底 `scan_channel` Worker 在 claim payload 中短期下发（可选） | 管理端设置页粘贴更新 |
| TG Bot Tokens（14 个）+ `TG_CHAT_ID` | Hub `hub_settings` | Worker `GET /api/worker/config`（HTTPS + Worker Token）下发，响应不落日志 | 设置页更新；单 Bot 失效池内剔除 |
| HF Write Token（`PeterllTaylor/tg-aduio` 写权限） | Hub `hub_settings` | 同上 | 设置页更新 |
| Worker Token | 生成于注册，明文仅返回一次；Hub 存 hash | Colab 仅在会话内存中持有（不写 Drive/ipynb） | 管理端「吊销」→ 该 Worker 立即失效需重注册 |
| `WORKER_BOOTSTRAP_KEY` | Hub 环境变量；写入 Colab 脚本时用 Colab Secrets 或运行时输入 | 注册接口校验 | 可定期轮换；泄露后旧 key 失效 |
| `HUB_ADMIN_PASSWORD` | Hub 环境变量（hash） | — | 重启容器生效 |
| `bili_sync` 口令 | Hub 环境变量 / `hub_settings` | — | DBA 改密后同步更新 |

- **禁止**：任何 Token/Cookie 写入 Git、写入计划文档、写进 ipynb 明文、打印到日志（日志脱敏：`sk-***`、`bot***`、`hf_***`、Cookie 只留前 8 位）。
- Hub 设置页对 `is_secret` 项只显示掩码与「已配置」状态。

### 8.3 网络与主机加固

- 仅开放 `443`（Caddy）与 `22`（SSH，密钥登录 + fail2ban）；Hub PostgreSQL `5432` **不对外**（仅 docker 内网）。
- Caddy：HSTS、请求体上限（`/api/hub/*` 1MB）、访问日志脱敏；Worker API 限流（按 worker_id/IP）。
- Hub 主机：独立 systemd 服务或 docker compose（`restart: unless-stopped`）、ufw 默认拒绝入站、每日 `pg_dump bili_hub` 到本地留存 7 天（无音频，体积极小）。
- Colab 侧：视为不可信执行环境——Worker Token 只能操作自己的任务、只能上报指针、无法读别人的书；即使 Token 泄露，攻击者最多浪费队列任务（可吊销、可审计）。

### 8.4 数据最小化与审计

- Hub 不落音频本体（§4.6）；不记录 `vd_source` 等追踪参数；`description` 截断 2000 字入库。
- `hub_audit_logs` 记录：频道/视频/书的增删改、任务重试/取消/跳过、Worker 注册/禁用/吊销、设置变更、同步推送/跳过/失败；保留 180 天，管理端可查。
- `hub_job_logs` 保留 14 天自动清理（调度器每日 03:00）。
- 审计与日志仅追加；管理端不提供删除审计入口。

### 8.5 输入校验与风控

- 频道链接：`space.bilibili.com/<数字 mid>`；允许 `m.space.bilibili.com`；`mid` 必须 1~20 位数字；禁止把任意 URL 当频道。
- 视频链接：正则抽 `BV[0-9A-Za-z]{10}`（`av\d+` 经 view 归一）；`b23.tv` 短链只跟随 ≤3 跳且每跳主机属于白名单 `bilibili.com` / `bilibili.cn` / `b23.tv`；仅 `https`。
- 所有出站请求限定 `api.bilibili.com`、`*.hdslb.com`、`*.bilivideo.com`、`huggingface.co`、`api.telegram.org`（换域需配置），防 SSRF。
- SQL 全部参数化；模板输出默认转义（书名可能含 HTML 特殊字符）。
- B 站请求频率：扫描页间 1.5~3s 抖动；单 Worker 对 B 站并发 ≤ slots；避免触发 -352/-412。

---

## 9. 管理端与接口

### 9.1 页面

| 页面 | 路由 | 内容 |
| --- | --- | --- |
| 频道 | `/bili-hub/channels` | 频道列表（mid、名称、启用、规则、上次扫描、视频数/书数、完成率）、添加（单条/批量粘贴）、立即扫描、启停、编辑规则、扫描历史 |
| 视频 / 书籍 | `/bili-hub/videos` | 视频/书列表（`book_id`、标题、UP、分P数、章节进度 `TG x/y · HF x/y`、状态、同步状态、时间）；**筛选**：频道、状态、书状态、来源（全部=bili）、发布时间、关键词；操作：详情、重新探测、重排失败、忽略、软删、加入同步 |
| 详情 | `/bili-hub/videos/{bvid}` | 元数据、`book_data` 摘要、章节表（`chapter_id`、名称、时长、大小、sha256 前 12、TG file_id 后缀、bot_user_id、HF 链接、双状态、stage、worker、错误）、任务与日志时间线 |
| 任务 | `/bili-hub/jobs` | 按状态/类型/错误码/worker/书筛选；单条重试/取消；批量重试/取消；死信页签 |
| Worker | `/bili-hub/workers` | 在线状态、slots、当前任务、累计成功/失败、最后心跳、版本；禁用/启用/吊销 Token |
| 统计 | `/bili-hub/stats` | 见 §9.4 |
| 审计 | `/bili-hub/audit` | 时间、操作者、动作、实体、详情（JSON 折叠） |
| 设置 | `/bili-hub/settings` | B 站 Cookie、TG Bot 池/Chat、HF 仓库/Token、切片阈值、扫描参数、告警、同步开关与「立即同步」 |

### 9.2 筛选 / 统计 / 批量管理清单

- **筛选**：频道、`hub_videos.status`、`books.book_status`、`error_code`、`discover_source`、标题/书名关键词、发布日期区间、是否已同步、是否切片。
- **统计**（实时 SQL，量小无需缓存）：
  - 总览：频道数、视频数、书数、分P数、章节数、`done/pending/failed/dead` 章节数、完成率；
  - 按频道：视频数、完成率、耗时中位数、失败 top 错误码；
  - 按日期：近 14 天新增书/完成章节（柱状）；
  - HF 侧：已上传对象总大小、平均单章大小、TTFB 校验失败数；TG 侧：按 Bot 统计上传达数/429 次数（来自 Worker 上报的 metrics 汇总）；
  - Worker 侧：在线数、24h 产出章节数、平均单章耗时、失败率；
  - 同步侧：已同步书数、最近同步时间、跳过（回收站）数、失败数。
- **批量管理**：批量添加频道、批量选择视频「强制重排/忽略/软删/立即同步」、批量重试/取消任务、批量跳过死信章节、按频道/日期导出清单 CSV（`bvid,book_id,title,chapter_count,status,tg_done,hf_done,hf_total_bytes`）、批量删除单章指针记录（仅审计场景，需二次确认）。

### 9.3 Worker API（前缀 `/api/worker`，`X-Worker-Key`）

| 方法 & 路径 | 请求要点 | 响应要点 |
| --- | --- | --- |
| `POST /register` | `{bootstrap_key, display_name, runtime:"colab", version, capabilities, slots}` | `{worker_id:"colab-1a2b3c4d", worker_token}`（明文只此一次） |
| `GET /config` | — | `{tg:{chat_id, bot_tokens:[...], api_base, min_interval, max_retries}, hf:{repo, token, revision}, limits:{split_threshold_mb, seg_target_seconds, max_download_mb, job_timeout_seconds, df_required}, proxy:{enabled, list_url}}`；响应头 `Cache-Control: no-store` |
| `POST /heartbeat` | `{worker_id, running:[{job_id, attempt, stage, percent}], stats:{...}}` | 续租成功任务列表 `{active_job_ids:[...], drain:false}`；为空表示租约已丢，应立即停止 |
| `POST /claim` | `{worker_id, limit:slots}` | `{jobs:[{job_id, attempt, book_id, chapter_id, bvid, page, cid, part_title, chapter_name, book_name, duration, done:{tg,hf}, tg:{file_id,message_id,bot_user_id}, hf:{url,size}}]}` 或 `204` |
| `POST /jobs/{job_id}/progress` | `{worker_id, attempt, stage, percent, note?}` | `{ok:true}` / `409 LEASE_LOST` |
| `POST /jobs/{job_id}/log` | `{worker_id, attempt, level, stage, message}` | `{ok:true}`（服务端截断 500 字、脱敏） |
| `POST /jobs/{job_id}/split` | `{worker_id, attempt, seg_count, segments:[{seg_no,duration,size,sha256}]}` | `{chapters:[{chapter_id, seg_no, ...}], jobs:[...已租给本 Worker]}` |
| `POST /jobs/{job_id}/report` | `{worker_id, attempt, outcome:"success"|"retryable"|"fatal", error:{stage,code,message}?, tg?:{file_id,message_id,bot_id,bot_user_id}, hf?:{key,url,size,sha256}, audio?:{duration,bitrate,df_applied}, metrics:{seconds}}` | `{ok:true, book:{book_status,done,total}, job:{status}}` / `409 LEASE_LOST` |

### 9.4 管理端 API（前缀 `/api/hub`，session）

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /channels` | 批量添加频道 `{urls:[...], rules?}` → 每个 mid upsert 并入 `scan_channel` 队列，返回新建/已存在 |
| `GET /channels` / `PATCH /channels/{mid}` / `DELETE /channels/{mid}` | 列表/改规则与启停/软删（`enabled=false`；不删历史书） |
| `POST /channels/{mid}/scan` | 立即扫描（写 `hub_scan_runs`） |
| `POST /videos/import` | 提交视频链接（单条/批量，`Idempotency-Key`、`force`） |
| `GET /videos` / `GET /videos/{bvid}` | 列表（筛选/分页）/ 详情（章节 + 任务 + 日志） |
| `POST /videos/{bvid}/requeue` / `POST /videos/batch-action` | 重排失败章节 / 批量 action：`requeue|skip|soft_delete|sync` |
| `GET /stats`、`GET /audit`、`GET /workers`、`POST /workers/{id}/disable`、`POST /workers/{id}/revoke` | 统计、审计、Worker 管理 |
| `POST /jobs/{id}/retry` / `POST /jobs/{id}/cancel` / `POST /jobs/batch` | 任务操作 |
| `GET /settings` / `PUT /settings` | 设置读写（敏感项掩码） |
| `POST /sync/run` / `GET /sync/status` | 触发同步 / 同步台账 |

---

## 10. 配置项（`hub_settings` / 环境变量）

| Key | 默认 | 说明 |
| --- | --- | --- |
| `HUB_CATEGORY` | `B站有声书` | 书籍分类 |
| `HUB_TAG_PREFIX` | `bilibili` | 固定标签 |
| `BILI_COOKIE` | （必填，secret） | 扫描 WBI 列表所需 Cookie |
| `SCAN_PAGE_SIZE` | `50` | 每页条数 |
| `SCAN_MAX_PAGES` | `200` | 翻页安全上限 |
| `SCAN_INTERVAL_MINUTES` | `360` | 默认频道自动扫描间隔（频道可覆盖） |
| `SCAN_PAGE_DELAY_MS` | `1500~3000` | 页间随机延时 |
| `WORKER_BOOTSTRAP_KEY` | （必填，env） | Colab 注册引导密钥 |
| `LEASE_SECONDS` / `HEARTBEAT_SECONDS` / `WORKER_OFFLINE_SECONDS` | `180 / 30 / 120` | 租约 |
| `MAX_ATTEMPTS` | `4` | 单任务最大尝试（含崩溃回收） |
| `TG_CHAT_ID`、`TG_BOT_TOKENS`、`TG_API_BASE`、`TG_MIN_INTERVAL`、`TG_MAX_RETRIES` | 生产音频群 / 现有 14 Bot / `https://api.telegram.org` / `3` / `5` | TG 参数（阶段一/二可用测试群） |
| `HF_AUDIO_REPO` / `HF_AUDIO_TOKEN` / `HF_REVISION` | `PeterllTaylor/tg-aduio` / secret / `main` | HF 参数 |
| `AUDIO_BITRATE` | `64k`（单声道 CBR） | 成品 mp3 |
| `TG_SPLIT_THRESHOLD_MB` / `TG_SPLIT_THRESHOLD_SECONDS` / `SEG_TARGET_SECONDS` | `45 / 5400 / 3600` | 切片阈值与段长 |
| `DF_REQUIRED` | `true` | DF 不可用则不上传 |
| `JOB_TIMEOUT_SECONDS` | `3600` | 单章处理上限 |
| `SYNC_ENABLED` / `SYNC_INTERVAL_SECONDS` / `CURRENT_APP_DSN`（secret） | `false`（阶段三开启） / `600` / — | 同步开关、周期、当前项目受限连接串 |
| `ALERT_TG_CHAT_ID` / `ALERT_TG_BOT_TOKEN` | 空 | 告警 |

---

## 11. 部署拓扑与运行

### 11.1 Hub 机器（新 VPS）

- 规格建议：2 vCPU / 4 GB / 40 GB SSD / 公网 IPv4 / 域名（或 Cloudflare Tunnel）。无 GPU、无大存储（不含音频）。
- 目录：`/opt/bili_audio_hub/{docker-compose.yml, .env, data/pg, Caddyfile}`；镜像来源：GitHub 仓库（CI 构建）或 `git pull && docker compose build`。
- 容器：`hub-postgres`（卷 `pgdata`）、`hub-web`（uvicorn，多 worker 1）、`hub-scheduler`（同镜像 `python -m hub.scheduler`）、`caddy`。
- 备份：每日 `pg_dump bili_hub | gzip` 保留 7 份（仅元数据，<100MB）。
- 首次部署顺序：迁移 `001_init.sql` → 启动 web/scheduler → 设置页填 Cookie/TG/HF/Bootstrap → 添加频道试扫。

### 11.2 Colab 脚本形态（阶段二生成物）

`colab/hub_worker_colab.ipynb`（由 `scripts/gen_colab.py` 生成，仅 5 个单元格）：

1. **安装**：`apt-get install -y ffmpeg`；下载 `deep-filter-0.5.6` 到 `/opt/deep-filter`；`pip install -q hub_worker-<ver>-py3-none-any.whl`（从 Hub 的静态文件或私有 Release 获取）。
2. **参数**：`HUB_URL`、`BOOTSTRAP_KEY`（Colab Secrets 或 `input()`）、`SLOTS=2`、`DISPLAY_NAME`；**不含任何 TG/HF/DB 密钥**（由 `/config` 下发到内存）。
3. **注册**：`client = WorkerClient(...).register()`。
4. **主循环**：`asyncio`/线程池：`while not draining: jobs = claim(slots - running); for job: Thread(run_job)`；`run_job` 即 §2.4-C 的 ①~⑧；每 30s 心跳由独立线程负责；`report` 失败自动重试并回滚到「重新 claim」。
5. **状态**：每 60s 打印 `slots 占用、累计完成、最近错误码、心跳`；提供 `STOP` 开关让会话优雅退出（`drain`）。

### 11.3 调度任务（`hub-scheduler`）

| 周期 | 任务 |
| --- | --- |
| 15s | 看门狗（§6.5） |
| 60s | 到期频道扫描（`auto_scan` 且 `last_scan_at + interval < now()`）→ 入 `scan_channel` 队列由 Hub 自执行（或 Worker 兜底） |
| 60s | 新 `discovered` 视频探测 + 建章 + 建 job（若 `auto_enqueue`） |
| 600s | 增量同步（`SYNC_ENABLED=true` 时） |
| 每日 03:00 | 清理 14 天前 `hub_job_logs`、跨库过期临时状态复位 |

---

## 12. 兼容性与迁移

### 12.1 双库边界

| 库 | 所在机器 | 阶段一/二 | 阶段三 |
| --- | --- | --- | --- |
| `bili_hub`（新） | Hub 机器 | 读写（独立） | 读写（事实源） |
| `audiobook`（当前项目） | 当前项目主机（`202.93.4.34`） | **完全不碰** | 只接受 Hub 推送的 `books` + `audiobook_chapters` upsert（受限角色），不改其他表 |

### 12.2 Hub 库初始化（全新，无兼容包袱）

- `hub/migrations/001_init.sql`（§4.2）在空库执行；迁移执行器可照搬当前项目 `backend/migrations.py` 的思路（`hub_migrations` 记录表），但运行在 Hub 自己的库。

### 12.3 当前项目迁移 `migrations/008_bilibili_hub_sync.sql`（纯增量、幂等、不改存量数据）

```sql
-- ═══ Bilibili 独立入库中台（bili_audio_hub）同步落点 ═══
-- 只在阶段三执行；全部 ADD COLUMN IF NOT EXISTS；不新增 NOT NULL 无默认列，不回填存量行。

-- 1) books：来源与外部标识（存量行 source 取默认 'zhangyue'，语义正确，无需 UPDATE）
ALTER TABLE public.books ADD COLUMN IF NOT EXISTS source           varchar(20) NOT NULL DEFAULT 'zhangyue';
ALTER TABLE public.books ADD COLUMN IF NOT EXISTS source_url       text;
ALTER TABLE public.books ADD COLUMN IF NOT EXISTS external_id      varchar(64);
ALTER TABLE public.books ADD COLUMN IF NOT EXISTS duration_seconds integer;
CREATE INDEX IF NOT EXISTS idx_books_source_created
    ON public.books (source, created_at DESC);
-- 仅对 bilibili 书去重；软删的不占唯一键
CREATE UNIQUE INDEX IF NOT EXISTS uq_books_external_bilibili
    ON public.books (external_id)
    WHERE source = 'bilibili' AND external_id IS NOT NULL AND deleted_at IS NULL;

-- 2) audiobook_chapters：HF 指针与产物指纹（存量行 hf_status 保持 NULL = 不适用，不给存量回填语义）
ALTER TABLE public.audiobook_chapters ADD COLUMN IF NOT EXISTS hf_url           text;
ALTER TABLE public.audiobook_chapters ADD COLUMN IF NOT EXISTS hf_status        varchar(20);
ALTER TABLE public.audiobook_chapters ADD COLUMN IF NOT EXISTS hf_uploaded_at   timestamptz;
ALTER TABLE public.audiobook_chapters ADD COLUMN IF NOT EXISTS duration_seconds integer;
ALTER TABLE public.audiobook_chapters ADD COLUMN IF NOT EXISTS size_bytes       bigint;
ALTER TABLE public.audiobook_chapters ADD COLUMN IF NOT EXISTS content_sha256   varchar(64);
CREATE INDEX IF NOT EXISTS idx_chapters_hf_uploaded
    ON public.audiobook_chapters (book_id) WHERE hf_status = 'uploaded';

-- 3) 受限同步角色（DBA 手工执行，口令不入迁移文件）
-- CREATE ROLE bili_sync LOGIN PASSWORD '<strong-pass>';
-- GRANT CONNECT ON DATABASE audiobook TO bili_sync;
-- GRANT USAGE ON SCHEMA public TO bili_sync;
-- GRANT SELECT, INSERT, UPDATE ON public.books, public.audiobook_chapters TO bili_sync;
-- REVOKE DELETE, TRUNCATE, REFERENCES, TRIGGER ON ALL TABLES IN SCHEMA public FROM bili_sync;
```

**回滚**：新增列/索引对旧代码透明（旧代码 `SELECT *` 时多列无影响；仅在 `books.py` 显式列出列时需确保默认值兼容）。回滚应用版本即可，列可保留；如需彻底清理，先软删后 `DROP INDEX`，列保留更安全。

### 12.4 同步器 `hub-sync`

**筛选**：`books.book_status='success'` AND 所有章节 `upload_status='uploaded' AND hf_status='uploaded'` AND `(synced_at IS NULL OR sync_hash <> 当前指纹)`。指纹 `sync_hash = sha256(book 关键字段 + 各章 chapter_id/tg_file_id/hf_url/size/sha256)`，指针或元数据变更才重推。

**单书事务（每个书一个事务，失败只回滚本书，记 `hub_sync_log(action='error')`，下轮重试）**：

```sql
-- ① 书 upsert；若当前项目里已被软删（deleted_at 非空）则 WHERE 条件挡住，影响 0 行 → 记 skip_deleted
INSERT INTO public.books
  (book_id, book_name, author, category, total_chapters, book_data, tags, status, book_status, note,
   source, source_url, external_id, duration_seconds, created_at, updated_at)
VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, 'bilibili', %s, %s, %s, %s, %s)
ON CONFLICT (book_id) DO UPDATE SET
  book_name = EXCLUDED.book_name,
  author    = EXCLUDED.author,
  category  = EXCLUDED.category,
  total_chapters = EXCLUDED.total_chapters,
  book_data = EXCLUDED.book_data,
  tags      = EXCLUDED.tags,
  book_status = 'success',
  note      = EXCLUDED.note,
  source = 'bilibili', source_url = EXCLUDED.source_url,
  external_id = EXCLUDED.external_id, duration_seconds = EXCLUDED.duration_seconds,
  updated_at = now()
WHERE public.books.deleted_at IS NULL
RETURNING book_id;

-- ② 章节逐行 upsert：同 (book_id, chapter_id) 覆盖；指针用 COALESCE 单调合并
INSERT INTO public.audiobook_chapters
  (book_id, chapter_id, book_name, chapter_name, audio_url,
   telegram_file_id, telegram_message_id, telegram_bot_id, telegram_bot_user_id,
   upload_status, uploaded_at, hf_url, hf_status, hf_uploaded_at,
   duration_seconds, size_bytes, content_sha256)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'uploaded', %s, %s, 'uploaded', %s, %s, %s, %s)
ON CONFLICT (book_id, chapter_id) DO UPDATE SET
  book_name = EXCLUDED.book_name,
  chapter_name = EXCLUDED.chapter_name,
  audio_url = EXCLUDED.audio_url,
  telegram_file_id = COALESCE(public.audiobook_chapters.telegram_file_id, EXCLUDED.telegram_file_id),
  telegram_message_id = COALESCE(public.audiobook_chapters.telegram_message_id, EXCLUDED.telegram_message_id),
  telegram_bot_id = COALESCE(public.audiobook_chapters.telegram_bot_id, EXCLUDED.telegram_bot_id),
  telegram_bot_user_id = COALESCE(public.audiobook_chapters.telegram_bot_user_id, EXCLUDED.telegram_bot_user_id),
  upload_status = 'uploaded',
  uploaded_at = COALESCE(public.audiobook_chapters.uploaded_at, EXCLUDED.uploaded_at),
  hf_url = COALESCE(EXCLUDED.hf_url, public.audiobook_chapters.hf_url),
  hf_status = 'uploaded', hf_uploaded_at = COALESCE(public.audiobook_chapters.hf_uploaded_at, EXCLUDED.hf_uploaded_at),
  duration_seconds = EXCLUDED.duration_seconds, size_bytes = EXCLUDED.size_bytes,
  content_sha256 = EXCLUDED.content_sha256;
```

- 写完 `books` 与全部章节后，回写 Hub：`hub_videos.synced_at=now(), sync_hash=<hash>`，`hub_sync_log(action='push')`。
- 模式：`--dry-run`（只打印将推送的书数与冲突）、`--book-id`（单本）、`--batch 50`、`--all`（忽略 `sync_hash` 全量重推，用于修复）。
- 备选通道：若 Hub 到当前项目 PG 5432 网络不通，可在当前项目主机运行 `scripts/pull_sync.py`，通过 Hub 只读导出 API（`GET /api/hub/export/books?since=<cursor>`，返回同构 JSON）拉取后写本地库；数据契约与直连完全一致。

### 12.5 对现有功能影响逐项核对（阶段三后）

| 现有能力 | 影响 | 说明 / 需要的改动 |
| --- | --- | --- |
| 书籍列表/搜索/分页 | 正常显示新书 | `books.py` 的 SELECT 显式列需加入 `b.source`（若前端要徽标）；其余列同名 |
| 分类筛选与分类统计 | 多出 `B站有声书` 分类 | 无需改，按 `category` 聚合自动出现 |
| 标签筛选 | 新增 `bilibili`、`up_<mid>` | 无需改 |
| 书籍详情（`book_data`） | 正常渲染 | `chapters_data` 标准结构；`id` 为整数 |
| 回收站/软删/还原 | 正常工作 | 同步不复活已软删书 |
| 按分类批量删除 | 可用 | 可整类清理 `source='bilibili'` |
| 现有频道/定时任务/pipeline | 不命中 | `books.status=''`、`category` 不在任何频道 `TARGET_CATEGORY`；HF 缓存命中路径 `audio/bili_...` 与 `(book_id, chapter_id)` 一致 |
| 章节统计（`ch_uploaded/ch_failed/ch_has_bot_uid`） | 正确 | `upload_status='uploaded'`、`telegram_bot_user_id` 已写 |
| 数据库体积 | 增量极小 | 仅元数据行（每书 1 + 每章 1） |

**建议的最小 UI 改动（可选，阶段三一起做）**：`backend/api/books.py` 列表 `source` 查询参数与返回字段；`books.html` 来源徽标（`B站`）+ 来源下拉筛选。不改则新书也可通过「分类=B站有声书」筛出。

### 12.6 回滚预案

| 场景 | 动作 |
| --- | --- |
| 阶段三同步异常 | 关闭 `SYNC_ENABLED`；在当前项目 `UPDATE books SET deleted_at=now() WHERE source='bilibili'`（软删，可还原）；Hub 数据不受影响 |
| 当前项目升级回退 | 仅回退应用版本；迁移列保留无害 |
| Hub 故障 | 当前项目不受影响；Colab Worker 心跳失败自停；Hub 恢复后租约过期回收续跑 |
| 需要彻底移除同步数据 | `DELETE FROM audiobook_chapters WHERE book_id IN (SELECT book_id FROM books WHERE source='bilibili')`（仅 DBA 手工执行，非应用角色），再软删/物理删 books |

---

## 13. 验收标准

### 13.1 功能验收（逐条可测）

| # | 检查项 | 预期结果 |
| --- | --- | --- |
| F1 | 添加频道 `space.bilibili.com/3546891172186632` 并扫描 | `hub_scan_runs` 成功；`hub_videos` 数量 = B 站空间投稿总数（`page.count`，或受 `max_videos` 限制）；重复扫描新增 0 条 |
| F2 | 提交多 P 链接 `BV1PdEY6SENA`（带 `vd_source`） | 仅建 1 本书 `bili_BV1PdEY6SENA`；`hub_parts`/章节数 = `pages.length`；每 P 一条 `ingest_chapter` job；再次提交返回 `reused:true` 且不新增 job |
| F3 | 单章处理完成 | `telegram_file_id` 非空且 `getFile` 可取；`hf_url` HEAD 200/206 且 `Content-Length == size_bytes`；`content_sha256` 与本地一致；`chapter_name`/`book_data` 符合 §3.2/§4.5 |
| F4 | 全书处理完成 | `books.book_status='success'`、`hub_videos.status='done'`；`chapters_data[].mp3Url` 全部等于对应 `audio_url`；`total_chapters` 正确 |
| F5 | 只下音频 | Worker 临时目录只有音频文件（无 `.mp4`/视频流）；ffprobe 仅音频流；管理端与 Hub 磁盘无音频文件；DB 无 `bytea` |
| F6 | 切片（构造 >45MB/超 90min 样本） | 自动生成 `seg_no=2..k` 章节行（`chapter_id=(page-1)*1000+seg`），每段 ≤ 阈值且双传成功；`hub_parts.chapter_count=k` |
| F7 | 筛选与统计 | 按频道/状态/来源/关键词筛选正确；统计数与 SQL 手算一致；CSV 导出字段齐全 |
| F8 | 审计 | 添加频道、提交视频、重试、取消、Worker 注册/禁用、同步均在 `hub_audit_logs` 可查 |
| F9 | 批量管理 | 批量重试 10 条死信全部回到 `queued`；批量软删不影响其他书；批量重排不产生重复活跃 job |
| F10 | 阶段三同步 | 当前项目书籍列表出现 bili 书（分类 `B站有声书`、标签 `bilibili`、`source='bilibili'`）；详情/章节统计正确；回收站/还原正常；现有分类筛选与统计包含新分类 |
| F11 | 现有 pipeline 缓存命中 | 对同步后的样例书调 `hf_audio.probe_hf_audio(book_id, chapter_id)` 返回 ok；`fetch_tg_cache_map` 按 `audio_url` 命中 `telegram_file_id`；试跑时日志出现「HF缓存 命中」且跳过 DeepFilter |

### 13.2 非功能验收

| # | 检查项 | 验收方法 |
| --- | --- | --- |
| N1 | 并发认领无重复 | 2 个 Worker 并发 claim 同一队列 200 次：同一 job 从未被同时租给两人；`hub_job_logs` 无交叉 worker |
| N2 | 幂等 | 重复提交链接、重复扫描、重复 report（同 attempt 两次）、重复 `sync` 运行：无重复书/章/消息（TG 重复消息数为 0，或在 job 日志中有记录且 ≤ 1 条并附说明） |
| N3 | 中断续跑 | Worker 在处理到 `upload_tg` 前被强杀：租约过期后另一 Worker 接手，HF 侧不重传（HEAD 命中），完成整章；`attempt` 递增；结果正确 |
| N4 | Colab 会话级恢复 | 2 个 Colab 会话各 `slots=2` 跑 20 章积压：中途关闭 1 个会话，剩余任务在 ≤ 5min 内被另一会话接管并全部完成 |
| N5 | 故障注入 | 断网 60s、Mock TG 429、Mock HF 409：均按 §7.1 进入 `retryable` 退避后成功，最终 `done`；错误码与阶段记录正确 |
| N6 | 吞吐 | 2 个 Colab 会话 × 2 slots，1 小时音频单章平均耗时 ≤ 15min；单会话每小时 ≥ 6 章；记录到 §15 基线 |
| N7 | 安全 | 无 Token 的 Worker 请求 401；禁用 Worker 后其旧 Token 立即 401；管理接口无 session 401；Hub 5432 公网不可达；日志无明文 Token/Cookie |
| N8 | 无音频落库 | `SELECT` 全库检查无二进制列；Hub 机器 `du` 无音频目录；管理端无音频下载路由 |
| N9 | 数据一致性 | 同步后 `books.total_chapters` = 章节行数；`ch_uploaded` = 章节数；`hub_videos.sync_hash` 与当前库内容一致（重跑同步推送 0 条） |
| N10 | 存量无损 | 迁移 008 前后当前项目书数/章节数/抽查记录完全一致；现有任务与定时任务无报错 |

### 13.3 阶段门禁（Exit Gate）

- 阶段一：F1~F5、F8、N1、N2、N3、N8 全绿 + `pytest` 全绿（含并发认领、租约回收、聚合、切片的单测）。
- 阶段二：生成物在真实 Colab 上跑通 F6；N4、N5、N6 达标；无人工介入连续运行 ≥ 2 小时。
- 阶段三：F10、F11、N9、N10 全绿；线上连续观察 48 小时无回归（现有列表/详情/统计/回收站/pipeline 日志无新增异常）。

---

## 14. 实施阶段与交付物

### 阶段一：本地测试（不影响当前项目；预计 3~4 人日）

**目标**：Hub 全链路 + `hub_worker` 在本机跑通，验证数据模型、状态机、幂等、续跑。

**交付物**

| 路径（新仓库 `bili_audio_hub/`） | 内容 |
| --- | --- |
| `hub/` | FastAPI 应用：admin 页面（频道/视频/任务/Worker/统计/审计/设置）、`/api/hub/*`、`/api/worker/*`、`services/bili_scan.py`（WBI 翻页全量）、`services/probe.py`、`services/scheduler.py`（扫描/看门狗/聚合）、`services/sync.py`（阶段三） |
| `hub_worker/` | `client.py`（注册/心跳/claim/report/重试）、`audio.py`（bilix→playurl→yt-dlp 下载、ffprobe、df、mp3、切片）、`tg.py`（BotPool）、`hf.py`（upload_file + HEAD 校验）、`runner.py`（线程槽循环） |
| `migrations/001_init.sql` | §4.2 |
| `docker-compose.yml`（dev） | `postgres:16` + `hub`（热重载） |
| `tests/` | `test_scan_pagination.py`（fixtures 模拟翻页）、`test_dedup.py`、`test_claim_concurrency.py`（真实 PG）、`test_lease_watchdog.py`、`test_report_fencing.py`、`test_book_aggregate.py`、`test_split.py`、`test_worker_audio.py`（小音频样本）、`test_sync_sql.py`（针对当前项目结构副本） |
| `docs/RUNBOOK.md` | 部署、故障处理、Token 轮换、回滚 |

**本地测试步骤**

1. `docker compose up -d` → 自动迁移 → 设置页填 B 站 Cookie（测试账号）、TG 测试群 + 2 个测试 Bot、HF 写 Token（直接写生产仓库 `audio/bili_*` 命名空间，键唯一不影响存量）。
2. 添加频道 `3546891172186632` → 扫描 → 核对全量列表数量与 B 站页面一致；再扫一次确认新增 0。
3. 提交 `BV1PdEY6SENA` → 本机运行 `python -m hub_worker --hub http://localhost:8000 --slots 2 --local`（`--local` 仅阶段一可用，从 `.env` 读 TG/HF 配置，避免本地反复走 config 下发）→ 观察各章 `pending→processing→done`。
4. 验收脚本 `scripts/accept_phase1.sh`：对完成章节逐个 `curl -I` HF resolve、`getFile` TG、比对 sha256；统计 `books.book_status='success'` 数。
5. 破坏性测试：处理中 `kill -9` worker → 等租约过期 → 重启 worker → 续跑完成且 HF 不重传；并发 2 worker 抢队列；重复 report。
6. `pytest -q` 全绿；检查 Hub 磁盘/库内无音频。

**门禁**：§13.3 阶段一全部通过。

---

### 阶段二：生成 Colab 脚本并测试（预计 2~3 人日）

**目标**：真实 Colab 环境下多实例并行，验证网络（B 站/ TG/ HF）、df 性能、代理、断线恢复、吞吐。

**交付物**

- `scripts/gen_colab.py`：读取 `hub_worker` 版本号生成 `colab/hub_worker_colab.ipynb`（5 单元格，§11.2）；生成后 `--dry-run` 校验不含明文密钥。
- `hub_worker` 打包：GitHub Release 附 `hub_worker-<ver>-py3-none-any.whl`（或 Hub `/static/dist/` 托管），Colab 安装固定版本，避免上游漂移。
- `docs/COLAB_GUIDE.md`：如何开多个 Colab 会话（不同 Google 账号/运行时）、如何填 `HUB_URL` 与 Colab Secrets、`SLOTS` 建议值、代理配置（`PROXY_LIST_URL` 复用现有上传代理池或 B 站专用出口）、如何查看 Hub 上的 Worker 在线状态。

**测试步骤**

1. 在 Hub 准备积压：扫描 1~2 个真实有声书频道（或手动批量导入 10~20 个多 P 视频），得到 ≥ 20 个待处理章节。
2. Colab 会话 A：按 `COLAB_GUIDE` 运行生成的 ipynb（`SLOTS=2`）→ Hub Worker 页出现 `colab-xxxxxxxx online`，任务被认领、完成。
3. 同时开会话 B（另一 Google 账号/运行时，同 `BOOTSTRAP_KEY`）→ 验证两 Worker 并行、无重复认领、无重复 TG 消息。
4. 中断恢复：会话 A 处理到一半时 `Runtime → Restart runtime` 或直接关标签；确认租约过期后由会话 B 接管；再关 B 开 C，直到积压清空。
5. 异常样本：一个超长 P（触发切片）、一个已删/私密视频（`BILI_PRIVILEGE`/`VIDEO_NOT_FOUND`）、一次错误 HF Token（`HF_AUTH` 告警）。
6. 记录吞吐：每章耗时分布（下载/DF/上传）、错误码分布、Bot 429 次数；据此确定生产 `SLOTS` 与并发会话数。
7. 核对测试群消息数 = 成功章节数（或偏差有日志解释）；HF 对象逐个 HEAD 通过。

**门禁**：§13.3 阶段二全部通过，并产出《Colab 运行基线报告》（写入 `docs/`，含实测吞吐与建议配置）。

---

### 阶段三：同步数据到当前项目使用（预计 1~2 人日 + 48h 观察）

**前置**：当前项目代码冻结窗口（避免与迁移并发发布冲突）；确认当前项目线上库连接串与部署机（`202.93.4.34`）。

**步骤**

1. **备份**：当前项目库 `pg_dump`（books、audiobook_chapters 至少）并记录迁移前 `COUNT(*)`。
2. **迁移**：将 `migrations/008_bilibili_hub_sync.sql` 放入当前项目 `migrations/`，按现有执行器（`backend/migrations.py`）应用；核对 `schema_migrations` 新增 008；存量书数/章节数不变。
3. **受限角色**：DBA 创建 `bili_sync`，授权与 `pg_hba` 白名单；在 Hub 设置 `CURRENT_APP_DSN`（`bili_sync` 连接串，`SYNC_ENABLED=true`）。
4. **干跑**：`hub-sync --dry-run` 核对将推送书数与当前库已有 `bili_` 书冲突数。
5. **正式同步**：`hub-sync --batch 50`；核对 `hub_sync_log` 全部 `push`（无 `error`）；抽 3 本书核对字段/章节/状态。
6. **当前项目验收**：登录现有管理端 → 书籍列表按分类 `B站有声书` 筛选可见；详情章节统计正确；回收站/还原/批量删除正常；分类统计出现新分类；搜索书名可命中。
7. **消费验证**：对 1 本样例书走现有 pipeline 的 HF 缓存路径（`probe_hf_audio` + 一次实际任务/单章抓取），确认日志「HF缓存 命中」、跳过下载与 DF；若平台需要发布到 YouTube，则按现有流程另行验证。
8. **收尾**：可选最小 UI 改动（`source` 筛选/徽标）作为独立小 PR 上线；开启定时增量同步（600s）；观察 48 小时；写运行报告与运维手册。

**回滚**：`SYNC_ENABLED=false` → 当前项目 `UPDATE books SET deleted_at=now() WHERE source='bilibili'`（可还原）；Hub 侧数据保留，可修复后再推。

**门禁**：§13.3 阶段三全部通过。

---

## 15. 风险与待确认决策

### 15.1 风险与对策

| 风险 | 影响 | 对策 |
| --- | --- | --- |
| B 站 WBI 接口风控（-352/-412，需登录 Cookie） | 频道列表拿不到 / 新视频漏抓 | 管理员在 Hub 配置有效 Cookie；页间限速 + 抖动；`blocked` 告警；保留 `scan_channel` Worker 兜底通道；必要时换出口 |
| Colab 运行时被回收（数小时限制、掉线） | 任务中断 | pull + 租约 + 指针续跑；任务粒度=单章（≤15min）；建议多账号轮换 |
| TG `sendAudio` 50MB 上限 / 429 限流 | 上传失败或慢 | 64k 单声道 mp3 + 45MB 阈值自动切片；BotPool 14 Bot 轮换 + `retry_after` 冷却 |
| HF 大文件并发提交冲突（409/LFS 锁） | 上传失败 | 409 先 HEAD 复查；HF 先行、可无限幂等重试；必要时 Worker 侧上传串行（每会话单 HF 并发） |
| 一本书章节多（长视频多 P）导致事务/聚合频繁 | 写放大 | 聚合 SQL 走 `(book_id)` 索引；单章单事务；书级统计仅 book 维度 |
| `books` 数量膨胀（每视频一本书） | 管理端列表变慢 | 现有分页/索引；Hub 端按频道/状态筛选；`idx_books_source_created` |
| Hub 单点故障 | Worker 空转、任务暂停 | 元数据每日备份；Hub 恢复后任务续跑；当前项目完全不受影响 |
| Cookie/Token 泄露到 Colab 日志或 ipynb | 安全事件 | ipynb 不含密钥；日志脱敏；Worker Token 短期可吊销；HF/TG 配置下发带审计 |
| 两库数据漂移（当前项目人工编辑/删除） | 不一致 | 同步单向；尊重 `deleted_at`；`sync_hash` 重推只覆盖 Hub 权威字段；人工改名保留？→ 默认覆盖 `book_name`，如需保留可在当前项目侧改名后 Hub 侧同改（或后续加 `manual_override` 列） |
| 内容版权/搬运风险 | 合规 | 仅用于已获授权频道；凭据与数据自行负责；不对外分发账号 |

### 15.2 待确认决策点（未回复按默认执行）

| # | 决策点 | 默认 |
| --- | --- | --- |
| 1 | 书粒度：每 BV 一本（默认） vs 每 P 一本 | **每 BV 一本**，分 P 为章（切片再加章） |
| 2 | 频道抓取范围：全量（`max_videos=0`） vs 上限 | **全量**；单频道可单独设上限 |
| 3 | 频道是否按标题关键词过滤（如仅含「有声书」） | **默认不过滤**，提供 `title_include` 可配 |
| 4 | 超限切片策略 | **自动**（>45MB 或 >5400s 按 3600s 固定边界切） |
| 5 | 阶段一/二 TG 目标群 | **测试群**（避免污染生产群）；HF 直写生产仓库的 `audio/bili_*` 命名空间 |
| 6 | Worker 凭证交付：Hub 下发（默认） vs Colab Secrets 手填 | **Hub 下发**（便于轮换与吊销） |
| 7 | Hub 机器与域名 | **新 VPS + 新域名**；无域名时 Cloudflare Tunnel |
| 8 | 阶段三同步通道：Hub 直连当前库（默认） vs 当前项目主机拉取 | **Hub 直连受限角色**；网络不通时切拉取模式 |
| 9 | 同步范围：仅 `success` 书（默认） vs 含 `pending/partial` | **仅 `success`** |
| 10 | 是否需要最小 UI 改动（`source` 徽标/筛选） | 默认**做**（小 PR，可与同步同窗口） |

---

## 附录 A：错误码速查

| 分类 | 错误码 |
| --- | --- |
| 扫描/探测 | `BILI_RISK`、`BILI_NET`、`BILI_5XX`、`VIDEO_NOT_FOUND`、`VIDEO_PRIVILEGE` |
| 下载/校验 | `DL_TIMEOUT`、`DL_INCOMPLETE`、`DL_HTTP_5XX`、`DL_PROXY_BAD`、`AUDIO_INVALID`、`BILI_AUTH` |
| 降噪/编码 | `DF_UNAVAILABLE`、`DF_FAILED`、`ENCODE_FAILED`、`SPLIT_FAILED` |
| 上传 | `HF_AUTH`、`HF_5XX`、`HF_TIMEOUT`、`HF_COMMIT_CONFLICT`、`HF_VERIFY_FAILED`、`TG_429`、`TG_TOO_LARGE`、`TG_5XX`、`TG_NET`、`TG_AUTH`、`TG_SEND_FAILED` |
| 执行面 | `LEASE_EXPIRED`、`WORKER_LOST`、`WORKER_DRAIN`、`JOB_TIMEOUT` |
| 同步 | `SYNC_DB_DOWN`、`SYNC_CONFLICT`、`SYNC_SCHEMA_MISMATCH` |

## 附录 B：参考脚本模块映射

| 参考脚本函数/类 | 去向 | 处置 |
| --- | --- | --- |
| `_space_mid`、`_wbi_mixin_key`、`_wbi_sign`、`_get_space_video_list_wbi` | `hub/services/bili_scan.py` | 移植为翻页全量 |
| `_get_video_info`、`download_cover`（仅存 URL，不下载图） | `hub/services/probe.py` | 改造：只存封面 URL |
| `bilix` 下载、`_build_bilix_cmd`、分片传输补丁、`ProxyPool` | `hub_worker/download.py` | 只保留音频路径 |
| `setup_deep_filter`、`extract_audio`、`split_m4a_to_wav`、`_process_wav_file` | `hub_worker/audio.py` | 移植 |
| `upload_video`、`upload_thumbnail`、`ensure_thumbnail`、`merge_videos`、`move_videos_by_duration`、YouTube `authenticate_youtube` | — | 弃用 |
| `_RecordFileLock`、`processed_urls` 文本去重 | — | 弃用（DB 唯一约束 + 队列替代） |
| `BotPool`、`upload_to_telegram_multi_bot` | `hub_worker/tg.py` | 移植（取消写死环境变量） |
| `claim_next_chapter` | `hub/services/claim.py` + `hub_worker/client.py` | 重写为 `hub_jobs` 租约认领 |
| `record_upload`、`check_and_mark_book_complete`、`get_db_stats` | `hub/services/report.py` + 聚合 SQL（§6.2） | 重写（fencing + 单调指针 + 事务聚合） |
| `verify_audio_file`、`download_audio_file`、`convert_to_wav`、`run_deepfilter`、`convert_to_mp3` | `hub_worker/audio.py` | 移植并补指纹/切片 |
| `run_one`、多线程主循环、`reset stuck` | `hub_worker/runner.py` | 改造为线程槽 + 心跳 + 优雅退出（drain） |
