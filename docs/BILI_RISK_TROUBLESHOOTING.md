# B 站风控（BILI_RISK / 412 / -352）排查手册

> 适用：`bili_audio_hub` 阶段一/阶段二（Hub `hub_worker/bili_api.py` + 扫描 `hub/services/scan.py`）。
> 关联文档：`docs/RUNBOOK.md` §6 故障处理、`docs/COLAB_GUIDE.md` §7 排查表。

## 0. 先看结论

1. **频道扫描**：Web 空间接口（`x/space/wbi/arc/search`）被风控时，`BiliClient.list_space_videos()` 会**自动回退**到 App 接口 `app.bilibili.com/x/v2/space/archive/cursor`；扫描日志出现 `回退 App 投稿接口` + `page=N src=app` 且返回 `success` 即属正常，**无需处理**。
2. **`error_code=BILI_RISK`** 仅表示「Web 与 App 两条路径都失败、且最后错误码命中风控码（-352/-412/-403/403）」。按 §3 顺序排查。
3. **Worker 下载阶段**没有 `BILI_RISK` 这个词，对应的是任务 `error_stage=download` 且 `error_code` 为 `-352` / `-1`（HTTP 412 非 JSON）/`DL_FAILED`（可重试，退避后重新入队，`max_attempts=4` 次耗尽转 `dead`）；`BILI_PRIVILEGE`（-10403/87007/87008，付费/充电/权限）、`NO_AUDIO_STREAM`、`VIDEO_NOT_FOUND` 为 **fatal**（立即 `dead`，不重试）。

## 1. 错误码与现象对照表

| 入口 | 接口 / 位置 | 现象（HTTP 或业务码） | 落库 / 返回 | 说明 |
| --- | --- | --- | --- | --- |
| Hub 频道扫描 `POST /api/hub/channels/{mid}/scan` | `x/space/wbi/arc/search`（Web WBI） | HTTP 412（HTML 页） | `list_space_videos` 捕获后回退 App；若 App 也失败才会上抛 | 机房/VPS 出口 IP 的典型表现，带 buvid3/4、WBI 签名、Referer 仍是 412 |
| 同上 | 同上 | JSON `code=-352`（风控校验失败，含 `v_voucher`） | 自动重试 4 次（1.5/3/4.5s 退避，每次强制刷新指纹与 mixin key）后回退 App | Web 端无登录态的特征风控 |
| 同上 | 同上 | `code=-412` / `-799` | 重试后回退 App | 同为 Web 风控码 |
| 同上 | App `app.bilibili.com/x/v2/space/archive/cursor` | `code=-400` / 非 JSON | `BiliError(code, msg, "space-app")` 上抛 | 参数/签名问题或 App 侧拒绝 |
| 扫描失败落库 | `hub_scan_runs` / `hub_channels` / `audit_logs` | — | `status='blocked'` + `error_code='BILI_RISK'`（末次错误码 ∈ {-352,-412,-403,403,"-352","-412"}）；否则 `BILI_5XX`（-500/-503/500/502/503）或 `BILI_NET` | 审计事件 `channel_scan_failed`（detail 含 `run_id`、`error_code`）；渠道行 `last_scan_status='blocked'`、`last_scan_error='BILI_RISK: ...'` |
| Hub 视频提交/探测 `POST /api/hub/videos/import` | `x/web-interface/view` | HTTP 412 或 `-352` 等非 0 码 | HTTP 502 `BILI_PROBE_FAILED: <code> <message>`；网络异常 502 `BILI_NET` | `view` 已先取指纹，`_get` 遇 412 强制刷新指纹重试一次；`-352` 不重试，直接 502 |
| 同上 | `view` | `code=62002/62004/-404` | HTTP 404 `VIDEO_NOT_FOUND`；视频行 `status='skipped'`、`skip_reason='VIDEO_NOT_FOUND'` | 视频不存在/不可见，非风控 |
| Worker 下载阶段（`download`） | `x/player/playurl` | HTTP 412（重试一次后仍 412，`_json` 抛 `http code=-1 非 JSON 响应 HTTP 412: ...`） | `JobFailed(retryable, "download", "-1", ...)` → 退避重排，4 次后 `dead` | `playurl_audio` 已先取指纹 |
| 同上 | `playurl` | `code=-352` / `-412` | `JobFailed(retryable, "download", "-352"/"-412", ...)` | 退避后可被其他 Worker（不同出口 IP）领走续跑 |
| 同上 | `playurl` | `code=-10403/87007/87008` | `BILI_PRIVILEGE` → **fatal** → `dead` | 付费/权限限制，重试无意义 |
| 同上 | `playurl` | 无音频流 | `NO_AUDIO_STREAM` → **fatal** | `DASH.audio` 为空 |
| 同上 | 音频流分片下载 | HTTP 非 200/206、大小不符、超时 | `DL_FAILED`（retryable） | 含 backup URL 兜底与单片重试 3 次 |

