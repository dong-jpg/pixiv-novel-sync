# Job System 开发者文档

本页说明 Web、CLI 和定时任务如何共享执行逻辑，以及如何从日志判断一轮任务实际完成了什么。代码路径均相对 `src/pixiv_novel_sync/`。配置默认值与示例见 §5；部署与验证现状见 [项目现状](STATUS.md)。

## 1. 核心管线与状态机

```text
JobSpec(source, job_type, task_types, params)
  → JobManager.submit() → JobState(QUEUED)
  → JobRunner.run(job_id) → 取得唯一运行槽
  → 逐项调用 executor(task_type, context)
  → FinalizationClaim.finish() → 合并统计，最后一项结束整个 Job
```

`jobs/models.py` 中的 `JobSource` 区分 `WEB`、`CLI`、`SCHEDULER`、`SYSTEMD`。`JobType` 是业务分类，`task_types` 是具体任务字符串列表，如 `bookmark`、`following_novels`、`user_backup:12345`。一个 Job 可以顺序执行多个任务。`jobs/registry.py:TASKS` 统一声明标签、调度别名、优先级和可让位属性；常规执行分派在 `jobs/tasks.py:execute_task`。

### 1.1 状态与收尾

- `QUEUED → RUNNING → SUCCEEDED` 表示执行器正常返回并成功收尾。未处理异常进入 `FAILED`；`InterruptedError` 进入 `CANCELLED`。执行结果是否完整另按 §3.5 判定。
- `request_cancel` 可将排队或运行中的任务置为 `CANCEL_REQUESTED`。启动前已取消时，`mark_running` 拒绝启动，runner 直接结束为 `CANCELLED`。终态和已领取收尾权的任务拒绝取消。
- 推荐、画像发布等有最终副作用的任务须先调用 `context["claim_finalization"]()`。`try_begin_finalization` 的一次性令牌由 `finish` 或 `abort` 释放；`finish` 在锁内合并本项统计，最后一项才设置整个 Job 的终态。未主动领取时由 runner 补领。领取失败时保留已返回的统计，有取消请求则取消，否则按收尾异常失败。

### 1.2 并发边界

每个 `JobManager` 有一个 `BoundedSemaphore(1)`，限制的是**同一实例同时执行的 Job 数**，不是可见的排队数，也不是跨进程锁。`acquire_run_slot(job_id)` 可接收为该 Job 预留的槽。未取得槽时，业务分析任务可退回等待，普通任务失败。释放运行槽会通知协调器；不能只凭上个 Job 已显示终态就假定信号量已释放。

`JobState` 是内存实时视图；管理器默认保留 50 个 Job，超限只清理终态记录。单 Job 最多 500 条内存日志，截断时保留开头和结尾。Web 用 `task_logs` 保存持久镜像，持久统计还会按大小裁剪；不要把日志当作续跑游标或完整业务数据。

## 2. 三个触发源

### 2.1 CLI（`cli.py`）

`sync`、`status-check`、`pending-deletion-detection`、`user-backup <id>` 通过 `build_job_spec_from_args` 和 `run_job_command` 建立独立管理器，同步运行并输出 JSON。仅 `succeeded` 返回 0，`partial`、`failed`、`cancelled` 返回 1。旧入口 `sync-bookmarks` 直接调 `run_bookmark_sync`，但使用相同的结果判定。CLI 与 Web 不共享运行槽，不要用外部定时器和 Web 调度器重复执行同一份同步。

### 2.2 Web（`webapp.py:create_app`）

`web/sync_routes.py` 注册同步、取消、调度控制和耗时预算接口。手动单任务入口接受 `jobs/registry.py:TASKS` 中设有 `scheduler_name` 的任务，使用任务键 `task.key`。`bookmarks` 和 `following_list` 仅为调度别名，对应的手动任务键为 `bookmark` 和 `following_users`。

