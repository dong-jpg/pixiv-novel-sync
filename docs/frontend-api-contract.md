# Frontend API Contract

更新：2026-11-26。本页维护当前分支的接口契约；代码验证与生产启用边界见 [项目现状](STATUS.md)。

本文档记录 Library OS 前端当前依赖的后端接口。后端重构时应优先保持路径、方法和主要字段兼容；如需调整，请在对接时同步更新前端适配层。

> AI 写作相关端点（创作项目 / 章节 / 草稿 / 文档 / 蒸馏档案 / Prompt 模板 / chat / 写作类 SSE stream / 成人润色）随 AI 写作模块移到 `ai-writing` 分支维护，main 分支契约不再记载。当前实现保留 AI 基础设施与手动作品分析，并增加基于明确阅读评价的 AI 偏好画像、全库 / 新同步分析和推荐反馈消费。旧 AI job continue 仍不支持，不等于新的作品级恢复。分支实现、验收与部署分别见 [项目现状](STATUS.md)。

## 通用约定

- 页面由 Flask/Jinja 渲染，业务页面使用随安装包提供的 Vue 3 增强交互，访客首页和登录表单不需要 JavaScript。
- 导航仍使用服务端路由和普通 `<a>` 跳转，不是 SPA router。
- 远端封面通过 `GET /proxy/image?url=...` 代理加载；归档正文插图使用下述授权本地资源接口。
- Core dashboard 接口存在 raw JSON 与 envelope 混用。
- AI 与偏好推荐接口主要使用 `{ ok: true, data: ... }` 与 `{ ok: false, error: string }`。

## 页面路由

| Route | Template | 说明 |
| --- | --- | --- |
| `/` | `library_entry.html` 或 redirect/dashboard | 未登录显示静态访客入口；已登录进入控制台 |
| `/token-login` | `token_login.html` | Token / OAuth 授权 |
| `/dashboard` | `library_entry.html` / `dashboard.html` | 未登录显示静态访客入口；已登录显示控制台 |
| `/dashboard/follows` | `dashboard_follows.html` | 作者列表 |
| `/dashboard/novels` | `dashboard_novels.html` | 小说库 / 追更系列 / 拯救成功列表 |
| `/dashboard/novels/<novel_id>` | `dashboard_novel_detail.html` | 小说详情 / 阅读页 |
| `/dashboard/series/<series_id>` | `dashboard_series_detail.html` | 系列详情 |
| `/dashboard/users/<user_id>` | `dashboard_user_detail.html` | 作者详情 |
| `/dashboard/pending-deletions` | `dashboard_pending_deletions.html` | 待确认删除 |
| `/dashboard/logs` | `dashboard_logs.html` | 任务日志 |
| `/dashboard/settings` | 302 → `/dashboard/settings/sync` | 旧书签与旧 `#hash` 链接的落点 |
| `/dashboard/settings/sync` | `dashboard_settings_sync.html` | 同步与调度 |
| `/dashboard/settings/models` | `dashboard_settings_models.html` | 模型与 Provider |
| `/dashboard/settings/agents` | `dashboard_settings_agents.html` | Agent 绑定 |
| `/dashboard/settings/system` | `dashboard_settings_system.html` | 系统维护 |
| `/dashboard/preferences` | `dashboard_preferences.html` | 默认偏好画像与推荐；`view=work-analysis` 为独立作品分析，`view=learning` 为偏好学习 |

## 认证与健康检查 APIs

### GET/POST /api/auth/login

Used by: 浏览器登录流程（配置 `DASHBOARD_TOKEN` 时）。

- 未登录的 `GET/HEAD /`、`GET/HEAD /dashboard` 直接返回不含私人信息的访客首页，不先跳转登录，也不请求业务 API。设置、私人书库及其 API 仍要求登录；`/api/rescue/v1/` 保持独立救援 Token 认证。
- `GET`：返回独立 `login.html`，不加载受保护的公共框架或业务 API；未配置 `DASHBOARD_TOKEN` 时仍重定向到 `/`。
- `POST`：表单编码 `application/x-www-form-urlencoded`。`token` 为访问密码；只有 `remember_device=1` 才启用记住设备，默认不勾选；`next` 为经校验的站内返回路径。
- 未勾选：浏览器会话 Cookie，服务端最长 **7天**。勾选：Cookie 与服务端记录均固定 **30天**，普通访问和 CSRF 刷新不延长期限。浏览器的“恢复上次会话”可能保留会话 Cookie，但不能突破服务端期限。
- 成功时旋转随机标识并撤销本浏览器旧记录，302 返回安全的 `next`（默认 `/`）。拒绝外域、协议相对地址、反斜杠、控制字符及登录自循环。页面认证重定向保留路径和查询参数。
- 密码错误 `401`、限流 `429`、认证存储故障 `503` 均返回同一登录页内的错误提示，绝不回显密码。限流仍为同一客户端5分钟内5次失败，`429` 带 `Retry-After`。
- `web_auth_sessions` 只存随机标识 SHA-256、以 Flask secret 为密钥的口令版本 HMAC、创建/到期时间和持久标记；不存密码或原始随机标识。Cookie 使用签名、HttpOnly、SameSite=Lax；HTTPS 部署需 `PIXIV_COOKIE_SECURE=1` 或既有可信 HTTPS 代理配置。
- 生效访问密码改变后旧会话失效；稳定的 Flask secret/数据库允许未过期会话跨服务重启使用。旧版无服务端记录的 Cookie 需要重新登录一次。
- 认证存储不可用时受保护请求返回 `503` 并保留 Cookie 供恢复后重试，不能降级为放行、密码错误或成功退出。无口令的本机边界、CSRF、独立救援 Bearer 认证和 Referrer-Policy 保持不变。

### POST /api/auth/logout

桌面侧栏或手机「更多 → 退出登录」调用，仍需 CSRF。先撤销当前服务端会话记录，再清除 Cookie；旧 Cookie 无法重放，其他设备不受影响。仅 HTTP 成功且返回以下确认时，前端才跳转登录页；存储故障 `503` 必须保持当前页并显示可重试错误。

```json
{ "ok": true }
```

### GET /api/csrf-token

Used by: 所有需要携带 `X-CSRF-Token` 的写请求前端封装。响应：

```json
{ "csrf_token": "..." }
```

### GET /api/health

服务健康检查，无需认证前提以外的特殊参数。响应字段：

```json
{
  "status": "ok",
  "version": "x.y.z"
}
```

探活只回答进程是否在，不打开数据库，也不统计正在跑的任务。

## Shared shell APIs

### GET /api/dashboard/shell-data

Used by: `app-sidebar-nav`。

Response fields:

```json
{
  "pending_count": 3
}
```

### GET /api/dashboard/status

Used by: sidebar footer, dashboard home。

Expected fields:

```json
{
  "current_user": { "user_id": 123, "name": "作者名", "avatar_url": "https://..." },
  "stats": { "novels_count": 100, "users_count": 20, "series_count": 8, "pending_count": 1, "feed_pending": 5 },
  "latest_job": { "job_id": "...", "status": "running", "message": "...", "progress": {} },
  "series_sync_limit": 50
}
```

`users_count` 为当前账号公开/私密关注快照的去重人数；快照尚未齐全时为 `null`，页面显示“待同步”。`series_count` 为本地 `is_subscribed=1` 的系列数，不是全部系列元数据，也不保证都是当前远端可用系列。`feed_pending` 为当前账号已发现、尚未完成归档的新作数量；正常配额结束不代表积压为零。统计导出接口仍保留全库作者及系列总数的原有口径。

### GET /api/dashboard/auto-sync/status

Used by: sidebar footer, dashboard home。

Expected fields:

```json
{
  "running": true,
  "current_task_job_id": null,
  "current_task_name": null,
  "task_intervals": {},
  "task_crons": {},
  "task_last_run": {},
  "task_next_run": {},
  "task_priorities": {},
  "task_preemptible": {},
  "task_preempted_at": {}
}
```

有正在执行的定时任务时额外带 `current_job`（该 job 的状态快照）。

## Dashboard sync APIs

### GET /api/dashboard/auto-sync/budget

Used by: `/dashboard/settings/sync` 的调度表（耗时与每日预算两列）。

Query：`days`（观测窗口，夹到 1–30，默认 3）。

响应以调度任务名为键（与 `auto-sync/status` 同一套键）：

```json
{
  "ok": true,
  "days": 3,
  "timezone": "UTC",
  "day_seconds": 86400,
  "tasks": {
    "bookmarks": {
      "task_type": "bookmark",
      "label": "同步收藏小说",
      "enabled": true,
      "priority": 1,
      "preemptible": false,
      "cron": "20 0,4,8,12,16,20 * * *",
      "cron_valid": true,
      "interval_hours": 4,
      "schedule_source": "cron",
      "runs_per_day": 6,
      "runs": 12,
      "last_status": "succeeded",
      "last_started_at": "2026-08-28T00:20:00",
      "last_duration_seconds": 312.5,
      "avg_duration_seconds": 298.4,
      "observed_daily_seconds": 1193.6,
      "estimated_daily_seconds": 1875.0
    }
  },
  "total_estimated_daily_seconds": 4200.0,
  "total_duty_ratio": 0.048611
}
```

预算 = 单轮耗时 × 每天触发次数；次数按当前 cron 现算（cron 一改，历史累计时长立刻失真），cron 解析不了时按 `interval_hours` 折算——与调度器静默回落的行为一致，`schedule_source` 标出用的是哪一种。耗时优先取最近一轮实测值，没有终态记录时退回窗口均值。`total_duty_ratio` 是所有启用任务的每日预算除以一天：同步任务全局只有一个执行槽，这个比例就是那个槽的忙碌程度。前端不要用分页的 `/api/dashboard/logs` 自己聚合（20 条一页凑不齐一轮全部任务），也不要自己实现 cron 解析。

### POST /api/dashboard/sync/start

仅 API。页面用按任务类型启动的同步接口，这个全量入口留给脚本和测试。

Start full manual sync. Body may be `{}`.

### POST /api/dashboard/sync/subscribed-series

Body:

```json
{ "limit": 50 }
```

### GET /api/dashboard/sync/status

Query:

- `job_id` optional。

Expected response:

```json
{
  "job": {
    "job_id": "...",
    "status": "queued|running|cancel_requested|succeeded|failed|cancelled",
    "message": "...",
    "elapsed": 12,
    "task_list": ["..."],
    "current_task_index": 0,
    "progress": { "phase": "...", "current": 1, "total": 10, "current_novel": "..." },
    "logs": [{ "time": "...", "level": "info|success|warning|error", "message": "..." }]
  }
}
```

`job` 另含 `stats`、`error`、`started_at`、`finished_at`、`is_auto_sync`、`source`、`job_type`。没有任何任务时返回 `{ "job": null }`。这里是内存中的 `JobStatus`；`partial` 只出现在 `task_logs`（任务日志接口）里。

### POST /api/dashboard/auto-sync/toggle

Body:

```json
{ "enabled": true }
```

### POST /api/dashboard/auto-sync/stop-task

Stops the active auto-sync task. 成功返回 `{ "ok": true, "message": "正在停止当前任务" }`；没有正在执行的定时任务时同样是 HTTP 200，返回 `{ "ok": false, "message": "当前没有正在执行的定时任务" }`（字段是 `message`，不是 `error`）。

### POST /api/dashboard/sync/cancel

Used by: 首页「停止」按钮（手动任务；定时任务走上面的 `stop-task`）。`job_id` 可放在 query 或 JSON body，缺省取最新任务。成功返回 `{ "ok": true, "job_id": "...", "message": "已请求取消" }`；没有可取消的任务 `404`；任务不存在、已结束或正在收尾 `409`。