> 提示：`BILI_NET` 不一定真是网络问题——Web 412（`code=-1`）与 App `-400` 在 `scan.py` 的分类里都会落到 `BILI_NET`。判断时以 `error_message` 里是否出现 `412` / `风控` / `space-app` / `非 JSON 响应` 为准。

## 2. 调用链与已内置的自动处置

`hub_worker/bili_api.py` 的 `BiliClient`（Hub 的扫描/探测与 Worker 下载共用）：

| 环节 | 方法 | 风控表现 | 已内置处理 |
| --- | --- | --- | --- |
| 构造 | `__init__` | 代理污染 | `BILI_PROXY` 为空时强制 `trust_env=False`（不被同进程 TG/HF 代理环境变量污染）；非空时 `apply_proxy_env()` 还会把该代理写入进程环境（`HTTP_PROXY/HTTPS_PROXY` 等） |
| 请求基座 | `_get` | HTTP 412 | 非 `finger/spi` 的请求遇 412：`ensure_fingerprint(force=True)` 后**重试一次** |
| 匿名指纹 | `ensure_fingerprint` | 无 `buvid3/4` 时易 412 | 调 `x/frontend/finger/spi` 取 `b_3/b_4` 写入会话 Cookie（`buvid3/buvid4/b_nut`） |
| WBI 密钥 | `mixin_key` | `-352`（缺签名/密钥） | `x/web-interface/nav` 取 `wbi_img`，按 `WBI_MIXIN_TAB` 混排缓存 1 小时；`view()`、`playurl_audio()`、`mixin_key()` 前都会先 `ensure_fingerprint()` |
| Web 投稿页 | `space_video_page` | HTTP 412 / `-352` / `-412` / `-799` | 最多 4 次尝试（退避 1.5s×1/2/3，每次强制刷新指纹+WBI 密钥）；非风控码立即抛出 |
| 投稿全量 | `list_space_videos` | Web 接口任意失败 | 捕获后**回退 App 接口** `_list_space_app()` |
| App 投稿 | `space_archive_cursor_page` / `_list_space_app` | — | appkey `1d8b6e7d45233436` + `md5(urlencode(sorted(params+appkey+ts)) + secret)` 签名；`ps` 上限 20；**游标 = 上一页最后一条的 `aid`（item.`param`），不是 `cursor`/`next_cursor`/`pn`**（后三者会被忽略并重复返回第一页）；字段映射：`duration` 毫秒→秒、`ctime`→`pubdate`、`cover` http→https、`param`→`aid` |
| 视频详情 | `view` | `-352` 等 | 先取指纹；非 0 码直接抛 `BiliError`（扫描/探测层转 `BILI_PROBE_FAILED`） |
| 音频流 | `playurl_audio` | `-10403/87007/87008` | 映射为 `BILI_PRIVILEGE`（fatal）；先取指纹 |
| 音频下载 | `download_audio` | 分片失败 | Range 分片 + 4 路并发 + 单片重试 3 次 + `backupUrl` 兜底 |

## 3. 排查步骤（按顺序，先看日志再动手）

### Step 0 看扫描日志，确认自动回退是否生效

扫描返回体（或 `hub_scan_runs` 对应记录的 detail / 管理台「频道」页最近扫描）里的 `logs`：

```text
scan mid=3546891172186632 web 空间接口失败(BiliError: http code=-1 非 JSON 响应 HTTP 412: '<!DOCTYPE html>...')，回退 App 投稿接口
scan mid=3546891172186632 page=1 src=app got=20 total=50 collected=20
scan mid=3546891172186632 page=2 src=app got=19 total=50 collected=39
scan mid=3546891172186632 page=3 src=app got=11 total=50 collected=50
```