`shared_job_manager`、`shared_job_runner` 和 `WorkAnalysisCoordinator` 管理后台工作。普通任务由 `run_web_task` 加载设置后转给 `execute_task`；作品分析 `WORK_ANALYSIS` 与个人画像 `PREFERENCE_SUMMARIZE` 由 Web 业务执行器处理，不是 CLI 任务。

1. `_submit_shared_job` 在创建 `task_logs` 行前后，分别在锁内调用 `_check_shared_admission`，中间的数据库写入不占管理器锁。通过后关联 `job_id` 和 `job.progress["log_id"]`。提交失败须收口已创建的日志，不能留下一直运行中的镜像。
2. `shared_admission_snapshot()` 区分活动任务和等待任务。普通直接提交要求没有活动或等待任务。定时任务只在没有活动任务、且优先级严格高于等待队首时可先行。Web 同步走 `WorkAnalysisCoordinator.request_sync`：普通同步已运行时拒绝重复提交；业务分析占槽时可让同步进入按优先级排序的等待队列，等待上限为 8。业务分析优先级为 4，不抢同步的槽。
3. `reserve_shared_start` 只给空闲时的队首预留槽，启动失败要归还。`_launch_shared_web_job` 启动后台线程，`_run_shared_web_job` 运行并通知协调器，`_persist_shared_job_result` 把终态、日志、统计和错误写回。等待中的业务任务取消也要通知其业务层。

### 2.3 Scheduler（`web/managers.py:AutoSyncScheduler`）

- Web 使用按数据库绝对路径索引的进程内注册表和 Werkzeug reloader 检测来避免重复启动。部署应保留一个 Web 进程；多 worker 不共享注册表或运行槽。
- `_submit_scheduler_task` 经 `_scheduler_job_spec` 归一化任务名，再调用 `_submit_shared_job(is_auto_sync=True, run_async=False, ...)`，由调度器负责执行。Web 手动任务和定时任务互斥，定时任务不会独立开第二个执行槽。
- 循环读取设置、维护下次执行时间并挑选到点任务。普通同步总开关关闭时不提交这 11 类任务，但独立启用的自动作品分析仍可唤醒。全库自动发现只准备有界业务工作；重启不自动重发已中断的付费调用。
- 调度器运行时尝试初始化缺失的救援目录，处理过期的 AI 任务，并按小时清理任务日志、AI 任务和模型同步操作。`sync.task_log_retention_days` 默认 14 天。`stop()` 请求协作取消，不强杀线程。

## 3. 协作式取消协议

Web 手动任务通过 `POST /api/dashboard/sync/cancel` 请求取消，定时任务也可用 `POST /api/dashboard/auto-sync/stop-task`。runner 在每项开始前检查取消；任务应在列表请求、批次、文件写入和收尾边界轮询 `stop_requested()`。限速等待使用 `cancellable_sleep`、`_sleep_with_cancel` 或 `_sleep_with_progress_cancel`，不要一次睡完整个间隔。不要把 `InterruptedError` 捕获成下载失败。已持久化的逐篇进度可以保留，但不得发布未经核验的完整目录或覆盖旧画像。

### 3.1 收藏同步与取消检测