## Archive APIs

### GET /api/dashboard/follows

仅 API。关注页实际读取 `/api/dashboard/users`。

Used by: 无页面。保留给脚本。

Query params:

- `page`（页大小固定为 10，不接受 `page_size`）。

返回 `db.list_followed_users` 的分页 payload：当前账号的公开与私密关注快照取并集，保留原有排序和条目字段，不包含仅从收藏等来源入库的作者。任一完整快照尚未建立时返回 `409`；已同步且无人关注时返回 `200` 和空列表。

### GET /api/dashboard/novels

Used by: novels list。

Common query params:

- `page`
- `page_size`（默认 10，上限 100）
- `category=all|bookmark|following`（`following` 返回追更系列；救援列表走 `GET /api/dashboard/rescues`）
- `search`
- `sort=updated_desc|bookmarks_desc|views_desc`，留空为默认排序

`category` / `sort` 取值非法时静默回落到默认值，不返回 400。

Response should include items and pagination metadata. Current frontend accepts shapes with `items`, `total`, `pages` / `total_pages`.

### GET /api/dashboard/novels/{novel_id}

Used by: novel detail。

Expected detail fields include:

- `novel_id`
- `title`
- `caption`
- `text_raw`：正文。以 UTF-8 输出中文，不转成 `\uXXXX`
- `text_markdown`：只在 `text_raw` 为空时回（标题/作者/简介 + 同一份正文）；有 `text_raw` 时为 `null`，避免整本书传两遍
- `text_length`
- `user_id`
- `user_name`
- `series_id`
- `tags`
- `cover_url`
- `source_url`：Pixiv 原站地址（`https://www.pixiv.net/novel/show.php?id=<novel_id>`），由主键派生，前端不必自己拼。`series` 表同名列用 `https://www.pixiv.net/novel/series/<series_id>`。
- bookmark/view counts where available。
- `rescue`：实时救援评估、远端状态、完整度和人工纠错状态。
- `illustrations`：已建立映射的 `uploadedimage:ID` / `pixivimage:ID` 到 `/api/dashboard/novels/<novel_id>/assets/<asset_id>` 的路径字典。资源接口要求 Dashboard 权限、作品归属和书库路径校验；缺失文件返回 404。

### GET /api/dashboard/novels/{novel_id}/progress

Used by: 小说阅读页阅读进度恢复。每次打开都核对服务端版本；本机离线修改和无版本旧缓存保留为候选，冲突须明确选择，不自动覆盖服务器。异步读取期间用户主动滚动时不强行跳回旧位置。

无进度记录时返回默认值：

```json
{ "novel_id": 123, "progress": 0, "status": "unread", "version": 0, "is_reset": false, "last_read_at": null, "created_at": null, "updated_at": null }
```

有记录时返回上述版本化进度对象，时间戳为 UTC；小说不存在为 404。响应 `private, no-store`。

### POST /api/dashboard/novels/{novel_id}/progress

保存阅读进度。Body：

```json
{ "progress": 42, "status": "reading", "base_version": 3, "mutation_id": "81d0ec46-950e-4333-b187-0416a71ff4d1" }
```

`progress` 严格限定 0–100 整数，`status` 仅 `unread/reading/completed`，不裁剪非法输入。成功返回 `{success:true,ok:true,record,applied_version,replayed}`；每次新修改版本加一，相同 mutation 重试不重复保存。版本冲突为 409 `progress_conflict` 并返回当前 record；缺少前置版本/标识为 428；同 mutation 改内容为 409 `progress_idempotency_conflict`。请求上限 4096 字节；额外字段、重复键或无效类型拒绝。

### DELETE /api/dashboard/novels/{novel_id}/progress

重置请求必须携带 `base_version` 和 `mutation_id`，在同一事务写入版本递增的 `progress=0/status=unread/is_reset=true` 标记，防止旧设备恢复旧位置。成功及冲突响应与 POST 相同。失败保留当前位置及离线修改。完整重试、冲突和回退语义见[阅读进度契约](READING_PROGRESS_SYNC.md)。

### POST /api/dashboard/novels/export-epub

导出 EPUB。Body：

```json
{ "novel_ids": [123, 456] }
```

- `novel_ids` 缺失或不是数组时返回 `400 { "error": "novel_ids required" }`。
- 单本：直接返回 `application/epub+zip` 附件；小说不存在返回 `404`，正文缺失返回 `400`。
- 多本：最多 50 个不同的正整数 ID，非法或超量返回 `400`，重复只导一次。部分可导出时返回 `application/zip` 附件 `novels.zip`，响应头 `X-Skipped-Novel-Ids` 列出跳过的 ID（逗号分隔）；全部不存在或没有正文时返回 `422`、`error` 和 `skipped_novel_ids`，不生成空包。条目名为 `{标题}_{novel_id}.epub`（无标题时为 `{novel_id}.epub`）。
- EPUB 内容：正文按 Pixiv 标记解析（`pixiv_markup.py`）。`[newpage]` 与 `[chapter:]` 各起一个 XHTML 文件并进目录（超过 500 个文件后，其余分页并入最后一个文件，页内锚点仍可跳转）；`[[rb:]]` 转 `<ruby><rt>`；`[[jumpuri:]]` 只保留 http(s) 链接，其余只留文字；`[jump:N]` 链到第 N 页所在文件。有明确映射且文件有效的插图直接嵌入，单图最多 8 MiB，单本总计最多 32 MiB，批量导出共享 32 MiB 插图预算；缺失或无法映射时保留文字说明。语言按正文判断（ja / zh / ko / en）；封面和插图按文件头识别 JPEG / PNG / GIF / WebP。

### GET /api/dashboard/export/stats

导出同步统计数据。响应字段：

```json
{
  "total_novels": 100,
  "total_users": 20,
  "total_series": 8,
  "novels_by_status": { "active": 90 },
  "users_by_status": { "active": 18 },
  "recent_tasks": [
    {
      "id": 1, "task_type": "...", "task_name": "...", "job_id": "...",
      "status": "...", "is_auto_sync": false,
      "started_at": "...", "finished_at": "...", "error_message": null
    }
  ]
}
```

`recent_tasks` 为最近 10 条任务记录。查询失败返回 `500 { "error": "..." }`。

### GET /api/dashboard/series/{series_id}

Used by: novel detail and series detail。

Expected fields include series metadata and novels/chapters list.

响应额外包含 `rescue`，其中 `expected_count`、`local_count`、`complete_count` 用于展示系列备份覆盖率。

## 救援归档 API

救援管理接口沿用 Dashboard 会话认证。所有 `PUT`、`POST`、`DELETE` 请求必须携带 `X-CSRF-Token`；返回格式为 `{ ok, data, error }`。

### GET /api/dashboard/rescues

查询拯救成功列表。

查询参数：

- `page`、`page_size`
- `state=all|success|partial`
- `item_type=all|novel|series`
- `content_kind=all|series|series_chapter|standalone`
- `source_kind=all|bookmark|subscribed_series|following_user|user_backup`
- `search`
- `sort=checked_desc|updated_desc`

参数取值非法时返回 `400 { "ok": false, "error": "..." }`；救援目录首次重建完成前返回 `503`。

响应 `data` 除 `items` 与分页元数据外，还包含目录级 `stale` 布尔字段（依据 `refreshed_at` 与当前配置判定救援目录是否过期）。

列表项字段：`item_type`、`item_id`、`title`、`author_name`、`cover_url`、`rescue_state`、`remote_status`、`eligibility_reason`、`expected_count`、`local_count`、`complete_count`、`last_checked_at`、`updated_at`、`content_kind`、`content_kind_label`、`series_id`、`sources`、`personal_relation`。

`personal_relation` 是布尔值，表示该条目是否带有本人主动关联的来源（`bookmark` / `subscribed_series`）。`following_user`（原始来源 `following_user_scan`）与 `user_backup` 属于批量扫描，本人未必在乎，该字段为 `false`。字段由已取出的 `sources` 派生，不额外查库。

已进入「待确认删除」（`pending_deletions.status = 'pending'`）的条目不出现在本列表中：本人取消收藏 / 追更的作品以「等你决定」为准。`confirmed` 会真删本地备份，`restored` 表示用户明确保留，两者都不触发排除。人工 `include` 纠错优先于这条排除。

### PUT /api/dashboard/rescue-overrides/<item_type>/<item_id>

保存人工纠错。`item_type` 只能是 `novel` 或 `series`。

```json
{
  "action": "include|exclude",
  "note": "可选备注，最多 500 字"
}
```

`include` 表示人工确认 Pixiv 已失效，`exclude` 表示人工确认仍可访问。人工动作不能绕过正文完整性检查。

### DELETE /api/dashboard/rescue-overrides/<item_type>/<item_id>

删除人工纠错并恢复自动判断。

### GET /api/dashboard/rescue-token/status

仅返回 `configured`、`token_prefix`、`rotated_at`，不返回完整 Token 或摘要。

### POST /api/dashboard/rescue-token/rotate

生成新的独立救援 Token，旧 Token 立即失效。完整 Token 只在本次响应的 `data.token` 中出现一次；数据库只保存 SHA-256 摘要和前缀。

Token 状态与轮换响应均包含 `Cache-Control: no-store`，禁止浏览器或中间代理缓存。

## 只读救援 API

只读接口供 `userscripts/pixiv-rescue.user.js` 使用，与 `DASHBOARD_TOKEN` 完全隔离。

认证头：

```http
Authorization: Bearer <救援 Token>
```

Token 不接受 URL 查询参数或 Cookie。只允许 `GET` / `HEAD`。限流使用三个互相独立、按客户端 IP 计数的 60 秒滑动窗口桶：未认证或 Token 无效为 120 次；认证成功的正文、目录和 lookup 共用 120 次；认证成功的封面为 600 次。不按 Token 前缀分桶；先校验 Token 再选桶，认证错误只消耗未认证桶，超额返回 `429`（否则返回 `401`）。实际客户端 IP 是否正确取到，取决于可信代理与 Nginx real_ip 配置，部署状态见 [项目现状](STATUS.md)。

### GET /api/rescue/v1/novels/<novel_id>

返回可救援单篇或失效父系列中的完整章节。字段白名单包括：

小说、系列、章节目录和插图接口均可带 `archive=1`，但仅当系统设置 `rescue_archive_read_enabled=true` 才允许读取尚未判失效的归档。该设置默认关闭，始终要求救援 Bearer Token，并尊重人工 `exclude`；不会扩大目录列表或 lookup 的收录条件。脚本只在明确救援意图或原站确认失效后、普通读取返回 404 时回退到扩展读取。

- `novel_id`、`title`、`caption`、`user_id`、`author_name`、`series_id`
- `cover_url`、`tags`、`create_date`、`text_raw`
- `rescue_state`、`remote_status`、`eligibility_reason`
- `expected_count`、`local_count`、`complete_count`
- `last_checked_at`、`updated_at`、`personal_hold`、`source_notice`
- `total_bookmarks`、`total_views`（同步时的快照）、`x_restrict`、`is_original`、`ai_type`
- `series_nav`：所属系列可救援时为 `{series_id, series_title, chapter_number, chapter_total, prev, next}`（`prev`/`next` 为 `{novel_id, title, chapter_number}` 或 `null`），否则为 `null`。章节序号与目录接口同一口径。
- `illustrations`：标记到 `/api/rescue/v1/novels/<novel_id>/assets/<asset_id>` 的路径字典。图片请求仍须携带 Authorization 头；不在 URL 传 Token，不允许跨小说资产或越出归档根目录。