- 出现 `回退 App 投稿接口` + `src=app` 且最终 `status=success` → **正常，无需任何操作**（2027-01-01 线上 VPS 即此情况）。
- 最终 `status=blocked` / `failed` → 记下 `error_code` 与 `error_message`，继续 Step 1。

### Step 1 在 Hub 机器上逐接口定位（区分「哪个接口被风控」）

```bash
# 在 VPS 上进入 Hub 容器执行（模块路径用 /app）
docker exec -e PYTHONPATH=/app bili_hub_api python - <<'PY'
from hub_worker.bili_api import BiliClient, BiliError
c = BiliClient()                     # 与 Hub 扫描相同的 proxy="" / cookie=""
mid = "3546891172186632"
for name, fn in [
    ("spi",   lambda: c.ensure_fingerprint(force=True) or "ok"),
    ("nav",   lambda: c.mixin_key(force=True)),
    ("view",  lambda: c.view("BV1jRpK6gEYG").get("title")),
    ("web_space", lambda: len(c.space_video_page(mid, pn=1, ps=50)["vlist"])),
    ("app_cursor", lambda: (c.space_archive_cursor_page(mid, ps=20)["total"])),
    ("list_all", lambda: c.list_space_videos(mid, max_count=5, delay=(0, 0))["total"]),
]:
    try:
        print(f"{name:10s} OK   {fn()}")
    except BiliError as e:
        print(f"{name:10s} FAIL code={e.code} stage={e.stage} msg={str(e.message)[:120]}")
    except Exception as e:
        print(f"{name:10s} ERR  {type(e).__name__}: {str(e)[:120]}")
PY
```

判读：

| 结果 | 含义 | 处理 |
| --- | --- | --- |
| `spi`/`nav`/`view` OK，`web_space` FAIL(412/-352)，`app_cursor` OK | 该出口 IP 被 Web 空间接口风控，App 接口可用 | 正常（自动回退）；如想恢复 Web 链路见 Step 3-B/C |
| `web_space` 与 `app_cursor` 都 FAIL | IP 级整体风控或出口异常 | Step 3-B（Cookie）/3-C（代理）/3-E（降速） |
| `spi`/`nav` 也 FAIL | 网络/DNS/出口不通（非风控） | 检查容器出网、`BILI_PROXY` 配置；`curl -sI https://api.bilibili.com/x/frontend/finger/spi` |
| `list_all` OK | 回退链路完整可用 | 无需处理 |

### Step 2 对照本机（判断是不是出口 IP 问题）

同一接口在本机（家宽/公司网）直连可用、在 Hub 机器不可用 → 出口 IP 策略问题（机房 IP 常见），走 Step 3 的 B/C/D。本机也不可用 → 接口变更或需要登录态，优先 Step 3-B/Cookie + 检查 `bili_api.py` 是否要跟进 App 版本参数。

### Step 3 处置阶梯（从轻到重）

| 选项 | 操作位置 | 操作 | 生效方式 |
| --- | --- | --- | --- |
| A. 依赖自动回退 | — | 什么都不做，看 `src=app` 日志确认 | 即时（已内置） |
| B. 加 Cookie | 管理台「配置中心 → 扫描与 B 站访问 → `BILI_COOKIE`」；Worker 侧见 §4 | 填测试账号浏览器 Cookie 字符串（`SESSDATA=...; buvid3=...`），保存后重扫；清空用 `-` | Hub 进程**立即生效**（热更新 `settings.BILI_COOKIE`，扫描/探测下一次请求即带上）；配置中心里 secret 只显示「已设置/未设置」，审计只记键名不记值 |
| C. 换出口代理 | 同上 `BILI_PROXY`；Worker 侧见 §4 | 填可用 SOCKS5/HTTP 代理，如 `socks5h://IP:端口`（**不要**复用已被 B 站风控的 VPS 出口）；默认留空=直连 | Hub 进程立即生效；注意设置后 `BiliClient` 会把该代理同时写入进程环境（`HTTP_PROXY/HTTPS_PROXY` 等），影响该进程内后续出站请求，排查完建议清空（`-`） |
| D. 降速减页 | 配置中心 `SCAN_PAGE_SIZE`（默认 50）/`SCAN_PAGE_DELAY_MIN/MAX`（默认 1.2~2.6s）/`SCAN_MAX_PAGES`（默认 200） | 调小页大小/调大间隔/限制页数 | 立即生效 |
| E. 换 Hub 部署出口 | 基础设施 | 换非机房/家宽出口，或把扫描侧放到可用的 Worker 机器上执行 | 需重新部署 |
| F. 失败后重扫 | 管理台「频道」页「扫描」按钮，或 `POST /api/hub/channels/{mid}/scan` | 同一频道扫描有进程内互斥锁（并发触发返回 409 `SCAN_IN_PROGRESS`），上一次结束后再重试即可 | 即时 |