- `bookmark` 对每个账号、公开/私密范围分别维护 `bookmark_sweep_v1:<owner>:<scope>`。`bookmark_max_pages_per_run` 留空跟随 `max_pages_per_run`。首次补齐和周期复查分开：`archive_rescan_days=0` 仅关闭周期复查，未完成的首次补齐继续。分页预算足够时先看最新页，整页都是新收藏时优先沿新页继续，保留旧断点；只有 1 页时在首页与断点间轮换。完成基线后增量路径可在连续两页无变化时结束。
- 公开和私密交替处理，共享 `max_items_per_run`；预算为 1 时下轮起始范围持久轮换。已完整归档的本地跳过、明确不可取的正文和失败冷却不占条目预算。遇到实际未处理条目才报 `budget_exhausted`；收藏分页或条目截断仍是 `truncated`，不要与正常的系列或作者分批混淆。失败页保留重试位置，不让单篇冷却长期挡住后续页。
- `sync/archive_page.py` 按页读取正文、附件与回扫状态，仍要校验磁盘文件。缺失或空的已启用 TXT、Markdown 可从数据库恢复。缺图先用已知地址补，失败才刷新作品详情和正文，当前轮不重复下载相同失效地址。只有确认缺失资源已补齐才算成功；`assets_repaired`、`failed_assets` 区分补图与失败。
- 收藏范围变化会同步迁移可确认属于该作品的目录、附件路径和收藏来源。冲突或路径不明时保留原件，报 `archive_scope_error`，后续可重试。归档回滚失败时保留 `.recovery-required` 与已有副本，恢复前核对原路径及暂存路径，不要直接清空 `.trash`。
- `pending_deletion_detection` 与同步共用收藏分页校验。账号、范围、ID 或续页不可信时，不用残缺列表做差集。追更网页也须有业务成功标记和一致的分页总数。检测子任务有错误、截断或失败项时，原因上提到外层统计。检测不会自动确认删除。`pending_deletion_cleanup_confirmed_days` 只清理已确认或已恢复且 `keep_local=0` 的历史记录。
- 取消收藏检测只匹配当前账号的来源键。详情 ID 不匹配或明确仍在收藏时，不新增候选。任一可靠收藏页重新看到作品时即可撤销相应待确认或保留标记，即使后续分页失败也有效。追更须在完整的远端清单中重新看到系列才撤销，回退到本地订阅列表不算。

### 3.2 关注新作与作者历史

`following_list` 依账号、公开/私密范围发布完整名单，分页保护独立使用 `FOLLOWING_LIST_MAX_PAGES = 50`。缺失或过期时刷新，新作和备份可复用 36 小时内的快照。失败不覆盖旧快照；用户状态检查没有可信名单时报告 `following_snapshot_unavailable`，不扫描整个 `users` 表。

**关注新作**：定时、Web 手动和 CLI 的 `following_novels` 都走 `sync_following_updates`，查询公开和私密 `/v1/novel/follow`。单范围常规页预算为 `max_pages_per_run` 限制在 3–20 页内（未设取 6）；锚点核验正好用尽预算时可再取一页，总上限仍是 20。先写入 `following_feed_pending` 再下载，最新优先；下载预算为 `max_items_per_run`，未设取 60。分页失败不删除积压，明确鉴权失败或限流则停止后续范围和下载。

| 新作指标 | 判断方法 |
|---|---|
| `feed_pages` / `feed_history_pages` | 前者统计取回的列表页；后者只计推进历史的页，不把首页、锚点重验或回退重走当成净新增。 |
| `feed_pending` / `feed_backlog` | 前者是数据库剩余下载条目，含延后重试；后者是列表尚未追平。两者不必同时非零。 |
| `feed_resumed` / `feed_anchor_resets` | 成功验证旧锚点或发现锚点失配的次数。失配时保留深层进度，用前一锚点或已验证浅层重新连接。 |
| `feed_<scope>_offset` / `feed_<scope>_recovery_offset` / `feed_<scope>_completed_at` | 分别表示保留进度、回退验证位置和追平时间。首页插入也能让 offset 变大，不能单靠它计算历史进度。 |

旧 `sync_following_novels()` 是兼容调用，不是三种标准入口。`following_max_novels_per_author` 不控制新作流或作者备份。main 忽略旧配置 `auto_sync_following_novels_users_limit` 和 `initial_manual_only`，保存设置时保留 YAML 中的原值。合并写作分支前需核对该分支的作者轮转调用。

**作者历史**：`user_backup` 按 `user_backup_users_per_run` 分批（默认 5 位），整批复用登录；为续页作者留名额，同时轮转其他作者。定时每位每轮最多 2 页，成功处理完页才推进 `user_backup_page`。`user-backup <id>` 走 `user_backup:<id>` 独立单作者路径，使用 `user_backup_max_pages_per_run`（未设兜底 200），保留每 7 天重新全量校验的语义。