### GET /api/rescue/v1/novels/<novel_id>/cover 与 GET /api/rescue/v1/series/<series_id>/cover

返回本地归档的封面图片，供用户脚本把失效卡片重建为带封面的卡片（系列本身不下载封面，取系列下第一篇有本地封面的小说）。没有本地封面时返回 `404`。

### GET /api/rescue/v1/series/<series_id>

返回系列元数据、救援状态和覆盖率（含 `personal_hold`），不在响应中展开章节正文。

### GET /api/rescue/v1/series/<series_id>/chapters

查询参数：`page`、`page_size`、可选 `archive=1`。返回有完整正文的章节目录，优先按已观测的远端章序、未知章按发布时间和 ID 排在后面，与阅读页上下章一致。目录项包含 `novel_id`、`title`、`chapter_number`、`create_date`、`remote_status`、`text_length`、`tags`、`total_bookmarks`、`total_views`、`x_restrict`、`is_original`、`ai_type`、`has_cover` 与 `api_path`，正文通过小说接口按需读取。分页之外另给全部已备份章节的 `total_text_length` 与 `last_create_date`。

### GET /api/rescue/v1/series

救援目录里的系列分页列表，供油猴脚本的「拯救系列」tab（接管 Pixiv 手机站新作页的「好P友新作」）使用。查询参数：`page`、`page_size`（默认 24，上限 100；脚本每页取 10）、`state`、`search`、`sort`，取值与 `GET /api/dashboard/rescues` 相同。返回 `{items, page, total, total_pages}`。读的是救援目录快照：目录首建完成前回 `503`「救援目录尚未生成」，`pending` 待确认删除的系列不出现。

每项包含 `series_id`、`title`、`author_name`、`cover_url`、`rescue_state`、`expected_count`、`local_count`、`complete_count`、`personal_hold`、`last_checked_at`，以及下面的系列卡片字段。

### GET /api/rescue/v1/lookup

收藏 / 追更列表页按 ID 批量反查备份：`novel_ids`、`series_ids` 为逗号分隔的数字 ID，合计最多 40 个，两者都为空回 `400`。返回 `{novels, series}`，只含有备份且符合救援条件的条目，不返回正文；不受 `pending` 排除约束（同明细接口）。

- `novels` 每项：`novel_id`、`title`、`author_name`、`cover_url`、`series_id`、`rescue_state`、`personal_hold`、`has_cover`。
- `series` 每项：`series_id`、`title`、`author_name`、`cover_url`、`rescue_state`、`personal_hold`、`expected_count`，以及下面的系列卡片字段（追更列表空白框原位替换用）。

系列卡片字段（两个接口相同，照搬 Pixiv 追更列表的系列卡）：

- `user_id`；`chapter_count`：已备份章节数（`novel_texts.has_content = 1`，与章节目录同一口径）。
- `last_create_date`、`latest_novel_id`：已备份章节里发布时间最晚的一章（「某日更新」「阅读最新话」）。
- `x_restrict`：系列内各章的最大值（1 为 R-18，2 为 R-18G）；`has_cover`：与 `GET /api/rescue/v1/series/<series_id>/cover` 同一口径。
- `author_avatar_url`：作者头像，取自同步时保存的 `users.raw_json` 的 `profile_image_urls.medium`，只在以 `https://i.pximg.net/` 开头时给出，否则为 `null`；原始 JSON 不外传。

所有只读救援明细响应（小说、系列、章节目录）包含：

```json
{
  "source_notice": "内容来自私人备份，并非 Pixiv 官方恢复"
}
```

安全响应头：

- `Cache-Control: no-store`
- `X-Robots-Tag: noindex, nofollow, noarchive`
- `X-Content-Type-Options: nosniff`

状态码：

- `400`：查询参数非法（如 `lookup` 超过 40 个 ID 或两组 ID 都为空、`series` 列表的 `state` / `sort` 取值非法）。
- `401`：缺少或使用无效救援 Token。
- `404`：对象不存在、不符合救援条件或正文不完整。
- `405`：对只读接口使用写方法。
- `429`：超过限流阈值。
- `503`：救援目录尚未生成（新部署在调度器首轮重建目录前）。
- `500`：读取异常；响应只返回通用中文错误，不泄露数据库路径或内部异常。

### GET /api/dashboard/users

Used by: follows page。

查询支持 `status`、`page`、`page_size`、`search`，以及 `scope=all|following`（默认 all）。关注页使用 following，仅返回当前账号完整公开/私密名单中的作者；未取得完整名单时返回 409。条目的 `following_scopes` 表示 public/private 关系，名单未知时为 null。取消关注不删除作者及作品归档。

### GET /api/dashboard/users/{user_id}

Used by: user detail。

### GET /api/dashboard/users/{user_id}/novels

Used by: user detail novel list。

### POST /api/dashboard/users/{user_id}/check

Checks author status.

### POST /api/dashboard/users/{user_id}/sync

Starts author sync.

## 数据删除 APIs

以下删除接口成功返回 `{ "ok": true, "message": "..." }`，失败返回 `500 { "error": "..." }`。

### DELETE /api/dashboard/novels/{novel_id}

删除小说记录并清理磁盘归档文件；响应额外包含 `archive_cleanup` 清理结果。

原 `DELETE /api/dashboard/users/{user_id}` 已移除：没有生产页面调用，且与后台备份同时运行时不能保证删除结果。T3-01 采用原计划允许的删接口方案，不新增批量用户删除按钮；存储层内部级联删除及其测试保留。

### DELETE /api/dashboard/series/{series_id}

删除系列（事务内删除并刷新受影响章节的救援目录状态）。

### DELETE /api/dashboard/bookmarks/{novel_id}

仅删除本地收藏记录，不删除小说本体、不取消 Pixiv 收藏；下一次同步可能重新加入。阅读页“移除本地收藏记录”经确认后调用，并显示失败或成功结果。

## Logs APIs

### GET /api/dashboard/logs

Used by: dashboard recent activity and task logs page。同步任务与 AI 创作任务默认保留 14 天（`sync.task_log_retention_days`，两张表共用）。

请求示例：`GET /api/dashboard/logs?category=sync|ai&task_type=&status=&days=1|3`，其中竖线表示二选一。

Query params:

- `page`
- `page_size`
- `category=sync|ai`
- `days`：整数，夹到 1–90，默认 3；任务日志页提供 1 / 3 / 7 / 14 天
- `task_type`
- `status`（AI 创作任务）
- `is_auto=true|false`（同步任务）

返回统一的 `items`、`page`、`page_size`、`total` 和 `total_pages`。每项包含任务标识、类型、名称、状态、开始/结束时间、`stats` 和 `category`；`category=ai` 时数据来自 `ai_jobs` 的只读投影，其他值按同步任务查询。同步任务列表**不含日志行**（`logs`），日志行只在详情接口返回；`stats_json` / `logs_json` 原串一律不外发。

### GET /api/dashboard/logs/{log_id}

返回单条任务日志，含解析后的 `stats` 与 `logs`（最多 500 行）。与列表接口一样以 UTF-8 输出中文，不转成 `\uXXXX`。

## Settings and cache APIs

### GET /api/dashboard/settings

Returns settings object consumed by settings form.

### POST /api/dashboard/settings

仅 API。Saves settings. Body is the edited settings object。全量端点仅为脚本/兼容调用保留；页面必须使用分区端点，不能将未加载字段写成默认值。

### PUT /api/dashboard/settings/<section>

Used by: `/dashboard/settings/sync`（`section=sync`）与 `/dashboard/settings/system`（`section=system`）。

按分区保存：只有该分区声明的字段会从 body 取值，其余字段沿用 `config/config.yaml` 里的既有值。字段白名单是 `web/managers.py:SETTINGS_SECTIONS`。设置页拆分后每页表单只含自己那一区，走全量端点会把没加载的字段写成默认值。

Body 是该分区的部分设置对象；夹带别区字段会被忽略而不是写入。响应：

```json
{ "ok": true, "message": "设置已保存", "sync": { "...": "保存后的完整 sync 配置" } }
```

未知 `section`（包括 `models` / `agents`，这两页的配置在数据库里、走 AI 配置接口）以及字段校验失败都返回 `400 { "ok": false, "error": "保存设置失败", "detail": "具体原因" }`，界面应展示 `detail`。变更类请求需带 `X-CSRF-Token`。

保存成功后，调度器只重算 cron、间隔或时区发生变化的任务的下次运行时间，其余任务保持原时刻。

`sync.user_backup_users_per_run` 默认 5，控制定时备份每轮作者数，与 `auto_sync_following_novels_users_limit` 独立。`user_backup_max_pages_per_run` 留空按 200 页处理；定时备份额外限制每作者最多 2 页并保存续页。推荐默认 cron 为 `0 11 * * *`，按 `auto_sync_timezone` 求值，已保存的自定义 cron 不会自动覆盖。

任务日志中，`pages_read` 是本轮请求页数（可能包含失败页），`resumed_users` 是从已有页游标恢复的作者数，`authors_with_more_pages` 是待续跑或重试的作者数。正常分批带 `rotation_pending`；真实失败仍显示部分完成。自动推荐库存达到 200 时返回 `skipped_reason=recommendation_backlog`、`backlog` 和 `searched=0`，手动生成不受此限制。

### POST /api/dashboard/settings/cron-preview

Used by: `/dashboard/settings/sync` 的 cron 输入框（保存前校验）。

Body：

```json
{ "cron": "20 0,4,8,12,16,20 * * *", "timezone": "Asia/Seoul", "count": 5 }
```

`count` 夹到 1–10，默认 5；`timezone` 默认 `UTC`，未知时区按 UTC 处理（与 `cron_to_next_run` 一致）。响应：

```json
{
  "ok": true,
  "data": {
    "valid": true,
    "empty": false,
    "falls_back_to_interval": false,
    "next_runs": ["2026-08-28T00:20:00+09:00"],
    "runs_per_day": 6,
    "timezone": "Asia/Seoul",
    "timezone_valid": true,
    "effective_timezone": "Asia/Seoul"
  }
}
```

`timezone` 原样回显请求值；时区无效时 `timezone_valid: false`，预览按 `effective_timezone`（`UTC`）计算，而保存设置会因该时区被拒绝。

非法或超长（>200 字符）表达式返回 `200` 且 `valid: false`、`falls_back_to_interval: true`——这是校验结果而不是请求错误。空表达式额外带 `empty: true`。两种情况调度器都会静默回落到按 `*_interval_hours` 跑，界面必须把这个差别显示出来。

### GET /api/cache/status

Returns cache size/count status.

### POST /api/cache/clear

Clears cache. Mutation endpoint; UI should show confirmation/status.

### POST /api/dashboard/sync/{task_type}

Settings page task shortcuts。`task_type` 白名单与 `webapp.py` 的 `task_map` 一致，当前 11 项：

- `bookmark`
- `following_users`
- `following_novels`
- `subscribed_series`（页面按钮发下划线形式，专门的追更系列路由是连字符的 `/api/dashboard/sync/subscribed-series`；缺这个键会 400）
- `user_status`
- `novel_status`
- `series_status`
- `user_backup`
- `pending_deletion_detection`
- `preference_analyze`
- `recommendation_run`

未列出的 task_type 返回 `400` 与 `{ "error": "不支持的任务类型" }`。

## Pending deletion APIs

### GET /api/dashboard/pending-deletions

Query:

- `page`、`page_size`（默认 20）
- `item_type=novel|series`（其他值视为不过滤）。只返回 `status = 'pending'` 的记录，没有 status 参数。

侧栏待删除数量来自 `GET /api/dashboard/shell-data`。旧 `/api/dashboard/pending-deletions/count` 已从当前 main 工作区移除，不应新增调用。