### Step 4 Worker 侧（下载阶段被风控）

Worker 的 B 站配置**不从 Hub `/api/worker/config` 下发**，只读 Worker 自己进程的环境变量：

- 本地/`--local` Worker：`.env.local` 的 `BILI_PROXY` / `BILI_COOKIE`（`hub_worker/__main__.py` → `env.load_env_file()`）。
- Colab Worker：笔记本第 ② 单元的 `BILI_PROXY` / `BILI_COOKIE`（`start_worker()` 以环境变量传给子进程），改完运行第 ⑤ 单元「更新代码并重启」。

Worker 端排查：

```bash
# 看任务日志与错误码（管理台「任务队列」→ 任务日志，或 API）
curl -s "http://117.55.234.219:8000/api/hub/jobs?status=dead" -H "X-Admin-Key: $K"
curl -s "http://117.55.234.219:8000/api/hub/jobs/<job_id>/logs" -H "X-Admin-Key: $K"
```

| 任务错误 | 分类 | 后续 |
| --- | --- | --- |
| `download / -352`、`-412`、`-1`、`DL_FAILED` | retryable | 自动退避重排（`next_run_at`），换出口的其他 Worker 可领走；`attempt >= max_attempts(4)` 后转 `dead` |
| `download / BILI_PRIVILEGE`、`NO_AUDIO_STREAM`、`VIDEO_NOT_FOUND` | fatal | 立即 `dead`，需人工确认视频权限/是否已删 |
| `dead` 任务想再试 | — | 管理台「任务队列」→「重试」（`POST /api/hub/jobs/{id}/retry`）或「视频书籍」→ 一键重排 |

## 4. 配置项速查

| 配置键 | 默认 | 作用域 | 读取方 | 生效方式 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `BILI_COOKIE` | 空 | 配置中心标 `worker`（Hub 侧同样读 `settings.BILI_COOKIE`） | `hub/services/scan.py`、`probe.py`；Worker 读自身环境变量 | Hub：保存即热更新；Worker：重启/重新拉配置（Colab 跑 ⑤） | secret，只显示已设置/未设置；填 `-` 清空 |
| `BILI_PROXY` | 空（直连） | 同上 | 同上 | 同上 | 默认留空；经 VPS 出口易 412；设置后会写进程代理环境变量 |
| `SCAN_PAGE_SIZE` | 50 | hub | `scan.py` | 立即 | Web 接口每页条数（App 回退固定 20） |
| `SCAN_MAX_PAGES` | 200 | hub | `scan.py` | 立即 | 翻页保护上限 |
| `SCAN_PAGE_DELAY_MIN/MAX` | 1.2 / 2.6 | hub | `scan.py` | 立即 | 翻页间隔随机区间（秒） |
| `MAX_ATTEMPTS` | 4 | hub | `jobs.py` | 立即 | 可重试失败的最大尝试次数 |

## 5. 已知限制与注意事项