- `history_enumerated` 是翻到末页，`history_verified` 是目录核验通过，`history_complete` 还要求无正文缺口。v3 游标记录有序 ID 摘要；单页可直接核验，跨页要求连续两次完整遍历摘要一致。`history_verification_pending`、`more_pages` 表示待对账或续页，旧水位不作为已核验凭据。
- 已核验目录 30 天内免去重复全量枚举；正文缺口单独延期 7 天重试，不需要重新枚举目录。`history_missing_bodies` 是跨轮缺口，`pages_read` 是本轮列表页数；`authors_with_more_pages`、`resumed_users` 用于看续跑。每批旧正文复查最多 10 篇，和系列复查独立计数。
- `authors_ever_enumerated`、`authors_enumerated_30d`、`authors_verified_30d`、`authors_complete_at_last_scan` 分别是曾到末页、近 30 天到末页、近 30 天核验通过、最近核验时正文齐全的作者数。分母是当前关注 `users_total`。本轮成功不代表全库已完整，更不是远端原子快照。

### 3.3 订阅系列

`sync/subscribed_series.py` 按 `subscribed_series_visit` 的尝试时间轮转；它不证明目录完整。`series_sync_limit` 限制本轮实际尝试的系列数，不是发生变化的系列数；`series_processed` 包含跳过的近期已删系列，`deleted_deferred` 单列且不占请求配额。`series_synced` 统计有章节写入的系列。追更名单不可用时可依本地订阅继续，但必须报告 `watchlist_unavailable`。

追更网页清单单独计时，相邻请求按 `min(3 秒, delay_seconds_between_pages)` 限速，支持取消。系列详情、章节和其他 App API 保留各自的请求间隔。

1. 自动追更与系列状态巡检共用 `KNOWN_DELETED_SERIES_RECHECK_DAYS = 7`。近期已确认的 `deleted` / `suspended` 暂缓；Web 或 CLI 手动追更传 `force_recheck=True`，不绕开正文失败冷却。新鲜详情确认正常或明确删除时更新状态，明确删除也会清零未知详情失败连击。连续 5 次无法取得有效详情才报 `series_detail_unavailable`，不要把它解释成已确认限流。
2. `series_max_pages_per_run` 留空跟随全局页数。`sync/series_pages.py` 验证章节 ID、分页、数量和顺序；跨轮保留 `series_pages_v1`，必要时再核对摘要。目录未核验完整前不覆盖已知顺序；相同总数不能证明未换章。`series_pages_pending` 是正常续页；无效分页、请求失败才报 `truncated_series` 和原因。
3. `sync/series_inventory.py` 批量读取章节归属、来源与复查年龄。完整目录可补登记缺失的 `subscribed_series` 来源；库中归属不符时重新核对详情，不凭目录强写关系。`series_membership_repairs` 统计已修复项；仍不一致的记 `series_membership_pending`，延后一天核验。
4. 先补本轮发现的新章，再跨本轮访问的系列按最久未成功检查优先复查旧正文，每轮最多 10 篇。`body_rechecks` 是实际复查次数，`oldest_body_check_days` 是有效在追目录内旧正文的最大检查年龄。`archive_rescan_days` 只规定何时成为候选，不保证在指定天数内全库覆盖。明确不可取的章节 7 天后再试。

**多页目录复用**：仅通过 YAML 的 `sync.series_inventory_reuse_days` 设置，默认 `0` 关闭，最多 7 天。开启后仍读取系列首页。只有上次成功的多页目录未过期、没有未完成的分页、系列正常且仍在追、声明总数和首页 ID 顺序及续页游标一致、本地章节归属与正文和所需附件检查通过时，才复用后续目录。手动强制检查、缺件、首次同步、分页出错后均走完整流程。复用不会刷新完整核验时间，也不取消旧正文轮转。相同总数且仅后续页变化的换章，要等下次完整核验才会发现，排期或失败可能进一步推迟发现。

`series_inventory_verified` 和 `series_inventory_reused` 分别统计完成核验与复用的目录数。`series_page_requests` 统计系列首页与后续页的调用，不含追更清单、单章详情和底层网络重试。