### POST /api/dashboard/pending-deletions/detect

Starts detection job.

### POST /api/dashboard/pending-deletions/{deletion_id}/confirm

Confirms local deletion.

### POST /api/dashboard/pending-deletions/{deletion_id}/restore

Restores/keeps local archive.

## Preference and recommendation APIs

### GET /api/dashboard/preferences/profiles

### GET /api/dashboard/preferences/profiles/{profile_id}

### POST /api/dashboard/preferences/profiles/analyze

Body:

```json
{
  "name": "本地偏好画像",
  "description": "...",
  "scope": {},
  "is_default": true
}
```

增量分析不传 `name` / `description` 时保留已有值；仅显式提供字段才覆盖。前端不要每次发送固定默认名称覆盖用户命名。

### PUT /api/dashboard/preferences/profiles/{profile_id}

### POST /api/dashboard/preferences/profiles/{profile_id}/default

### DELETE /api/dashboard/preferences/profiles/{profile_id}

上述为既有本地统计画像接口，设默认和删除保留脚本兼容，不提供任意多画像编辑页面。新增 AI 偏好画像的生成、启用和删除使用下文 [Preference Learning APIs](#preference-learning-apis)，不复用这些旧数值 ID。

### POST /api/dashboard/recommendations/search-plan

Body:

```json
{ "profile_id": 1, "filters": {} }
```

搜索词结合本地统计、明确阅读评价对应的有效作品特征以及当前启用且未过期的 AI 画像。默认页面每次推书重新生成搜索计划，不复用上次缓存；执行也检查学习依据是否变化。推荐匹配可增加 `matched.reading_feedback`（`label,weight,sources`）、`preference_summary_id` 和 `feedback_fingerprint`，供理由展示和追溯。负向评价参与扣分；收藏、感兴趣或保存推荐本身不等价于读后喜欢。

### POST /api/dashboard/recommendations/run

推荐统计分别记录 `query_errors`（搜索请求错误）与 `candidate_errors`（单个候选异常），`errors` 保留总数；只有所有已尝试查询都失败才判定“全部搜索失败”，单个坏候选不会误判整轮失败。

旧 `GET /api/dashboard/recommendations/runs` 已从当前 main 工作区移除。默认页面不增加任意本地多画像编辑或推荐轮次历史；AI 画像版本在偏好学习视图管理。

### GET /api/dashboard/recommendations/items

Query:

- `status`
- `limit`
- `page`、`page_size`（可选）

响应外层保持 `{ok:true,data:...}`。不带 `page` 时 `data` 为平铺数组（按 `score DESC, updated_at DESC`，受 `limit` 截断），保留供旧调用方与 `recommendations.run` 使用；当前首页和偏好页均改用分页接口。

带 `page` 时返回分页信封 `{ items, page, page_size, total, total_pages }`，排序为 `run_id DESC, score DESC, id DESC`——最新一轮推书整体排最前、轮内按分数。排序键刻意用 `run_id`：同一本书被新一轮重推时 upsert 会刷新 `run_id` 与 `updated_at`，而 `created_at` 停在首次入库；反馈操作也会刷 `updated_at`，拿那两个排序会让老结果跳回第一页。`page_size` 夹到 1–50，越界 `page` 夹回最后一页。`page` 非数字返回 `400`。

两页固定每页10条；“隐藏已反馈”传 `status=new`，由服务端先过滤再计数/分页，不能先取一页再在客户端隐藏。取消勾选时不传 `status`，仍遵循后端默认排除 dismissed/muted 的规则，并非完整历史查询。过滤改变回第一页；前端拒绝迟到响应、采用服务端有效页。确认反馈或作者屏蔽后重新读取最新筛选/页码；屏蔽成功但后续反馈失败也必须刷新列表并明确提示部分失败，不自动重复 POST。

### POST /api/dashboard/recommendations/items/{item_id}/feedback

Body:

```json
{ "feedback_type": "interested|dismissed|saved|muted", "note": "..." }
```

### GET /api/dashboard/recommendations/mutes

### POST /api/dashboard/recommendations/mutes

Body:

```json
{ "mute_type": "author|tag", "mute_value": "...", "reason": "..." }
```

### DELETE /api/dashboard/recommendations/mutes/{mute_id}

## Work Analysis APIs

传统统计另有 `GET /api/dashboard/preferences/statistics-state`，返回 `generation`、`archive_revision`、`basis`、`snapshot_revision`、`current_archive`。`POST /api/dashboard/preferences/profiles/analyze` 可显式提交 `mode=current_archive` 与 `expected_generation`，使用原共享任务槽；成功时统计和默认画像同事务发布，来源/画像变化则失败并保留原结果。省略 mode 仍为增量模式。

用于 `/dashboard/preferences?view=work-analysis`，一次分析一部已归档单篇/系列。单作品报告本身不把作品特征当作用户喜好；偏好学习可在明确评价后引用其有效报告，全库批次也复用这一执行管道。源码入口：`work_analysis_web.py`、`work_analysis/service.py`、`storage/work_analysis/`。默认偏好页不调用这些接口。

### 路径与请求

| Method / Path | 请求 | `data` |
| --- | --- | --- |
| `POST /api/dashboard/work-analyses/preview` | 下列预览对象 | 预览 |
| `POST /api/dashboard/work-analyses` | 预览对象 + `preview_fingerprint`、`idempotency_key` | 任务详情 |
| `GET /api/dashboard/work-analyses` | 可选 `offset/limit` | `items,total,offset,limit` |
| `GET /api/dashboard/work-analyses/<run_id>` | 无 query | 任务详情，含删除墓碑 |
| `POST /api/dashboard/work-analyses/<run_id>/pause` | `expected_version` | 任务详情 |
| `POST /api/dashboard/work-analyses/<run_id>/cancel` | `expected_version` | 任务详情 |
| `POST /api/dashboard/work-analyses/<run_id>/resume` | `expected_version` | 任务详情 |
| `POST /api/dashboard/work-analyses/<run_id>/budget` | `expected_version,budget,budget_confirmed:true` | 任务详情 |
| `DELETE /api/dashboard/work-analyses/<run_id>` | `expected_version` | 删除墓碑详情 |
| `GET /api/dashboard/work-analyses/<run_id>/units` | 可选 `offset/limit` | `items,total,offset,limit` |
| `GET /api/dashboard/work-analyses/<run_id>/report` | 无 query | 报告 envelope |
| `POST /api/dashboard/work-analyses/<run_id>/claims/<report_claim_id>` | `expected_version,unreliable` | 更新后的报告 envelope |
| `GET /api/dashboard/work-analyses/<run_id>/evidence/<evidence_id>` | 无 query | `evidence,jump` |

集合路径另接受末尾 `/`。成功一律 HTTP 200（含创建、删除），返回 `{ok:true,data:...}`；端点失败返回 `{ok:false,error:<安全错误码>,code:<安全错误码>}`。认证/CSRF 中间件沿用共享错误形状，不保证有 `code`。

预览的五个字段必填且不接受额外字段；示例数字不是默认预算或支出授权：

```json
{
  "selection": {"source_kind":"novel", "source_id":123, "publication_state":"unknown"},
  "agent_id":1,
  "output_tokens":4000,
  "budget":{"request_limit":10,"token_limit":100000,"active_seconds_limit":600},
  "confirmations":{"order_confirmed":false,"current_archive_only":false,"external_send_confirmed":false,"budget_confirmed":false}
}
```

- `selection` 只接受必填 `source_kind=novel|series`、正整数 `source_id`，可选 `publication_state=unknown|ongoing|completed`（默认 unknown）和 `ordered_novel_ids`（1–2048 个不重复正整数）。单篇的显式列表必须只含自己的 ID。系列顺序须覆盖当前归档章清单，不能通过删 ID 隐藏缺章；chapter `position` 从 0 开始。
- `agent_id` 为正整数；`output_tokens` 为 1–1000000。预算必须完整给出 `request_limit` 1–512、`token_limit` 1–100000000、`active_seconds_limit` 30–14400，均不接受 bool/字符串/浮点数。
- 四个 confirmations 为严格 bool；预览返回 `confirmation_requirements`，创建须满足全部必需确认。当前归档不能证明远端清单完整，须确认 archived-only；系列/显式章序还需顺序确认。`can_create` 仅检查已知下限，不保证预算足以完成所有调用。
- `run_id/idempotency_key` 是小写 hex32；`preview_fingerprint/unit_id/evidence_id/report_claim_id` 是小写 hex64。`expected_version` 是 1–2^63-1 的整数，公开控制严格 CAS，不自动改成新版本重发。
- 写请求 JSON 对象上限 256 KiB；拒绝重复键、非有限数、数组/null、未知/缺失字段和非 JSON Content-Type。写请求、详情、报告、证据不接受 query；仅列表/单元接受 `offset`（默认 0，0–1000000）、`limit`（默认 20，1–100），重复参数、前导零和额外参数拒绝。

### 预览、幂等与恢复

预览在本地读事务捕获清单和配置，正文仅在内存；不解密 Key、不调用 Provider、不创建 AI job。返回 `selection,manifest,plan,agent_id,agent_name,output_tokens,targets,budget,preview_fingerprint,can_create,confirmation_requirements,warnings`。每条 target 只含 `provider_id,provider_name,provider_model_id,model_key,display_name,pool_id,pool_name,pool_position,fallback_depth`，涵盖后续汇总可能使用的小模型；不返回 URL、prompt、密文或配置 fingerprint。`work_targets/work_can_segment` 仅为内部规划数据，不新增到全局预检 v2。

`preview_fingerprint` 绑定选择、语义源清单、计划、配置和预算，不包含 consent flag 或观测时间；同 hash 时间戳刷新不改变它。创建在事务内复核，过期预览返回 409。legacy 密文在真实调用时升级导致配置改变，也会在发送前停止并要求重新预览。

创建幂等 identity 是原始规范化请求（含 confirmations，不含幂等 key 本身），不会随之后预算增额改变。同 key/同请求在未删除时返回已有任务；已删除的原任务返回 410 `work_deleted`，不重新创建或复活。同 key/不同请求返回 `idempotency_conflict`。创建结果未知时只能显式重试同一原请求/key，不另建自动重试；原请求/key 只在当前页面内存保留，重载后先核对已有任务，不能据空表单自动新建。

状态为 `queued/running/pausing/paused/cancelling/cancelled/failed/invalidated/succeeded`；暂停、取消、同步让位的 `reason` 分开。`resume` 只把仍有效且可恢复的任务排队，复用已验证业务检查点和累计预算，不重放旧 `/ai/jobs/<job_id>/continue`。预算只允许确认后的增额，不重置计数、不自动恢复。重启不自动重发付费调用；配置/源版本变化不得扩展到未经确认的新目标。删除清理业务产物；列表不再列出，详情仍可读墓碑，重复删除返回墓碑现状。

### 安全投影与证据

任务详情包含身份/时间、`version,status,reason,deleted`、源信息/标题/`manifest`、`manifest_fingerprint`、`report_stale/archive_outdated`、`budget`、`request_count/planned_tokens/active_seconds_debited`、`usage_summary,coverage,unit_counts,can_resume,has_report`；集合 items 省略 manifest。单元页返回类型/状态、范围和子单元数量、实际安全目标、用量等元数据，不返回 artifact 或原始 prompt。共享 job 参数仅 `run_id`，进度/日志仅安全 ID、计数与状态，不复制正文、引文、结论或报告；通用 AI 调用保持 `metadata_only`，不得用关键词清洗的 `keyword_compat` 保存本业务。

报告 `schema_version=1` 包含 `run_id,manifest,coverage,artifact,units,usage_summary,created_at,published_at,report_stale,archive_outdated,synthesis_complete`；每个持久化单元 artifact 最多 128 KiB，持久报告最多 1 MiB，超限拒绝而非截断。GET/反馈响应增加纠错与用量元数据后上限为 1 MiB + 64 KiB，不因此修改原持久报告。单条引文最多 240 Unicode code point、每结论最多 4 条、最终最多 128 个结论；不保存完整输入重放副本，有界短证据可能与极短章节重合。输入覆盖不等于原作完整或模型解释正确；未知用量不补零。

证据返回存储的 `evidence` 和 `jump:{novel_id,text_hash,start,end,context_start,context_text}`。服务器以正文 hash 和精确唯一子串核对；`start/end` 为 Unicode code point 左闭右开偏移，context 最多前后各 128 code point，不由浏览器 UTF-16 下标推算。已发布报告可带 `report_stale` 返回；源改变/删除后证据定位拒绝 410，不能拿旧偏移高亮新正文。同 hash 元数据刷新不旧版化报告，新增系列章只标 `archive_outdated`，不混入冻结清单。

报告和证据默认折叠、文本节点渲染，不进 URL、localStorage、公开救援/FTS 或普通调用历史。删除撤权后旧 worker 不得复活业务产物；应用删除不承诺备份/WAL 物理清除。所有路径复用 Dashboard 认证；包括预览在内的写请求须 `X-CSRF-Token`。成功和拒绝均带 `Cache-Control: private, no-store, no-cache, max-age=0, must-revalidate`、`Pragma: no-cache`、`Expires: 0`。

### 逐条结论反馈

报告增加 `version,claim_feedback_revision,can_edit_claim_feedback,claim_feedback`；详情也返回 `claim_feedback_revision`。`claim_feedback` 按原 artifact 的 `claim_id` 索引，每项含 `report_claim_id,unreliable`，模型 artifact 保持原文。`report_claim_id` 绑定 run、不可变报告摘要和原结论身份，不能把另一份报告的标识拿来修改当前报告。

提交严格对象 `{"expected_version":3,"unreliable":true}` 标记不可靠，false 恢复使用；布尔值不能用字符串/数字代替。只有已成功发布、未过期/删除且非 archive_outdated 的报告可编辑。版本冲突 409 `version_conflict`，报告未就绪 409 `report_not_ready`，来源过期 409 `source_changed`，结论不属于报告 404 `not_found`，报告墓碑 410 `work_deleted`。同版本同值操作不增版本；旧版本重试不自动取得新写权限。

真实改变同时递增任务版本和单调的纠错 revision；标记与恢复都使依赖画像失效并取消当前启用层。画像输入排除不可靠结论和无引用证据，推荐不能继续消费被失效的画像。恢复不会复活旧预览或画像，需要重新预览/总结。反馈只写本地状态，不调用 Provider、不改正文或模型原始结论。

写结果未知时页面保留原 CAS 请求，先核对当前报告；不能默默改成最新版本重发。迟到回执不得覆盖新版本或已删除状态。

### 状态码

| HTTP | 典型错误 / 边界 |
| --- | --- |
| 400 | strict JSON/字段/ID/query 校验、`confirmation_required`；非 JSON 也是 400，不是 415 |
| 401 / 403 | 认证 / CSRF 拒绝，沿用共享中间件 |
| 404 | `not_found` |
| 409 | `stale_preview/preview_conflict/idempotency_conflict/version_conflict/state_conflict/finalizing/configuration_changed/budget_exhausted/report_not_ready`；`synthesis_capacity_exceeded` 也为 409 |
| 410 | `work_deleted`，或证据源 `source_deleted/source_changed` |
| 413 | `payload_too_large/input_too_large/too_large` |
| 503 | `admission_unavailable/control_unavailable` |
| 500 | 非预期错误统一 `work_analysis_unavailable`，不返回异常正文 |

## Preference Learning APIs

用于 `/dashboard/preferences?view=learning` 及小说 / 系列详情的按需评价。源码入口为 `preference_learning_web.py`、`preference_learning/profiles.py`、`preference_learning/library.py`，存储分别在 `storage/preference_learning.py` 和 `storage/library_analysis.py`。用户操作见 [偏好学习指南](PREFERENCE_LEARNING_GUIDE.md)。本节描述当前代码契约，不代表生产已部署或真实服务商已验收。

### 共同边界与全部路径

成功返回 HTTP 200 与 `{ok:true,data:...}`。业务失败为 `{ok:false,error:<安全码>,code:<安全码>}`，认证 / CSRF 仍使用现有 Dashboard 中间件。所有响应（含失败）为 `Cache-Control: private, no-store, no-cache, max-age=0, must-revalidate`，并带 `Pragma: no-cache`、`Expires: 0`。写请求包含预览在内都须 `X-CSRF-Token`。

| Method / Path | 请求 | `data` |
| --- | --- | --- |
| `GET /api/dashboard/preference-learning/state` | 无 query | `profiles,library,admission_ready` |
| `GET /api/dashboard/preference-learning/feedback/<kind>/<source_id>` | 无 query | 当前阅读评价 |
| `PUT /api/dashboard/preference-learning/feedback/<kind>/<source_id>` | `reaction,expected_version`，可选 `note` | 更新后的评价 |
| `POST /api/dashboard/preference-learning/profile-preview` | 画像预览对象 | 范围、目标、最低预算与指纹 |
| `POST /api/dashboard/preference-learning/profiles` | 画像预览对象 + `preview_fingerprint,idempotency_key` | 画像运行摘要 |
| `GET /api/dashboard/preference-learning/profiles/<run_id>` | 无 query | 画像运行详情，含结果 / 来源或删除墓碑 |
| `POST /api/dashboard/preference-learning/profiles/<run_id>/activate` | `expected_version` | 启用后的画像摘要 |
| `POST /api/dashboard/preference-learning/profiles/<run_id>/cancel` | `expected_version` | 取消后的画像摘要 |
| `DELETE /api/dashboard/preference-learning/profiles/<run_id>` | `expected_version` | 删除墓碑摘要 |
| `POST /api/dashboard/preference-learning/batch-preview` | 库分析配置，可选 `purpose:manual|policy` | 候选数量、样本、目标与指纹 |
| `POST /api/dashboard/preference-learning/batches` | 库分析配置 + `preview_fingerprint,idempotency_key` | 批次摘要 |
| `GET /api/dashboard/preference-learning/batches/<batch_id>` | 可选 `offset,limit` | `batch,items,total,offset,limit` |
| `POST /api/dashboard/preference-learning/batches/<batch_id>/pause` | `expected_version` | 批次摘要 |
| `POST /api/dashboard/preference-learning/batches/<batch_id>/resume` | `expected_version` | 批次摘要 |
| `POST /api/dashboard/preference-learning/batches/<batch_id>/cancel` | `expected_version` | 批次摘要 |
| `PUT /api/dashboard/preference-learning/automation` | 启用 / 停用策略对象 | 持续策略摘要 |

JSON 对象最大 256 KiB；拒绝重复键、非有限数、数组 / null、未知字段、缺少必填项和非 JSON Content-Type。数字为严格整数，bool、浮点和数字字符串不作数字接受。除批次详情的分页外不接受 query；分页 `offset` 默认 0、范围 0–1000000，`limit` 默认 20、范围 1–100，额外参数、重复参数及带前导零的页码被拒绝。`run_id/batch_id` 为小写 hex32，指纹为 hex64；库批次 `idempotency_key` 为 hex32，画像幂等键是最多 128 字符的非空字符串，页面统一生成 hex32。`expected_version` 为正整数，唯一例外是尚未评价作品的反馈版本为 0。

`admission_ready=false` 表示当前执行 owner 不可准入。预览与已有内容读取仍可用；新画像、新批次、自动策略启用及批次恢复返回 503 `admission_unavailable`，停止 / 取消 / 删除仍走其原有检查。已持久化的创建不会因为后续调度唤醒失败而当成未创建。

### 明确阅读评价

`kind` 仅 `novel|series`，`source_id` 为本地已归档作品的正整数 ID。PUT 示例：

```json
{"reaction":"liked","note":"偏好这部作品的叙事方式","expected_version":0}
```

`reaction` 为 `liked|disliked|neutral|clear`；note 最多 500 字符。返回 `{source_kind,source_id,reaction,note,version}`；从未评价的返回 `reaction:clear,version:0,note:""`。撤回使用 `reaction:clear`，页面同时清空 note。系列评价优先于其章节的单篇评价，画像不会把同一组内容重复统计。读取和保存评价不调用模型；反馈变化会使依赖它的旧画像失效，新的推荐使用当前可验证信号。

推荐项的 `interested/saved/dismissed/muted` 仍通过原推荐反馈接口管理；用于已反馈过滤和屏蔽等原有行为，不冒充这里的明确读后喜恶。

### AI 画像预览、生成与引用

预览对象（示例数值不是支出授权或默认值）：

```json
{
  "agent_id":1,
  "output_tokens":4000,
  "budget":{"request_limit":4,"token_limit":100000,"active_seconds_limit":300},
  "confirmations":{"external_send_confirmed":false,"budget_confirmed":false}
}
```

预算上限分别是请求 1–512、计划 token 1–100000000、活跃秒 30–14400；`output_tokens` 为 1–1000000。创建须两个确认均为 true，并附刚预览的指纹和幂等键。预览无网络、无执行 job、无 Key 解密：仅使用明确评价、同版本成功作品报告的有界 claims / 短证据 / 不确定性，不重新读取完整小说作为画像输入。最多 2000 条明确反馈；超界拒绝，不抽样冒充全量。

预览返回 `preview_fingerprint,source_count,feedback_counts,missing_reports,targets,budget,minimum_budget,can_create,output_tokens,warnings`。`source_count` 是同时有明确评价与有效报告的作品数；输入覆盖不全、汇总未完成、报告已旧版化或删除的作品不作为有效来源。`minimum_budget` 表示当前已知的一次发送预留，不承诺该预算一定完成，也不要求把 Router 全部重试上限预先当成最少请求。每次真实发送、重试和 fallback 仍在同一画像的持久预算链上检查与扣记。

`state.profiles` 返回 `feedback_counts:{liked,disliked,neutral}`、`eligible_works,missing_reports,active_run_id,runs`。runs 为最近 100 条非删除摘要，每条含 `run_id,version,status,active,stale,agent_id,created_at,budget,usage,source_count,error_code,shared_job_id`。状态为 `queued/running/succeeded/failed/cancelled/invalidated/deleted`。

详情额外返回 `result,sources,actual_target`。`result` 为 `{version:1,summary,preferences,counterexamples,uncertainties}`；每条 preference 含 `label,dimension,polarity,certainty,source_ids,evidence_refs`。polarity 为 `positive|negative|mixed|neutral`，certainty 为 `tentative|supported`。来源引用必须与服务端已捕获的作品 claim 一致；正向引用喜欢、负向引用不喜欢，混合必须包含两类，不接受虚构标签或来源。

`sources` 含 `source_key,source_kind,source_id,reaction,note,feedback_version,report_run_id,report_hash,claims,evidence,uncertainties`。阅读定位继续使用已存在的 `GET /api/dashboard/work-analyses/<report_run_id>/evidence/<evidence_id>`，只将 ID 放入 URL，源 hash 不匹配拒绝跳转。

usage 中 `network_request_count,planned_tokens` 来自服务端；`reported_input_tokens/reported_output_tokens` 只有所有请求的对应值均已知时才返回完整总量，否则 null。`reported_known_input_tokens/reported_known_output_tokens` 为已报告部分，`unknown_requests` 为用量不完整的请求数。null 不补零，不以本地 token 估算替代真实账单。

仅 `succeeded && !stale` 可 activate；启用在事务内撤销旧启用版本。没有旧默认统计画像时会创建最小基础画像，用户可直接回默认偏好页推书。queued/running 可 cancel；删除撤销运行权并清除结果、来源和实际目标，旧回调不可重新发布。画像没有 continue / resume / 自动重试接口；失败或进程中断后，查看原因，再重新预览并显式创建新生成。

### 全库批次与持续自动授权

库分析配置（`purpose` 仅预览使用，下面示例为手动预览）：

```json
{
  "scope":"all",
  "agent_id":1,
  "output_tokens":4000,
  "work_budget":{"request_limit":4,"token_limit":100000,"active_seconds_limit":300},
  "batch_budget":{"request_limit":40,"token_limit":1000000,"active_seconds_limit":3000},
  "work_limit":10,
  "interval_minutes":60,
  "confirmations":{"external_send_confirmed":false,"budget_confirmed":false,"current_archive_only":false,"order_confirmed":false},
  "purpose":"manual"
}
```

scope 仅 `all|new`。work_budget 与单作品预算范围相同；batch_budget 上限分别为请求 1–1000000、计划 token 1–1000000000000、活跃秒 30–31536000，每项至少容纳一个 work_budget。`work_limit` 为 1–100000，`interval_minutes` 为 1–10080。手动批次也传 interval，只有持续策略用它决定下一次发现间隔。创建 / 启用时四项确认全部为 true。

- `all` 扫描当前已归档作品，并按系列归并；同源、同配置的有效报告复用，不重复付费。
- 手动 `new` 从本功能开始跟踪后实际新增 / 正文 hash 更新算起；普通同 hash 元数据刷新不触发。
- 自动 `new` 使用 `purpose:policy` 预览，首次启用时冻结起点，只处理之后新增 / 正文变化。关闭、恢复或增额不重置起点。`purpose` 不出现在 create / automation 的严格请求对象中；预览指纹同时绑定实际起点、当前源版本和配置，不能把手动预览用到范围不同的自动策略。

预览返回 `preview_fingerprint,configuration,targets,candidate_count,samples,can_create,warnings,budget_mode,purpose`；`budget_mode` 为 `cumulative_reserved_limits`。samples 是有界作品元数据，不含正文。候选数量不是保证成功的付费数，真正准入时再校验源、配置和剩余授权。

手动 create 使用配置 + `preview_fingerprint,idempotency_key`，不含 purpose。持续启用使用配置 + `preview_fingerprint,enabled:true,expected_version`，不含幂等键；停用只有 `{"enabled":false,"expected_version":N}`。

`state.library` 返回 `{policy,batches}`。policy 含 `version,enabled,reason,configuration,allocated,work_count,next_run_at,new_baseline_revision`；未配置时 configuration 为 null。allocated 与预算使用相同三个 key，但表示已分配额度，不能当成实际账单。持续策略的 batch_budget 和 work_limit 是跨所有自动批次的累计授权；每个新付费作品先占用完整 work_budget，失败 / 中断不自动退款，tick、关闭 / 再开、重启都不清零。到达总额即停止；增加上限须再次预览确认，不能低于已分配。

批次摘要含 `batch_id,version,status,reason,origin,scope,work_limit,work_count,scanned_count,skipped_count,budget,allocated,created_at,updated_at`；origin 为 `manual|policy`，status 为 `queued/scanning/waiting/completed/paused/cancelled/failed`。completed 表示批次发现已结束，**不代表每个作品报告都成功**。分页 items 含 `target_id,source_kind,source_id,title,run_id,status,reason,run_status`，其 status 为 `created|reused|skipped|error`；有 run_id 时可进入独立作品分析查看真实状态。

pause / cancel 会暂停或取消批次并对该批次尚在执行的子任务发出相应控制；resume 仅接受 paused/cancelled，保留累计预算，并恢复由此批次停止的有效子任务。原来已失败或验证失败的作品不会因此自动重付费；按单作品页面检查原因并显式恢复。修改配置后不能静默恢复旧配置批次。

停用自动策略不再创建新任务，并暂停在执行的自动批次；已取得最终保存许可的当前结果仍可完成，阻塞中的调用须等待真实退出。进程重启时，有未完成批次会被暂停、其持续策略停用，不能凭重启自动重发可能已付费的请求。单作品增预算也受其批次 / 自动策略总授权约束，超额返回 `library_budget_exhausted`，不会绕开累计 cap。

### 幂等、错误与敏感内容

创建结果未知时，前端只重试同一 body / 幂等键；控制或策略写入未知时先读取当前状态，只有版本仍等于原 expected_version 才允许重试同一请求。GET 不是原写入的回执；较旧响应不能回退当前版本，已确认写入后刷新失败只能重试读取。页面重载不保留敏感 body / 同意状态，必须先核对已有记录。

| HTTP | 典型边界 |
| --- | --- |
| 400 | JSON / 字段 / ID / 分页 / 严格整数校验，`confirmation_required` |
| 401 / 403 | Dashboard 认证或 CSRF |
| 404 | 本地源 / 画像 / 批次不存在 |
| 409 | `version_conflict,state_conflict,stale_preview,idempotency_conflict,source_changed,configuration_changed,configuration_unavailable,policy_disabled,budget_below_allocated,library_budget_exhausted` 等 |
| 410 | 已删除产物或作品证据版本不可用（证据沿用作品 API） |
| 413 | `payload_too_large,input_too_large` 等有界输入 / 产物限制 |
| 503 | `admission_unavailable` |
| 500 | 非预期失败统一为 `preference_learning_unavailable` |

正文、画像、评价说明和短证据不进入普通 AI job 输入 / 响应重放存储、共享任务日志或浏览器持久存储。画像结果默认折叠、通过文本节点显示，不执行模型 HTML。来源删除或失效会撤销相关画像；详情可返回墓碑，删除后的迟到读取 / 写入不得使敏感内容复活。应用层删除不承诺备份 / WAL 立即物理擦除。这里的画像生成与批次恢复均不开放旧 `/api/dashboard/ai/jobs/<job_id>/continue`。

## AI configuration APIs

所有 AI 配置接口返回 `{ ok, data }` 或 `{ ok, error }`。写接口沿用 Dashboard 会话认证，并必须携带 `X-CSRF-Token`。Provider 响应只返回 `has_api_key`，不得返回 API Key 或密文。

### Provider、模型目录与同步 operation

- `GET /api/dashboard/ai/health?days=7`：AI 配置的只读健康投影，零网络。
- `GET /api/dashboard/ai/providers`
- `POST /api/dashboard/ai/providers`
- `PUT /api/dashboard/ai/providers/{provider_id}`
- `DELETE /api/dashboard/ai/providers/{provider_id}`
- `POST /api/dashboard/ai/providers/{provider_id}/test`
- `POST /api/dashboard/ai/providers/probe-models`：预览上游模型列表，不落库、不建 Provider。
- `GET /api/dashboard/ai/providers/<provider_id>/models?search=&routable_only=&enabled_only=`
- `POST /api/dashboard/ai/providers/<provider_id>/models`：创建人工模型。
- `PUT /api/dashboard/ai/provider-models/<model_id>`
- `DELETE /api/dashboard/ai/provider-models/<model_id>`
- `POST /api/dashboard/ai/providers/<provider_id>/models/sync`：返回 `202` 和 operation。
- `GET /api/dashboard/ai/model-sync-operations/<operation_id>`
- `GET /api/dashboard/ai/model-sync-operations/<operation_id>/events`：SSE 事件仅为 `started`、`page`、`empty_confirmation_required`、`completed`、`failed`、`cancelled`。
- `DELETE /api/dashboard/ai/model-sync-operations/<operation_id>`：请求取消。
- `POST /api/dashboard/ai/model-sync-operations/<operation_id>/confirm-empty`

目录响应包含 `total`、`discovered_available`、`routable`、`models_synced_at`、`models_sync_error` 和模型的有效显示名、能力、上下文窗口及 `source`。人工字段不会被后续同步覆盖。同步失败、取消、超时或分页不完整时保留旧目录。非权威空结果进入 `needs_empty_confirmation`，确认请求必须原样提交 operation 返回的版本信息：

```json
{
  "generation": 2,
  "result_digest": "64 位小写十六进制摘要"
}
```

发现阶段限制为单页 4 MiB、累计 20 MiB、100 页、5000 个模型和 10 分钟；超限时不写入部分目录。

### 模型池与 Agent 绑定

- `GET /api/dashboard/ai/model-pools`
- `POST /api/dashboard/ai/model-pools`
- `GET /api/dashboard/ai/model-pools/<pool_id>`
- `PUT /api/dashboard/ai/model-pools/<pool_id>`
- `DELETE /api/dashboard/ai/model-pools/<pool_id>`
- `PUT /api/dashboard/ai/model-pools/<pool_id>/members`
- `GET /api/dashboard/ai/model-pools/<pool_id>/attempts?limit=50`
- `GET /api/dashboard/ai/agents`
- `POST /api/dashboard/ai/agents`
- `PUT /api/dashboard/ai/agents/{agent_id}`
- `DELETE /api/dashboard/ai/agents/{agent_id}`
- `GET /api/dashboard/ai/agents/<agent_id>/candidates`
- `PUT /api/dashboard/ai/agents/bindings`：批量改绑 / 批量启停。单事务。
- `POST /api/dashboard/ai/agents/seed`

成员替换是全量、有序写入，body 为 `{"expected_version": 3, "members": [{"provider_model_id": 10, "enabled": true}]}`；陈旧版本返回 `409`。后备池按链顺序展开并按 `(provider_id, model_key)` 去重。Agent 的 `binding_type=fixed|pool` 互斥：`fixed` 提交 `provider_id`/`model`，`pool` 提交 `model_pool_id`。`required_capabilities` 只接受 `streaming`、`json`、`vision`、`tools`、`long_context`。

`GET /api/dashboard/ai/model-pools/<pool_id>/attempts?limit=50` 返回该池最近的真实尝试记录（跨 job，按 `started_at` 倒序，`limit` 夹到 1–200）。字段是重命名过的投影，不是 job 详情里的 `*_snapshot`：

```json
[
  {
    "job_id": "...", "attempt_index": 0, "pool_id": 3, "pool_version": 5,
    "pool_position": 1, "pool_name": "主池", "provider_id": 2,
    "provider_model_id": 10, "provider_name": "deepseek", "model_key": "deepseek-v3",
    "stage": "main", "status": "failed", "error_scope": "provider",
    "error_message": "...", "error_category": "provider_error",
    "finish_reason": "error", "output_started": false,
    "started_at": "...", "finished_at": "...", "latency_ms": 1234
  }
]
```

`status` 取 `running` / `succeeded` / `failed` / `partial` / `cancelled`。`partial` 与 `failed` 必须分开显示：`partial` 是已经开始输出正文之后才失败，路由不会再转移到下一个候选（否则正文重复），`output_started=true` 就是这条约束的依据。

`GET /api/dashboard/ai/agents/<agent_id>/candidates` 是只读预览：按真实路由顺序解析该 Agent 的候选模型链，**不发起任何生成请求**，也不回传 Provider 的连接地址、密钥或配置哈希。

```json
{
  "ok": true,
  "data": {
    "agent_id": 4, "agent_name": "关键词清洗", "task_type": "keyword_clean",
    "binding_type": "pool", "pool_id": 3, "pool_name": "主池",
    "candidates": [
      {
        "order": 1, "provider_id": 2, "provider_name": "deepseek",
        "model_key": "deepseek-v3", "provider_model_id": 10,
        "pool_id": 3, "pool_name": "主池", "pool_position": 1,
        "fallback_depth": 0, "source": "主池",
        "capabilities": ["streaming"], "context_window": 64000
      }
    ],
    "limits": {
      "max_candidate_attempts": 16, "max_network_requests": 32,
      "max_resolved_candidates": 64, "max_pool_nodes": 8
    }
  }
}
```

`source` 是 `pool_name` 或固定绑定的 `"fixed"`；`fallback_depth` 为 0 表示主池成员，`N` 表示第 N 级后备池。固定绑定的链只有一个元素且 `pool_id` 为 `null`，界面不应显示模型池区块。`limits` 直接来自 `ai/model_router.py` 的常量，前端必须显示响应值而不是自己抄一份数字。未知 agent 返回 `400`。

单池和完整后备链最多 64 个候选，链深度最多 8；每个 job 最多尝试 16 个候选、32 次网络请求和 30 分钟。模型池可能把同一 Prompt 发送给多个 Provider，前端必须展示完整 Provider 范围及跨 Provider 隐私提示。

## AI job APIs

### POST /api/dashboard/ai/agents/<agent_id>/preflight

2026-11-03 第一阶段：认证与 CSRF 规则不变，JSON body 为完整 `messages`（1..256 条、role 仅 system/user/assistant、content 仅文本），可显式提供 `temperature`、`top_p`、`max_tokens`、`allowed_provider_ids`。服务端不注入 Agent system prompt；UI 可将显示的已保存提示词包含一次。请求体上限 16 MiB（UTF-8 JSON 字节），不截断文本。未知字段/类型或数值错误为 400，过大为 413，任务不存在为 404；有效但无合格候选为 200 / `can_run=false`。预检不触发 Provider/Key 解密、同步或 job 写入。

成功 `data` 含 `version:2`、`planner_version`、`estimator_version`、`can_run`、`allowed_provider_ids`、`output_reserve`、`eligible`、`excluded`、`limits`，可附 `excluded_count/excluded_truncated`。逐候选行含原始 `source_index`、可空冻结 `candidate_index`、Provider/模型/池身份、有效窗口及 Agent/Provider/模型窗口、可空 `max_output_tokens`、`limiting_factors`、输入估计/预算、输出预留、消息开销、安全余量、估算器来源/exact、安全 reason/reason_message。未知为 null，前端不得重算预算、汇总最小窗口或把排除行当成 attempt。

### PUT /api/dashboard/ai/providers/<provider_id>/models/enabled

原子启停 body 为 `{"catalog_revision":"64位小写SHA-256", "changes":[{"id":41,"enabled":true}]}`，最多 5,000 行；不写入目录发现事实。revision 对完整配置投影计算，与搜索/分页无关，不是数据库自增列。陈旧 revision 返回 409，保持草稿，需重读完整目录并显式确认；校验失败 400，缺失资源 404。probe 结果不能直接当成已保存目录；保存 Provider 后需确认同步终态，再用完整目录 revision 应用初始选择。

main 分支只保留 AI job 的读取、清理与手动续接端点；写作端点（documents / drafts / detect-ai-tells / prompt-templates / series/search / 蒸馏档案 style-profiles & novel-profiles）随 AI 写作模块移到 `ai-writing` 分支。

- `GET /api/dashboard/ai/jobs`
- `GET /api/dashboard/ai/jobs/{job_id}`
- `POST /api/dashboard/ai/jobs/cleanup`（仅 API，调度器直接清过期任务）

### GET /api/dashboard/ai/jobs/<job_id>

返回 AI 任务详情与原有身份/时间/attempt/route_summary 字段，增加 `validation_status`（历史为 unknown）、`can_continue`（由任务类型、快照版本和剩余候选决定）、`continue_unavailable_reason`、`usage_summary`。usage 包含可空 `known_input_tokens/known_output_tokens/known_total_tokens`、`reported_requests/unreported_requests`、`complete`；服务器汇总是事实，前端不累加 attempt。零报告 token 与未知不同；零请求数显示未发出请求。

`snapshot_version` 为 1/2 或 null；v1 沿用 `prompt_budget`，v2 用服务端安全解码的 `invocation_plan`（与预检同一逐候选投影），不可用时提供 `plan_unavailable_reason`。UI 仅用服务器投影展示预算，不把私有快照作为 v2 预算事实源，也不展示 metadata_only 审计输入。关键词清洗保留有限输入/输出；旧写作保留其业务重放输入，候选继续使用已保存的 v1 快照。任务不存在为 404。

### POST /api/dashboard/ai/jobs/<job_id>/cancel

给仍在 `running` 的任务置 `cancel_requested` 标记（独立布尔列，`status` 仍是 `running`），成功返回 `data: {job_id, cancel_requested: true}`。路由心跳读到后停止，任务终态变为 `cancelled`。任务不存在返回 404，已经结束返回 409。重复请求同一次取消仍返回成功。

### POST /api/dashboard/ai/jobs/<job_id>/continue

本 ai-writing 分支仅对已注册旧写作任务、终态父 job、有效 v1 候选快照和首个未尝试候选提供继续。服务端详情 `can_continue=true` 后才显示入口；同一幂等键返回同一 child，配置版本或候选索引变化返回 409。关键词清洗和 v2 作品 / 偏好调用返回 409“任务类型暂不支持”，不创建 child 或调用 Provider。[作品级恢复](#work-analysis-apis) 仍使用 `/work-analyses/<run_id>/resume`。请求形状：

```json
{
  "parent_job_id": "与路径 job_id 完全一致",
  "idempotency_key": "16-128 位可打印 ASCII",
  "candidate_snapshot_hash": "64 位小写十六进制摘要",
  "resume_candidate_index": 2
}
```

底层仍保留原快照/hash/配置版本校验；无 version 历史快照按 v1，不用当前配置重建。`partial` 表示任务不完整；metadata_only 正文仅通过内存结果返回，不自动换模型，main 也没有可执行的手工续写入口。

## AI SSE stream contract

以下为共享生成层的 SSE 事件契约。写作 stream 路由见下文“写作 SSE 端点”；模型目录同步使用独立的 operation events SSE。

Required event names:

| Event | Payload |
| --- | --- |
| `delta` | `{ "text": "..." }` |
| `progress` | arbitrary progress object |
| `metadata` | metadata object |
| `done` | terminal success payload |
| `error` | `{ "message": "..." }` or equivalent |

Frontend expects streams to terminate with `done` or `error`.

## Token/OAuth APIs

当前 main 工作区已删除 `/oauth/start`、`/oauth/callback`、`/oauth/sync-callback/{task_id}`。OAuth 任务统一从 `POST /api/token-jobs` 创建；工作区修改不表示远端旧版本或生产部署已更新。

- `GET /api/token-config`
- `POST /api/token-jobs`
- `GET /api/token-jobs/{job_id}`
- `POST /api/save-token`
- `GET /oauth/task/{task_id}`
- `POST /oauth/exchange/{task_id}`
- `POST /oauth/save/{task_id}`

## Backend refactor notes

1. 保持 `ok/error` envelope 一致会降低前端分支判断复杂度。
2. 分页字段建议统一为 `items,total,page,page_size,total_pages`。
3. 长任务建议统一 job shape：`job_id,status,message,progress,logs,started_at,finished_at`。
4. AI SSE 必须保留 `delta/progress/metadata/done/error`。
5. 图片仍需 `GET /proxy/image?url=...`，除非前端和后端共同迁移到新资源代理策略。

## 审计整改新增状态字段（2026-11-30）

首页统计保留 `feed_pending`，增加 `feed_discovery_pending`（历史新作页待续扫）与 `feed_last_complete_at`（两个范围最近一次完整扫描的较早时间，可空）。下载队列清空不改变发现状态。

任务统计增加 `history_missing_bodies`（作者历史的持久正文缺口）、`deferred_unavailable`（尚未到复查时间的不可取章节）和 `oldest_body_check_days`（订阅归档内最旧正文复查年龄）；不再输出恒为零的 `boundary_pages`。客户端应容忍旧任务没有这些字段。


## ai-writing 分支补充

以下页面与接口仅在 ai-writing 提供；上文共享书库能力与 main 保持同步。

额外页面：`/dashboard/ai`、`/dashboard/ai/projects/<project_id>`、项目的章节 / 笔记页面、`/dashboard/wizard`、`/dashboard/novels?category=ai`、`/dashboard/novels/ai/<project_id>` 和 `/dashboard/settings/adult`。AI 阅读页使用项目 ID，不混入普通 Pixiv novel ID 的阅读进度接口。成人设置页对应 `dashboard_settings_adult.html`。

## 成人本地润色 API

成人润色是独立的、需要 Dashboard 会话的 fail-closed 功能。所有成功响应都使用 `{ "ok": true, "data": ... }`；普通错误使用 `{ "ok": false, "error": "..." }`。除 scope、配置读取和普通 GET 外，写请求必须带 `X-CSRF-Token`。任务读取、事件恢复、取消、重新生成和应用还必须带当前 job 对应的 `X-Adult-Access-Token`；token 与 owner/job 不匹配时不会暴露任务内容。

### 端点

| 方法 | 路由 | 请求/响应约束 |
| --- | --- | --- |
| `GET` | `/api/dashboard/ai/projects/{project_id}/characters` | 返回当前项目角色数组；只读结构化字段，不返回正文。 |
| `POST` | `/api/dashboard/ai/projects/{project_id}/characters` | 创建角色，要求 `canonical_name`、`aliases`、`age_years`、`age_basis`、`fictional`。 |
| `PUT`/`DELETE` | `/api/dashboard/ai/projects/{project_id}/characters/{character_id}` | 必须提交 `expected_revision`，冲突返回 `409`。 |
| `GET`/`PUT` | `/api/dashboard/ai/projects/{project_id}/adult-confirmation` | 读取或 CAS 更新成人开关、虚构成年人确认、角色 revision 列表；读取响应同时返回按确认顺序派生的 `character_ids`，供阅读页筛选可参与角色。 |
| `GET`/`PUT` | `/api/dashboard/ai/adult-review-bindings/{review_kind}` | `review_kind` 为 `safety` 或 `fact_guard`；固定/池 binding 必须声明 `json` 能力和 `expected_version`。 |
| `POST` | `/api/dashboard/ai/adult-policies/upgrade` | body 精确为 `{ "expected_versions": { "safety": 1, "fact_guard": 1 } }`，数值须取当前存储版本；只升级到随代码发布且校验通过的策略，不接受自定义策略正文。版本冲突返回 `409`。 |
| `POST` | `/api/dashboard/ai/polish/adult/scope` | body 精确为 `{ "agent_id": number }`；返回 `groups` 与 `provider_scope_hash`。 |
| `POST` | `/api/dashboard/ai/polish/adult/stream` | 提交无正文请求（见下方字段），返回成人 SSE。 |
| `GET` | `/api/dashboard/ai/polish/adult/{job_id}` | 返回脱敏 job 元数据；成功候选只在未应用且仍保留时返回。 |
| `GET` | `/api/dashboard/ai/polish/adult/{job_id}/events` | 使用 signed access token 读取一次当前数据库快照；可重放白名单 metadata/validation/candidate/done/error，成功且未清理时 candidate 包含完整候选正文；任务仍为 `running` 时只返回当前 `progress` 状态后结束，不会续接原 Provider SSE。 |
| `POST` | `/api/dashboard/ai/polish/adult/{job_id}/cancel` | 请求体为空对象；返回 `{ "cancel_requested": boolean }`。 |
| `POST` | `/api/dashboard/ai/polish/adult/{job_id}/regenerate` | body 为新的无正文请求并带 `parent_job_id`；返回新的 SSE metadata/validation/candidate/done。 |
| `POST` | `/api/dashboard/ai/polish/adult/{job_id}/apply` | body 精确为 `{ "warning_ack_hash": string }`；必须同时提供 signed access token，成功返回 application/revision/hash。 |

stream/regenerate 的请求字段是 `project_id`、`chapter_id`、`agent_id`、`target_start`、`target_end`、`chapter_content_hash`、`target_text_hash`、`chapter_revision`、`participant_character_ids`、`adult_characters_confirmed`、`intensity`、`locked_terms`、`instruction`、`idempotency_key` 和 `provider_scope_hash`；重新生成另加 `parent_job_id`。`target_text`、`before`、`after`、Prompt、system prompt 和 Provider 原始响应均禁止提交、持久化或通过 API 返回。offset 使用 Unicode code point，前端必须从原始章节文本计算 hash，不得先规范化换行。

`preference_profile_id` 和偏好注入强度不属于成人请求契约，传入会被拒绝。参与者按目标片段校验，周边只读上下文中的其他角色不会自动成为参与者。

### SSE 事件与脱敏

成人 stream 只允许 `metadata`、`progress`、`validation`、`candidate`、`done`、`error` 六类事件。`metadata` 返回 `job_id`、`parent_job_id`、`replayed` 和有效期 10 分钟的 `access_token`；`progress` 只返回脱敏阶段/模型摘要，状态重放接口在任务仍运行时至少返回 `{ "job_id": "...", "status": "running" }` 后结束；`validation` 返回结构校验摘要、warning/blocking code、`validation_hash`，有 warning 时额外返回 scoped `warning_ack_hash`；`candidate` 含完整候选正文，成功且未应用/未清理时也可从 owner/job token 保护的详情与状态重放接口读取，但不会进入通用 AI job JSON。任何 provider 错误都映射为固定中文错误码和消息。

SSE 响应必须带：`Cache-Control: no-store, no-cache, must-revalidate, max-age=0`、`Pragma: no-cache`、`X-Robots-Tag: noindex, nofollow, noarchive`、`X-Content-Type-Options: nosniff` 和 `X-Accel-Buffering: no`。job JSON 读取同样使用 `no-store`、`Pragma`、`X-Robots-Tag` 和 `nosniff`。

`events` 重放沿用请求携带的 token，不延长其有效期。重新生成携带旧 job 的 token；前端在新任务 `metadata` 到达前保留旧候选，避免预检失败导致候选丢失。策略升级使旧校验失效；旧候选只有重新审查通过并取得新的 warning acknowledgment 后才可应用。候选写入事务和最终应用事务都检查当前数据库策略，防止旧 worker 越过升级边界。

### 状态码、保留与重试

- `403`：未登录、未配置 Dashboard token、signed access token 缺失/过期/跨 owner，或缺少 CSRF。
- `404`：项目、章节、角色或 job 不存在；owner 不匹配也按 `404` 隐藏资源。
- `409`：章节内容/revision、角色确认 revision、Provider scope、Agent/binding/policy snapshot、lease 或 warning 校验发生变化；必须重新获取 scope 并重新生成。
- `422`：请求字段、范围、hash、参与角色或 idempotency key 格式非法；`400` 表示已认证但配置/路由不可用。

未应用候选由调度器按 `sync.task_log_retention_days` 清理，默认 14 天，每小时检查一次。手工调用 AI job cleanup API 且不传 `keep_days` 时仍按 3 天。应用后章节正文只写入目标区间，任务 `output_text` 清理，应用记录仅保留 hash、校验摘要、策略和 Provider/model snapshot。应用不会自动成为普通 Pipeline step，也不会因网络/Provider 变化自动重试。成人路由始终要求 Dashboard token，即使请求来自 localhost；运行顺序和前置配置见 `frontend-pages.md` 的成人配置页说明。

## AI content and job APIs

- `POST /api/dashboard/ai/documents/upload`
- `POST /api/dashboard/ai/documents/manual`
- `GET /api/dashboard/ai/drafts`
- `POST /api/dashboard/ai/drafts`
- `PUT /api/dashboard/ai/drafts/{draft_id}`
- `DELETE /api/dashboard/ai/drafts/{draft_id}`
- `GET /api/dashboard/ai/drafts/{draft_id}/history`
- `POST /api/dashboard/ai/drafts/{draft_id}/fork`
- `GET /api/dashboard/ai/jobs`
- `GET /api/dashboard/ai/jobs/{job_id}`
- `POST /api/dashboard/ai/jobs/cleanup`（仅 API，调度器直接清过期任务）
- `POST /api/dashboard/ai/detect-ai-tells`
- `GET /api/dashboard/ai/prompt-templates`
- `GET /api/dashboard/ai/prompt-templates/{template_id}`
- `POST /api/dashboard/ai/prompt-templates`
- `PUT /api/dashboard/ai/prompt-templates/{template_id}`
- `DELETE /api/dashboard/ai/prompt-templates/{template_id}`
- `POST /api/dashboard/ai/prompt-templates/seed`
- `GET /api/dashboard/ai/series/search`

### 蒸馏档案 APIs（style-profiles / novel-profiles）

文风蒸馏档案与小说蒸馏档案接口结构一致，均返回 `{ ok, data }` / `{ ok, error }`：

- `GET /api/dashboard/ai/style-profiles?page=&page_size=`：分页列表，`page` 最小 1，`page_size` 默认 20、最大 200。
- `GET /api/dashboard/ai/style-profiles/{profile_id}`：档案详情。
- `PUT /api/dashboard/ai/style-profiles/{profile_id}`：更新档案，body 为 JSON object，成功返回 `{ "ok": true }`。
- `DELETE /api/dashboard/ai/style-profiles/{profile_id}`：删除档案。
- `POST /api/dashboard/ai/style-profiles/save`：保存蒸馏结果为档案，成功返回 `{ "ok": true, "data": { "id": 1 } }`。
- `GET /api/dashboard/ai/novel-profiles?page=&page_size=`
- `GET /api/dashboard/ai/novel-profiles/{profile_id}`
- `PUT /api/dashboard/ai/novel-profiles/{profile_id}`
- `DELETE /api/dashboard/ai/novel-profiles/{profile_id}`
- `POST /api/dashboard/ai/novel-profiles/save`：成功返回 `{ "ok": true, "data": { "id": 1 } }`。

Used by: 创作向导 / 蒸馏档案页（`/dashboard/wizard`）。


## 写作 SSE 端点

The following endpoints return `text/event-stream`:

- `POST /api/dashboard/ai/continue/stream`
- `POST /api/dashboard/ai/rewrite/stream`
- `POST /api/dashboard/ai/distill/style/stream`
- `POST /api/dashboard/ai/distill/novel/stream`
- `POST /api/dashboard/ai/audit/stream`
- `POST /api/dashboard/ai/plan/stream`
- `POST /api/dashboard/ai/projects/{project_id}/longform-plan/stream`
- `POST /api/dashboard/ai/projects/{project_id}/longform-plan/details/stream`
- `POST /api/dashboard/ai/chapters/continue/stream`
- `POST /api/dashboard/ai/projects/{project_id}/states/auto-update/stream`
- `POST /api/dashboard/ai/chat/stream`
- `POST /api/dashboard/ai/chapters/pipeline/stream`
- `POST /api/dashboard/ai/chapters/pipeline/batch/stream`
- `POST /api/dashboard/ai/chapters/extract-summary/stream`
- `POST /api/dashboard/ai/chapters/polish/stream`
- `POST /api/dashboard/ai/projects/{project_id}/foreshadows/auto-resolve/stream`

Required event names:

| Event | Payload |
| --- | --- |
| `delta` | `{ "text": "..." }` |
| `progress` | arbitrary progress object |
| `metadata` | metadata object |
| `done` | terminal success payload |
| `error` | `{ "message": "..." }` or equivalent |
| custom | backend-specific event name and payload |

Frontend expects streams to terminate with `done` or `error`.

## AI longform project APIs

- `GET /api/dashboard/ai/projects`
- `GET /api/dashboard/ai/projects/{project_id}`
- `POST /api/dashboard/ai/projects`
- `PUT /api/dashboard/ai/projects/{project_id}`
- `DELETE /api/dashboard/ai/projects/{project_id}`
- `POST /api/dashboard/ai/projects/<project_id>/cover`
- `GET /api/dashboard/ai/projects/<project_id>/cover`
- `DELETE /api/dashboard/ai/projects/<project_id>/cover`
- `GET /api/dashboard/ai/projects/{project_id}/reader`
- `GET /api/dashboard/ai/projects/{project_id}/download`
- `GET /api/dashboard/ai/projects/{project_id}/chapters`
- `GET /api/dashboard/ai/chapters/{chapter_id}`
- `POST /api/dashboard/ai/chapters`
- `PUT /api/dashboard/ai/chapters/{chapter_id}`
- `DELETE /api/dashboard/ai/chapters/{chapter_id}`
- `POST /api/dashboard/ai/projects/{project_id}/chapters/batch`
- `GET /api/dashboard/ai/projects/{project_id}/states`
- `PUT /api/dashboard/ai/projects/{project_id}/states/{state_type}`
- `GET /api/dashboard/ai/projects/{project_id}/foreshadows`
- `POST /api/dashboard/ai/foreshadows`
- `PUT /api/dashboard/ai/foreshadows/{foreshadow_id}`
- `DELETE /api/dashboard/ai/foreshadows/{foreshadow_id}`
- `POST /api/dashboard/ai/projects/{project_id}/chapters/{chapter_id}/index`
- `GET /api/dashboard/ai/projects/{project_id}/search`
- `GET /api/dashboard/ai/chapters/{chapter_id}/dashboard`
- `POST /api/dashboard/ai/projects/{project_id}/longform-plan/import-output`：把外部/流式生成的长篇规划输出导入项目，body 为 JSON payload，返回 `{ ok, data }`。
- `POST /api/dashboard/ai/projects/{project_id}/longform-plan/details/import-output`：导入规划细化输出，格式同上。
- `POST /api/dashboard/ai/projects/{project_id}/context/preview`：预览项目上下文组装结果；body 为 JSON object（`project_id` 由路径注入），返回 `{ ok, data }`。
- `POST /api/dashboard/ai/projects/{project_id}/foreshadows/auto-resolve/import-output`：导入伏笔自动回收的生成输出，返回 `{ ok, data }`。

封面上传使用 `multipart/form-data` 的 `cover` 字段，支持 JPEG、PNG、WebP，最大 10 MiB；成功返回 `cover_url`。文件类型、扩展名或文件头不一致返回 400，项目或封面不存在返回 404。读取接口直接返回图片内容，删除成功返回 `cover_url: null`。

章节正文保存须携带读取时的非负整数 `expected_revision`；版本不匹配返回 `409`，不得覆盖服务端新正文或客户端未保存编辑。成功后使用响应的新 revision；提交期间继续输入的编辑仍需保留。Pipeline 重试保留已经完成的步骤与结果，批量 SSE 提前结束不能显示为全部成功。

## AI chat/session APIs

- `GET /api/dashboard/ai/chat/sessions`
- `POST /api/dashboard/ai/chat/sessions`
- `GET /api/dashboard/ai/chat/sessions/{session_id}`
- `PUT /api/dashboard/ai/chat/sessions/{session_id}`
- `DELETE /api/dashboard/ai/chat/sessions/{session_id}`
- `GET /api/dashboard/ai/chat/sessions/{session_id}/preview`
- `POST /api/dashboard/ai/chat/sessions/{session_id}/import-to-project`
- `POST /api/dashboard/ai/chat/sessions/{session_id}/import-raw-to-project`