1. **App 回退接口**：`ps` 实际上限 20（传 50 也只给 20）；分页必须传 `aid=<上一页最后一条 param>`，传 `cursor`/`next_cursor`/`pn` 都会重复返回第一页；`duration` 是**毫秒**、`ctime` 为投稿时间戳、`cover` 常为 `http://`（已转 https）；无 `desc` 字段（`description` 入库为空）；`app.biliapi.com` 裸请求（无 appkey 签名）返回 `-400`，必须签名。
2. **Web 空间接口 412 是 IP 级**：实测 2027-01-01 VPS `117.55.234.219` 带 `buvid3/4`、WBI 签名、`Referer`/`Origin` 仍 412，但同 IP 的 `spi`/`nav`/`view`/`playurl` 均 200；VPS 自带 IPv6 出口（xray 20003~20005）访问 B 站 SSL 失败；`45.13.214.22:20001` IPv6 出口偶发可用但会 `-352`，不可靠。
3. **Worker 的 BILI_* 不走 `/api/worker/config`**：在管理台「配置中心」改 `BILI_COOKIE`/`BILI_PROXY` 只会影响 Hub 的扫描/探测；Worker 需在自身环境（Colab ② 或 `.env.local`）设置后重启。
4. **`BILI_PROXY` 的副作用**：非空时 `apply_proxy_env()` 会把代理写入 Worker/Hub 进程的 `HTTP_PROXY/HTTPS_PROXY/ALL_PROXY`（同时合并 `NO_PROXY=127.0.0.1,localhost,::1`），同进程内 TG/HF 的 `requests` 会话若 `trust_env=True` 会跟着走该代理；排查 B 站问题后如不需要请清空。
5. **敏感信息**：`BILI_COOKIE` 等同账号凭证，仅写服务器/Worker 环境，不要写进仓库、笔记本、计划文档或工单；日志已对 Bot Token 脱敏，Cookie 不打印。
6. **接口可能变化**：App 接口的 appkey/secret/`build` 版本号与字段随客户端版本演进；若 App 回退持续 `-400` 或字段缺失，先升级 `hub_worker/bili_api.py` 中的 `APP_KEY/APP_SECRET/build` 并重跑单测。

## 6. 验证与回归

```bash
# 单测（不访问真实网络）
pytest tests/test_bili_api_retry.py tests/test_bili_api_app_fallback.py tests/test_scan_pagination.py -q
# 预期：2 + 4 + 8 = 14 passed
```

- `tests/test_bili_api_retry.py`：`view` 前先取指纹；`_get` 遇 412 强制刷新指纹重试一次。
- `tests/test_bili_api_app_fallback.py`：App item 字段映射、App 签名与 `aid` 游标、Web 412 → App 回退翻页、Web 正常时不走 App。
- `tests/test_scan_pagination.py`：扫描翻页/去重/`max_count`，以及 `-352` → `status=blocked`、`error_code=BILI_RISK`、`hub_scan_runs.status='blocked'`、`hub_channels.last_scan_error` 含 `BILI_RISK`。

线上验收（管理台或 curl，`K=$HUB_ADMIN_KEY`）：

```bash
curl -s -X POST http://117.55.234.219:8000/api/hub/channels \
  -H "X-Admin-Key: $K" -H 'Content-Type: application/json' \
  -d '{"urls":["https://space.bilibili.com/3546891172186632"]}'
curl -s -X POST http://117.55.234.219:8000/api/hub/channels/3546891172186632/scan -H "X-Admin-Key: $K"
# 预期：{"status":"success","channel_total":50,"pages_fetched":3,"videos_seen":50,...}
# logs 首行含「回退 App 投稿接口」，随后 page=1/2/3 src=app got=20/19/11
```

## 7. 历史案例

| 日期 | 环境 | 现象 | 根因 | 处置 |
| --- | --- | --- | --- | --- |
| 2027-01-01 | VPS `117.55.234.219`（Ubuntu 24.04，机房出口） | `view`/`playurl` 返回 412 HTML | 请求前未取匿名指纹 | `view()`/`playurl_audio()` 先 `ensure_fingerprint()`，`_get` 遇 412 强制刷新指纹重试一次（提交 `6b29305`） |
| 2027-01-01 | 同上 | `x/space/wbi/arc/search` 带指纹+WBI 签名+Referer 仍恒 412；旧 `x/space/arc/search`、`www.bilibili.com` 同样 412 | 该机房 IP 被空间 Web 接口 IP 级风控 | `list_space_videos()` 自动回退 App 接口（appkey 签名 + `aid` 游标），线上扫通 50 条（提交 `9212f9b`）；`docs/RUNBOOK.md` §6 新增对应故障行 |

## 8. 维护说明

- 本文档随 `hub_worker/bili_api.py`、`hub/services/scan.py` 的错误分类一起维护；改错误码映射或新增回退路径时请同步更新 §1、§2、§5。
- 相关提交：`6b29305`（412 指纹兼容）、`9212f9b`（App 投稿接口回退）。