### 3.4 状态检查、熔断与退避

三个状态任务走 `jobs/services.py:_process_status_items`，按 `last_checked_at` 最久优先（未检查优先），不复用 UI 列表排序。`novel_status` 默认一批 800 个，`series_status` 最多 300 个，`series_status_remaining` 表示仍待轮转的合格系列。近期已确认删除的小说、系列暂缓 7 天，统计 `deleted_recheck_deferred`；取消收藏检测也跳过近期已确认删除的作品，记 `skipped_known_deleted`。

`unknown` 不覆盖原状态；检查时间用于轮转，确认时间用于冷却。兼容旧记录时取 `coalesce(last_confirmed_at,last_checked_at)`，不要以一次未判定的巡检延长已有确认结论。已知删除或暂停再次命中只增加 `confirmed_missing`，既不增加也不清空新删除连击。

| 条件 | 本轮处理 |
|---|---|
| 连续 15 个 `unknown` | 疑似限流，`aborted_reason=rate_limited`，停止检查。 |
| 连续 30 个新出现的删除或停用 | `suspicious_missing_streak`。新判定先暂存，遇到非缺失状态或本轮正常结束才发布；被熔断或取消时，不发布仍在暂存的这一串，记 `unconfirmed_missing`。 |
| 明确认证失败 | 状态任务可重新登录一次并重试当前项；仍失败报 `auth_failed`。上游临时不可用不是凭据失效。 |

收藏、关注新作、系列和作者备份遇到明确限流时应退出本轮，不把账号级故障累计为作品失败。普通作品抓取连续失败 3 次后冷却 3 天，首次入库前的 ID 也持久退避；成功后清零。明确不可取的 `content_unavailable` 与普通失败分开，维护页或未知错误不能当作作品已删除。

## 3.5 partial 终态与分批轮转

`jobs/outcome.py:task_outcome` 是 Web 持久日志和 CLI 共用的结果判定。**`partial` 不是 `JobStatus` 的第四个终态**。先处理 `FAILED` / `CANCELLED`；只有正常收尾才按以下顺序检查外层统计：

1. `aborted_reason`、`truncated`、`failed`、`failed_users`、`failed_assets`、`partial_result` 任一非空或非零，结果为 `partial`。即使同时存在 `rotation_pending` 也不例外。
2. 仅有 `incomplete` 且没有 `rotation_pending`，结果为 `partial`。
3. 其余为 `succeeded`。计划内分批的 `incomplete + rotation_pending`、`remaining`、`users_remaining` 或单独的 `budget_exhausted` 不代表错误。统计嵌套在子任务时，调用方须将真正的失败原因提升到外层。

例如定时备份还有下一页可以算本轮成功；同样的轮次只要有一篇下载失败，就要显示“部分完成”。推荐达到正常请求预算可发布已有候选；有部分查询或候选异常时须报告 `search_errors`。

## 3.6 任务优先级与让位（`web/managers.py`）

`_collect_due_tasks` 按优先级、逾期时长、任务名排序，每次只取队首。P1 收藏，P2 追更，其他注册的定时任务 P3；等待中的作品分析和个人画像为 P4。槽被占用导致**提交失败**时，P1 / P2 / P3 分别延后 60 / 120 / 300 秒再试，和任务已执行后的业务错误分开处理。

`preemptible=True` 仅用于可恢复任务：关注新作、三类状态检查、作者备份、统计偏好增量分析。调度线程每 5 秒检查是否有更高优先级任务到点。允许让位时，经 `_request_yield` 走协作取消，日志为 `cancelled`，600 秒后尝试续跑。追更虽有断点，仍不让位；推荐保持整批发布。

`_may_preempt` 同时检查 6 小时冷却和最多连续 2 次让位。正常续跑通常落在冷却内，不会一启动又被取消。让位标记仅在已经提交后消费，不能让提交失败清零连续计数。修改阈值要同时检查 `tests/test_preemption_guardrails.py`。

**两道护栏的关系**

`SCHEDULER_PREEMPT_RETRY_SECONDS`（600 秒）小于 `SCHEDULER_PREEMPT_COOLDOWN_SECONDS`（6 小时），因此让位后第一次恢复会先经过冷却检查，正常不会立刻再次让位。`SCHEDULER_MAX_CONSECUTIVE_PREEMPTIONS` 限制冷却期过去后仍连续被让位的任务。调整其中一项时须同时复核另两项及该用例。

首次真正启用调度时，从近 7 天每类最多 50 条自动任务日志查找最近的 `succeeded` 或 `partial` 完成时间。间隔任务按完成时间加间隔恢复；cron 任务对比最近一个已过时刻，错过多个时刻也只补一次。无历史不补跑。逾期任务先留 60 秒启动宽限，再每隔 60 秒错峰；实际执行仍由优先级和槽占用决定。

## 4. 新增 task_type 的步骤

1. 在 `jobs/services.py` 或领域模块实现任务，接收 `settings`、`reporter`、`stop_requested` 和必要的 `params` / `claim_finalization`。明确区分取消、真实失败和计划内轮转。
2. 在 `jobs/tasks.py:execute_task` 注册分派；Web 专属业务任务另走 `run_web_task`。在 `jobs/registry.py:TASKS` 声明标签、别名、优先级和可让位性；确认 `web/utils.py:_job_spec`、`_scheduler_job_spec` 的类型与任务名一致。
3. 按需接入 CLI、Web 协调器或定时器。定时设置须同步修改 `SyncSettings`、`load_settings`、`SettingsManager` 的保存与分区、示例配置和前端设置页。涉及接口时更新 [API 契约](frontend-api-contract.md) 和 [页面说明](frontend-pages.md)。
4. 补充回归：正常收尾、中途取消、终态发布互斥、跨轮恢复、错误上提、手动和定时入口差异。先运行相关文件，再跑全套：

```bash
python -m pytest -q tests/test_jobs_runner.py tests/test_jobs_tasks.py tests/test_scheduler_priority.py
python -m pytest -q tests/test_cron_validation.py tests/test_preemption_guardrails.py tests/test_recommendation_scheduling.py
python -m pytest -q tests/test_bookmark_sweep.py tests/test_following_updates.py tests/test_series_inventory.py
python -m compileall -q src
python -m pytest -q
```

## 5. auto_sync 配置矩阵（interval-hours 与 cron）

普通定时任务要求 `sync.auto_sync_enabled` 和任务自己的 `*_enabled` 同时开启。时区由 `auto_sync_timezone` 决定，未配置为 `UTC`。非空 cron 优先，留空使用 `*_interval_hours`；设置 API 拒绝非法时区和非空非法 cron。手改 YAML 绕过校验后，无效时区回退 UTC，cron 无法计算时回退间隔。更改设置后由 `refresh_changed_schedules` 重算受影响的计划。

### 5.1 代码默认值和任务元数据

`jobs/registry.py:TASKS` 生成 `JOB_LABELS`、`TASK_LABELS`、`SCHEDULER_TASK_CONFIGS`、`SCHEDULER_TASK_TYPE_ALIASES`。表中是**没有相应配置键时**的默认值；全局开关默认关闭。修改默认值时同时检查 `SyncSettings`、`load_settings` 和 Web 保存回落值，不能把示例时刻写成代码默认值。

| 调度名 | P | 可让位 | 单项开关 | 间隔（小时） | cron 默认 |
|---|---|---|---|---|---|
| `bookmarks` | 1 | 否 | 开 | 6 | 空 |
| `subscribed_series` | 2 | 否 | 开 | 6 | 空 |
| `following_list` | 3 | 否 | 开 | 24 | 空 |
| `following_novels` | 3 | 是 | 开 | 6 | 空 |
| `user_status` | 3 | 是 | 开 | 6 | 空 |
| `novel_status` | 3 | 是 | 开 | 6 | 空 |
| `series_status` | 3 | 是 | 开 | 6 | 空 |
| `user_backup` | 3 | 是 | 关 | 24 | 空 |
| `pending_deletion_detection` | 3 | 否 | 开 | 12 | 空 |
| `preference_analyze` | 3 | 是 | 关 | 12 | `15 7,19 * * *` |
| `recommendation_run` | 3 | 否 | 关 | 24 | `0 11 * * *` |

`bookmarks`、`following_list` 的实际任务字符串分别为 `bookmark`、`following_users`；取消检测使用 `auto_sync_pending_detection_*` 设置。查询历史日志时要用归一化的任务名。

### 5.2 示例 cron 与调度核对

[示例配置](../config/config.yaml.example) 使用 `Asia/Seoul`（KST）。它是建议排布，**不是生产运行记录**。全局开关默认关闭，作者备份、偏好分析和推荐还需开启各自的单项开关。

| 任务 | 示例 cron | 计划时刻（KST） |
|---|---|---|
| `bookmarks` | `20 0,4,8,12,16,20 * * *` | 每 4 小时的第 20 分钟 |
| `subscribed_series` | `40 1,13 * * *` | 01:40、13:40 |
| `following_list` | `30 10 * * *` | 10:30 |
| `following_novels` | `0 3,9,15,21 * * *` | 03:00、09:00、15:00、21:00 |
| `user_status` | `30 6 */2 * *` | 按日字段步进，06:30 |
| `novel_status` | `0 5,17 * * *` | 05:00、17:00 |
| `series_status` | `30 18 */2 * *` | 按日字段步进，18:30 |
| `user_backup` | `20 3 * * *` | 每天 03:20，最多 5 位作者 |
| `pending_deletion_detection` | `30 12 * * *` | 12:30 |
| `preference_analyze` | `15 7 * * *` | 每天 07:15，一批 |
| `recommendation_run` | `0 11 * * *` | 每天 11:00 |

`*/2` 是每月日字段步进，不保证跨月精确相隔 48 小时。计划时刻不是开始或完成承诺。实际延迟需结合 `selected by priority`、`submit failed`、`yielded` 等日志查看。核对示例可运行 `python -m pytest -q tests/test_cron_validation.py`，核对部署则使用其实际时区和配置预览下次执行时间。

### 5.3 偏好分析、关键词清洗与定时推荐

`preference_analyze` 定时每次只跑 1 批，批大小默认 200。传统统计增量累积；`mode=current_archive` 在独立临时库重算，完成后原子发布。默认画像在分析期间被修改时拒绝覆盖。作品分析和个人画像学习有各自的业务存储，不会被统计重算覆盖。

`ai/keyword_cache.py:refresh_keywords` 是统计画像中的**可选步骤**，不是独立 cron。至多取前 80 个关键词和 40 个标签。配置签名相同且输入相同或变化很小，7 天内复用成功结果；同一输入和配置失败后退避 6 小时。失败或未配置时优先沿用已有精炼词，没有则使用本地统计词。重置或统计范围变化不套用旧缓存。查看 `keyword_clean_status`、`keyword_clean_ms`、`keyword_clean_count`，不要把缓存命中或未启用当成一次模型调用。

`recommendation_run` 定时任务先检查默认画像，归档超过 14 天无反馈的未读推荐。剩余待阅读达到 200 时，返回 `skipped_reason=recommendation_backlog`，不搜索。否则轮换查询，每轮最多 8 条查询、24 次计入预算的请求、600 秒运行预算，最多新增 `min(40, 200 - backlog)` 条。预算在任务边界检查，并不强杀正在进行的请求。Web 手动推荐不使用这套定时库存和预算限制。

仅定时推荐跨轮复用同账号的系列字数。完整取完目录、章节数与声明一致且每章字数有效时，统计随推荐结果在同一事务发布，36 小时内有效，所有账号合计最多保留 512 个系列。手动推荐实时查询。`network_requests` 包括搜索和系列翻页的尝试，`series_cache_hits` 计跨轮命中；`search_ms`、`series_ms`、`score_ms`、`publish_ms` 分别记录搜索、系列统计、评分和发布阶段的毫秒数，合计不等于整轮墙钟时间。

没有可搜索词时记 `no_search_queries`。查询或候选部分失败时保留可用结果并标记 `partial`；全部已执行查询均失败则任务失败。发布前领取 `FinalizationClaim`，在事务中再次校验画像、屏蔽和学习依据，结果与推荐轮次终态一起写入。取消或发布失败不写本轮新条目。

### 5.4 上线后的自然轮次验收

在安装好项目的源码目录中运行 `python scripts/summarize_task_logs.py /path/to/redacted-library.db --days 14`，可汇总已有 SQLite 副本的自动任务记录。窗口按 UTC 计算，支持 1 至 90 天。脚本通过只读连接查询 `task_logs`，过滤手动执行和未注册任务，不查询日志正文、账号或小说内容。

`runs` 为记录数，`status_counts` 保留日志终态。`runs_without_action` 单列明确跳过或推荐因库存、无检索词而未检索的轮次，已经包含在记录数中。偏好分析复用关键词不会算作整轮跳过。`last_stats` 只显示最近一条记录中的已知指标，`invalid_stats` 记录非空但无法解析为对象的次数。没有记录时，运行数为零，最近时间和平均耗时为空。日志的实际保留期会限制可统计范围。

`runs_with_backlog` 按轮计算有待处理量、库存或历史积压的记录。`runs_with_rotation_pending` 只计明确标记 `rotation_pending` 的记录。两者可重叠，正常轮转也会有剩余量。取消检测的 `bookmark` 和 `series` 分开保留计数，`total_checked` 指差集候选数。无候选时仍可能读取了完整远端清单。

记录当前配置的时区、下次执行时间与实际开始时间。提交前任务槽被占用时没有新任务记录，需对照服务日志和前一任务的结束时间。先看是否等待任务槽、让位或恢复，再对比相同范围内的工作量、耗时与失败原因。按既定排期观察，不为验收强制全量重跑。

| 调度任务 | 观察什么 | 发现异常时先核对什么 |
| --- | --- | --- |
| `bookmarks` | 公开、私密收藏各自的断点和本地缺件修复 | 某一范围长期无进展时，核对共享预算、起始范围轮换及失败页 |
| `subscribed_series` | 新章入库、`deleted_deferred`、`series_page_requests` 与旧章复查 | 先区分清单不可用、续页和正文缺口。目录复用默认关闭，开启后另看 `series_inventory_reused` |
| `following_list` | 公开和私密名单是否均完成刷新 | 刷新失败时核对上次完整快照时间，避免将缺页误判为取消关注 |
| `following_novels` | `feed_history_pages`、`feed_backlog` 和 `feed_pending` | 历史仍积压但下载队列已空时，看锚点回退与有效续页情况 |
| `user_status` | 可用关注名单、实际检查人数与未判定结果 | 缺少可信名单时检查 `following_snapshot_unavailable`，不要扩大到全库用户 |
| `novel_status` | 最久未查作品的轮转、暂缓数与新删除连续段 | 区分近期已确认删除、未知结果和真实请求失败 |
| `series_status` | `series_status_remaining`、`deleted_recheck_deferred` | 核对状态确认时间，避免把暂缓复查当作遗漏 |
| `user_backup` | `authors_verified_30d`、`users_total`、`history_missing_bodies` | 翻到末页后仍需核对摘要与正文。多页作者另看 `resumed_users` |
| `pending_deletion_detection` | 失败页、重新出现的作品及待处理数 | 残缺清单不得新增差集候选。人工操作前核对保留与删除数，预览过期就重新读取 |
| `preference_analyze` | 新增样本、`keyword_clean_status`、`keyword_clean_ms` | 区分未启用、缓存命中、失败退避和模型实际耗时 |
| `recommendation_run` | `expired_items`、`backlog`、`network_requests`、`saved` 与反馈 | 先看是否触发库存门槛和预算，再看搜索、系列统计、评分和发布各阶段耗时 |
