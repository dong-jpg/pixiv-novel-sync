# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Current capabilities, test baseline and deployment boundaries: [docs/STATUS.md](docs/STATUS.md). The only active development plan is [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md). Keep current guides and contracts updated; do not create audit, deployment, acceptance or completion reports. Historical material is available from Git.

> **分支分工**：长期仅维护 `main` 与 `ai-writing`。main 包含书库全部功能、共享 AI 配置与关键词清洗、作品全文分析、个人偏好学习、全库自动分析和 NAS / Docker 本地部署；ai-writing 合并 main 后额外提供创作项目 / 章节 / 向导 / 蒸馏 / 检索 / 成人润色。共享修复先进入 main，再合并到 ai-writing，禁止用旧写作分支整树覆盖 main。迁移保留存量写作表及通用 owner/idempotency 列。11-12 偏好学习扩展已覆盖旧的个人画像 OUT 决策，详见统一需求 §12.6。

## Commands

```bash
python -m pip install -e ".[test]"  # in a Python 3.10+ virtual environment
pixiv-novel-sync web-token-ui  # Flask UI on http://127.0.0.1:5010 (--host/--port to override)
```

On first setup copy `.env.example` to `.env` and `config/config.yaml.example` to `config/config.yaml` without overwriting existing files. Put global `--config` (default `config/config.yaml`) and `--env-file` before the subcommand. The first four commands below use `JobRunner`; only `succeeded` returns 0. `sync-bookmarks` bypasses the runner but uses the same result classifier.

| Command | Notes |
|---|---|
| `sync [tasks...]` | no args → `build_default_task_list(settings)` from the `sync_*` toggles |
| `status-check [tasks...]` | no args → `user_status novel_status series_status` |
| `pending-deletion-detection` | `pending_deletion_detection` |
| `user-backup <user_id>` | `user_backup:<id>` |
| `sync-bookmarks` | bypasses the pipeline; calls `run_bookmark_sync` directly |
| `auth-check` | validates Pixiv credentials, prints JSON |
| `db-stats` | prints `db.export_stats()` |
| `backup-db <destination>` | creates and verifies a new SQLite snapshot |
| `verify-backup <snapshot>` | checks a temporary copy, optionally against `--sha256`; does not load the live configuration |
| `db-space` | estimates storage usage without editing or vacuuming the database |
| `archive-audit` | offline archive inspection; read-only by default. `--verify-assets` checks stored hashes. Path repair requires `--repair-paths --backup <new-path>` together |
| `web-token-ui` | runs the Flask app |

`sync` fills an empty task list in `run_job_command`. For `status-check`, preserve `set_defaults(tasks=None)` and `default=argparse.SUPPRESS`: `build_job_spec_from_args` treats `None`, not an empty list, as the request for all three checks.

Tests (`testpaths=tests`, `pythonpath=src` in `pyproject.toml`):

```bash
python -m pytest -q tests/test_jobs_runner.py tests/test_jobs_tasks.py
python -m pytest -q tests/test_bookmark_sweep.py tests/test_following_updates.py tests/test_series_inventory.py
python -m pytest -q tests/test_scheduler_priority.py tests/test_cron_validation.py tests/test_recommendation_scheduling.py
python -m compileall -q src
python -m pytest -q
```

`tests/conftest.py` has an autouse fixture that points `PIXIV_DB_PATH` / `PIXIV_PUBLIC_DIR` / `PIXIV_PRIVATE_DIR` at a tmp dir and clears `DASHBOARD_TOKEN` / `ENV_PATH`, so tests never touch real data — rely on it rather than mocking paths. `tests/test_test_isolation.py` fails if that isolation regresses, including if a test leaks a scheduler thread.

Run the affected files first, then the suite. Several runtime cases use Node (including `tests/test_pixiv_markup_runtime.cjs`); check the skipped tests when `node` is absent from `PATH`. For userscript edits also run `node --check userscripts/pixiv-rescue.user.js` and `python -m pytest -q -k rescue`. After editing README or active docs, run `python -m pytest -q tests/test_main_readme_branding.py tests/test_ai_model_docs.py tests/test_rescue_userscript_install.py` (see `docs/INDEX.md`).

There is no configured formatter. `compileall` checks syntax, not undefined names. `tests/test_static_undefined_names.py` checks names using `symtable`; `python -m pyflakes src` is an optional additional check when installed separately, not part of the test extra.

```bash
python -m pip wheel --no-deps . -w dist             # wheel
python scripts/verify_wheel.py dist/pixiv_novel_sync-*.whl   # installed route/resource checks; --writing on ai-writing
```

`setup.py` points setuptools' `build_base` at a fresh temp directory for every build, so a stale `build/lib` left by another checkout can no longer be re-packed into the wheel (`tests/test_wheel_contents.py` covers this). `verify_wheel.py` then rejects a wheel whose file list or bytes differ from `src/`, which is how a contaminated artifact is caught before install.

## Architecture

Package lives under `src/pixiv_novel_sync/`. CLI entry point is `cli.py:main`; the web server is a single Flask app built by `webapp.py:create_app`.

### Two independent job systems

Do not conflate them:

| | Sync / preference jobs | AI generation jobs |
|---|---|---|
| Orchestration | `jobs/` — `JobManager` + `JobRunner` | `ai/model_router.py` + `ai/services/core.py` route jobs |
| State | in-memory `JobState`, mirrored into `task_logs` | persisted in `ai_jobs` (owner token, candidate snapshot, 30-min deadline) |
| Transport | poll `GET /api/dashboard/sync/status` | main 的统一调用与业务检查点；旧 `/continue` 返回 409，写作分支有独立继续流程 |
| Concurrency | one running Job per `JobManager` (`BoundedSemaphore(1)`) | route jobs have their own ownership and idempotency rules; a parent business task can still hold the shared slot |

`GET /api/dashboard/logs?category=sync|ai` projects two separate tables into a common view. The scheduler periodically trims both using `sync.task_log_retention_days` (default 14). `webapp.py:_prune_stats_for_log` caps the persisted `task_logs.stats_json` at 8 KB and records dropped fields in `_pruned`; in-memory `JobState.stats` is not pruned. `JobManager(max_logs=500)` keeps the beginning and end of long logs. Store resumable state in the domain tables, not in these logs.

### Sync job pipeline

All non-AI background work flows through one pipeline, whether triggered from CLI, web, or the scheduler:

```
JobSpec (source, job_type, task_types, params)
  → JobManager.submit()  → JobState
  → JobRunner.run(job_id) → calls executor per task_type
  → execute_task(task_type, settings, context)  # jobs/tasks.py dispatches by string task_type
```

`jobs/models.py` defines `JobStatus`, `JobSource`, `JobType`, `JobSpec`, `JobState`. Task types are plain strings (`"bookmark"`, `"following_novels"`, `"user_status"`, …) dispatched inside `execute_task`; an unregistered string raises `RuntimeError`. `jobs/registry.py:TASKS` is the shared source for labels, scheduler aliases, priorities and preemption. Adding a task still requires its dispatcher, settings fields and `web/utils.py:_job_spec` type mapping; follow `docs/JOB_SYSTEM.md` §4 and the registration tests.

Two protocols in `jobs/manager.py` are easy to break:

- **Cooperative cancellation.** Tasks poll `stop_requested()` (derived from `manager.is_cancel_requested(job_id)` via the `context` dict) and raise `InterruptedError`; `JobRunner` converts that into `CANCELLED`. Never `time.sleep()` a whole rate-limit delay — sleeps are chunked and poll for cancel, via `rate_limiter.cancellable_sleep` (raises), `jobs/services._sleep_with_cancel` (returns bool), or `sync_engine._sleep_with_progress_cancel` (polls through the progress callback) depending on what the call site has in hand. `tests/test_sync_engine_incremental.py::test_sync_engine_sleep_calls_are_routed_through_cancellable_helper` greps `sync_engine.py` and fails on any raw `time.sleep(` outside those helpers, and a companion test fails if a broad `except Exception` swallows the `InterruptedError`. The grep reads only `sync_engine.py`; the loops that moved into `sync/` follow the rule by convention, with no test behind it.
- **`FinalizationClaim`.** Before committing terminal side effects a task calls `context["claim_finalization"]()`; `request_cancel` is refused while a claim is open, and a lost claim turns the job into `CANCELLED` instead. This is what makes "cancel" and "finish" mutually exclusive rather than racy.

Web uses `_check_shared_admission` twice around creation of the `task_logs` row, then `_run_shared_web_job` and `_persist_shared_job_result` to execute and mirror the terminal state. `shared_admission_snapshot()` distinguishes active and waiting jobs. Ordinary direct submissions need an idle manager. A scheduled job may precede a lower-priority waiting head when nothing is active. Web sync routes use `WorkAnalysisCoordinator.request_sync`; while P4 `work_analysis` or `preference_summarize` occupies the slot, sync can queue in priority order (up to 8 waiting). `reserve_shared_start` reserves the slot for the queue head; a terminal job may not have released it yet. The CLI builds its own `JobManager`, so it is not excluded by Web's slot.

`jobs/outcome.py:task_outcome` classifies a normally finished job for Web logs and CLI. Truthy `aborted_reason`, `truncated`, `failed`, `failed_users`, `failed_assets` or `partial_result` means **`partial`**. `incomplete` alone is also partial unless paired with `rotation_pending` for planned continuation. Rotation never masks real failures. Lift nested failures to the outer stats; `remaining` or `budget_exhausted` alone is not an error. `partial` is not a new `JobStatus`; preserve `FAILED` and `CANCELLED` as terminal runner states.

Check `jobs/tasks.py` before assuming manual and scheduled runs differ:

| Task | `JobSource.SCHEDULER` | Manual / CLI |
|---|---|---|
| `following_novels` | `sync_following_updates`: public and private `/v1/novel/follow` feed | same feed; no author rotation |
| `subscribed_series` | defer recently confirmed deleted/suspended series for 7 days | Web and CLI pass `force_recheck=True` for series details, not body cooldowns |
| `recommendation_run` | expire stale unread items, skip at 200 remaining, then apply scheduled budgets | Web can request a run without those scheduled limits |

Backups split by task string: `user_backup` uses `jobs/quick_sync.py:run_scheduled_user_backup` for a rotating batch (default 5 authors, up to 2 pages per author in scheduled history mode). `user_backup:<id>` (CLI `user-backup`) runs `jobs/services.py:run_user_backup_task` for one author and retains the 7-day full-refresh policy.

The actual Pixiv work sits below this layer. `sync_engine.py:BookmarkNovelSyncService` is the facade that holds the API client, database, file storage, settings and cancel hook; most loops now live in `sync/` as functions that take the service as their first argument (`subscribed_series.py`, `following_updates.py`, `author_history.py`, `series_pages.py`, and the page validators in `pages.py` / `bookmark_pages.py`). `pixiv_fetch.py` owns single-novel fetching, normalization and validation (`fetch_novel` / `validate_novel`, see `docs/PIXIV_FETCH_BOUNDARY.md`). `jobs/services.py` (status checks, single-author backup) and `jobs/quick_sync.py` (bookmarks, scheduled backup rotation) own the per-task loops and adapt them to the job `context`.

### Rate limiting, circuit breakers, and resumability

`rate_limiter.py:RateLimiter.wait()` is a **minimum-interval spacer, not a token bucket** — it sleeps only the remainder of `delay_seconds_between_pages` since `_last_request_time`, with no jitter and no backoff. Exponential backoff lives separately in `sync/utils.py:retry_on_pixiv_error` (`min(base_delay * 2**attempt, 60.0)` for 429s, flat delay for network errors), which `sync/utils.py:apply_pixiv_retry_patch` monkey-patches onto the eight `pixivpy3` methods in `RETRY_PATCHED_METHODS` (idempotent; called from both `jobs/services.py:_login` and `BookmarkNovelSyncService.__init__`) — a new API call is unprotected unless its name is added to that tuple. When `auth.py:PixivAuthManager.login()` has attached `api._pixiv_reauthenticate`, the same patch renews the token at most once per login (rejecting a different account) and retries the call after an auth-failure response. pixivpy access tokens expire after about an hour with no auto-refresh, which is why long rounds used to die at +3600 s. `Retry-After` is parsed for AI providers and the wait is `min(60, max(2**attempt, retry_after or 0))`. Pixiv retries do not parse `Retry-After`.

Any `stats["aborted_reason"]` turns a green job amber. It is an open set of short codes (`following_snapshot_unavailable`, `watchlist_unavailable`, `fetch_failed`, `user_backup_errors`, …); the circuit breakers produce these:

- subscribed-series sync (`sync/subscribed_series.py`) trips at 5 consecutive unknown detail failures (`MAX_CONSECUTIVE_DETAIL_FAILURES`) → `"series_detail_unavailable"`; explicit rate limits or authentication failures stop the round immediately;
- status checks trip at `MAX_CONSECUTIVE_UNKNOWN = 15` → `"rate_limited"`, or `MAX_CONSECUTIVE_MISSING = 30` → `"suspicious_missing_streak"` (`jobs/services.py:_process_status_items`);
- an OAuth failure gets one re-login per status-check task (`_make_reauth_handler`) and then aborts with `"auth_failed"`; sync loops raise `SyncAuthFailed` / `SyncRateLimited` (`SyncAccountError` subclasses carrying `.code`) to end the round instead of burning the remaining items.

A coherent series deletion resets the detail-failure streak. In status checks a known deletion increments `confirmed_missing` without advancing or resetting the new-missing streak. Buffer new missing verdicts until a non-missing response or normal completion; never publish the trailing `unconfirmed_missing` streak on cancellation or a circuit break. Rotate by `last_checked_at` (novels default 800, series up to 300); use `coalesce(last_confirmed_at,last_checked_at)` for the 7-day deletion cooldown so an unknown response does not refresh an existing confirmation. Three consecutive ordinary novel fetch failures trigger a 3-day backoff, including IDs not yet in `novels`. `content_unavailable` is separate: do not treat maintenance, account failures or transport errors as deletion.

The per-novel write path compares `meta_hash`, `text_hash` and structured series membership. `sync/archive_page.py` batches archive checks but must retain disk checks and local TXT/Markdown restoration. Try missing images at their stored URLs first; on failure refresh the novel once and avoid redownloading the same failed URL in that attempt. Do not revive the removed `sync-check` preflight. Keep these `sync_watermarks` independent:

| `sync_type` | Written by | Meaning |
|---|---|---|
| `bookmark_sweep_v1:<owner>:<scope>` | `sync/rescan.py` | per-scope continuation for initial backfill, head bursts, failed pages and periodic refresh |
| `following_feed:<owner>:<scope>` | `sync/following_updates.py` | verified head, anchor, deep cursor and optional recovery cursor; persist discovered IDs separately in `following_feed_pending` |
| `subscribed_series_visit` (key = series ID) | `sync/subscribed_series.py` | visit order, not a completeness claim; fresh detail verdicts can also update series status |
| `series_pages_v1` (key = series ID) | `sync/series_pages.py` | continuation and order verification; only publish a complete, validated ID inventory |
| `user_backup_page` (key = `owner:author`) | `sync/author_history.py:AuthorHistoryCursor` | v3 cursor with a running digest of every listed ID; `history_verified` needs a single-page listing or two consecutive full passes with the same digest |
| `user_backup_rotation_v2` | `run_scheduled_user_backup` | next author in the rotation and authors with pages left |

`following_list` publishes complete public/private snapshots (36 h reuse, independent 50-page safeguard); incomplete listings must not replace them. For the feed, distinguish `feed_pages` from net `feed_history_pages`, and `feed_backlog` (listing) from `feed_pending` (downloads). A moving head or revalidated anchor is not history progress. Preserve the deep cursor on anchor mismatch. The legacy `sync_following_novels()` author scanner and its per-author quota are not used by normal Web, CLI or scheduled new-works jobs.

Bookmarks share an item budget across public/private and alternate the starting scope when it is 1. `bookmark_max_pages_per_run` and `series_max_pages_per_run` independently fall back to `max_pages_per_run`; disabling `archive_rescan_days` does not discard initial bookmark backfill. `series_sync_limit` counts attempted series, not changed series. Check IDs and files even if counts match; prioritize new chapters, then recheck up to 10 oldest eligible bodies across the visited series. `series_pages_pending` is normal continuation; a malformed page is not.

For author history, distinguish enumeration, verification and body completeness. `authors_enumerated_30d`, `authors_verified_30d` and `authors_complete_at_last_scan` use the current `users_total` as denominator. Revisit verified listings after 30 days; retry outstanding `history_missing_bodies` separately after 7 days. The scheduled batch has its own 10-body refresh budget. The single-author page cap `user_backup_max_pages_per_run` defaults to 200, not the shared cap. See `docs/JOB_SYSTEM.md` §3 for the exact counters.

The optional `series_inventory_reuse_days` defaults to 0 and is capped at 7. Never advance `observed_at` on reuse. Require a successful previous multi-page check, a matching head, count and first cursor, intact files and chapter ownership. A continuation or manual check bypasses reuse.

### Storage

One `Database` class (`storage_db.py`) composes domain mixins on top of `DatabaseConnection`: library, synchronization, recommendations, rescue, reading progress, authentication, shared AI, work analysis, preference learning and library analysis. The business SQLite file (`data/state/pixiv_sync.db`) includes the `novel_fts` FTS5 index. Tables created by `ai-writing` — drafts / documents / profiles / prompt templates / adult polish — survive in existing databases; `init_schema()` on main never drops them.

- **Connections are thread-local** (`storage/connection.py`): WAL, `busy_timeout=30000`, `foreign_keys=ON` per connection. Writes go through `db.transaction()` (`BEGIN IMMEDIATE`, safely nestable); grouped reads use `db.read_transaction()`. `close()` bumps a generation counter so other threads rebuild rather than reuse a closed handle. Instances are short-lived: construct → `prepare_schema(db)` → work → `close()` in a `finally`. `prepare_schema` calls `ensure_schema()`, which runs `init_schema()` only once per process per absolute DB path (`Database._schema_ready_paths`; `_reset_schema_ready_cache()` is the test hook), because re-running every migration on each web request held the write lock.
- **Migrations are idempotent DDL re-run on every `init_schema()`** — no version table, no migration files. Add a column by extending the relevant `_migrate_*` method in `storage/schema.py` with a `PRAGMA table_info` guard plus `ALTER TABLE ... ADD COLUMN`. `init_schema()` deliberately does *not* clean stale `running` task logs (concurrent web requests would kill live jobs); `create_app` calls `fail_stale_task_logs()` once at startup instead.

`storage_files.py` owns the on-disk library: `{public,private}/authors/{user_id}_{safe_name}/novels/{novel_id}_{sha256(title)[:12]}`. All file writes are atomic (tmp + `os.replace`); config writes use `web/utils.py:_atomic_write_yaml` and secrets use `utils_env.py:secure_atomic_write`.

### Settings

`settings.py:load_settings(config_path, env_path)` merges `config/config.yaml` with environment variables — **env vars always override YAML**. Returns a `Settings` dataclass (`pixiv`, `sync`, `storage`, `log_level`, `dashboard_token`); it is `slots=True` but *not* frozen, and a few call sites do mutate it (e.g. backfilling `settings.pixiv.user_id` after login). Most scheduling knobs live in `SyncSettings` as `auto_sync_*` fields: each task has both `*_interval_hours` and `*_cron`, with cron taking priority and evaluated in `auto_sync_timezone` (default UTC). Copy `.env.example` → `.env` and `config/config.yaml.example` → `config/config.yaml` to start; `.env.example` is the authoritative list of env vars. Two credentials drive different APIs: `PIXIV_REFRESH_TOKEN` for the App API, and `PIXIV_WEB_COOKIE` for the web watchlist (`sync/watchlist.py`, `www.pixiv.net/ajax/watch_list/novel`) that lists subscribed series. If the cookie is set but the watchlist cannot be read completely, the round falls back to the subscriptions stored in the DB and reports `watchlist_unavailable`.

The web layer never calls `load_settings` directly — `web/managers.py:SettingsManager` caches it and `save_sync_settings` validates cron expressions before writing YAML back.

### Web app assembly and auth

`create_app` attaches routes to one Flask app using `register_*_routes` functions. `web/library.py` owns library reads and `web/settings_routes.py` owns settings pages, saves and cron previews. The factory supplies the settings save callback so schedule refresh stays with the scheduler. These registration functions share one URL map and one set of before/after hooks.

Auth is a single `@app.before_request` gate (`webapp.py:_check_auth`), which any new route inherits automatically:

- `DASHBOARD_TOKEN` acts as the login password; success sets a session cookie. Unset token ⇒ loopback-only, and any request carrying proxy headers is rejected outright unless `DASHBOARD_TRUST_PROXY=1` (with `DASHBOARD_TRUSTED_PROXY_HOPS` deciding which `X-Forwarded-For` entry is trusted — counted from the right).
- Mutating methods (`POST`/`PUT`/`PATCH`/`DELETE`) require a matching `X-CSRF-Token` header or `csrf_token` form field.
- `/api/rescue/v1/*` is exempt from the whole gate; it authenticates separately with a bearer rescue token plus its own rate limiter in `rescue_web.py`. Unauthenticated API calls answer `401`, page requests redirect.
- With a token set, `/api/auth/login`, `/api/csrf-token`, `/api/health` (the Docker healthcheck) and `/static/` skip the login check, and an unauthenticated `GET /` or `/dashboard` renders the script-free guest page `library_entry.html` instead of redirecting.

**Both authenticated and tokenless loopback requests enforce CSRF.** Tokenless mode also validates Host and proxy trust. Authenticated sessions have persisted IDs, fixed expiry and a credential version, so rotating the password invalidates old sessions. Frontend code must use `window.csrfFetch` from `base.html` for every mutating request and read failures through `window.errorText`; the gate's error body uses `error` / `detail`. Tests must exercise both authentication modes.

Keep one Web process: `_scheduler_registry_key` and Werkzeug reloader checks prevent duplicate schedulers only inside their intended process lifecycle. On startup the scheduler restores completed automatic runs (`succeeded` or `partial`) from `task_logs`, staggers overdue tasks and catches up at most one missed cron slot. Due jobs are ordered by priority then overdue time. `jobs/registry.py:TASKS` defines priority and preemption. Only resumable tasks may yield; `subscribed_series` and `recommendation_run` remain non-preemptible. Check the retry and anti-starvation rules in `docs/JOB_SYSTEM.md` §3.6 before changing `web/managers.py`.

Do not confuse `config/config.yaml.example` with the absence of configuration. The example uses `Asia/Seoul`: daily author backup at 03:20 KST (up to 5 authors), preference analysis at 07:15 and recommendations at 11:00, all individually disabled. Code defaults use UTC, a 24-hour backup interval with no cron, preference cron `15 7,19 * * *` and recommendation cron `0 11 * * *`. The ordinary scheduler master switch defaults off; independent automatic work analysis can still need its scheduling loop.

The rescue flow (`rescue_web.py`) pairs with `userscripts/pixiv-rescue.user.js`; keep endpoint changes compatible with `tests/test_rescue_userscript.py`. The catalog is a denormalized projection. Use targeted refreshes for source changes, overrides and deletions. Task finalization checks for catalog input changes or an unfinished rebuild; the `series_catalog_dirty` watermark protects interrupted series updates. Do not force an unconditional full rebuild on every no-op sync. The scheduler also initializes a missing catalog. Until initialization, catalog lists can return `CatalogNotReadyError` (503); by-ID lookup evaluates live.

Two eligibility rules are easy to get wrong because they look like they belong to the same subsystem but don't. First, the catalog normally **excludes anything with a `pending` row in `pending_deletions`**: unbookmarking / unsubscribing writes only that row (it neither clears the `bookmark_*` `sources` rows nor flips `series.is_subscribed`), so an item the user removed themselves *and* that Pixiv took down cannot masquerade as a retained bookmark. A manual `include` override beats this exclusion and still requires complete readable content. `confirmed` applies the user-confirmed source removal. Chapters with other sources remain untouched; confirming a series only unlinks protected chapters. `restored` records a deliberate local keep; it lasts until the corresponding source is reliably observed again, which clears the old mark. A pending *series* also keeps its chapters out of the catalog unless a chapter has its own `bookmark_*` source. `personal_relation` distinguishes a deliberate bookmark/subscription from a bulk scan. `get_rescue_novel` / `get_rescue_series` remain available by ID independent of catalog eligibility.

### Pixiv authentication

Tokens come from Pixiv's OAuth PKCE flow in `oauth_helper.py:OAuthManager`: `create_task` mints state plus an S256 challenge, `exchange_code` POSTs to `oauth.secure.pixiv.net/auth/token` with the well-known Android client credentials, and `save_to_env` is the **single** function that persists the result — it upserts `PIXIV_REFRESH_TOKEN` into `.env` at mode 0o600 and also mutates `os.environ`. `.env` is the only persistence point; `auth.py:PixivAuthManager` reads the token and never writes a rotated one back. `redirect_uri` is always the fixed Pixiv-registered value. The legacy `/oauth/start`, `/oauth/callback` and `/oauth/sync-callback/{task_id}` routes have been removed from the current main worktree. Create OAuth tasks through `/api/token-jobs`; the real input paths are pasting the callback URL or pasting the token. Playwright is declared in `pyproject.toml` but imported lazily and fully optional: auto-login only runs when `PIXIV_USERNAME`/`PIXIV_PASSWORD` are set, and a missing browser degrades to an error string. Note that token responses are redacted to `has_refresh_token` (asserted by `tests/test_webapp_security.py`), so any UI that gates on a plaintext `refresh_token` field will misreport a successful login.

### Preferences and recommendations

Everything here is plain dicts and SQL aggregation — there are no dataclasses in this subsystem, and the two task types (`preference_analyze`, `recommendation_run`) ride the same `JobSpec`/`JobRunner` pipeline as sync.

`preferences.py:PreferenceAnalyzer.analyze_incremental()` commits each batch to `preference_term_counts`, `preference_accumulator` and `preference_analyzed_novels`. The scheduler requests one batch (default 200 novels). `rebuild_profile_from_accumulator()` reads the top terms; `analyzer.build_profile()` incorporates refined keywords and saved negative preferences are merged before publication. `mode=current_archive` uses `preference_statistics.py:CurrentArchiveRebuild` and a private scratch database. Publish only after a finalization claim and a check that the existing default profile has not changed.

`ai/keyword_cache.py:refresh_keywords` optionally calls `AIWritingService.clean_keywords` during analysis, not as a separate cron task. Reuse a successful result for up to 7 days with the same configuration and unchanged or near-identical terms. Back off 6 hours after the same fingerprint fails. Prefer previous refined keywords, otherwise local terms; do not reuse another scope's cache after a reset. Inspect `keyword_clean_status`, `keyword_clean_ms` and `keyword_clean_count` rather than assuming every analysis called a model.

Scheduled recommendations require the default profile. Archive unread, unreviewed items older than 14 days, skip searches at 200 remaining, otherwise rotate up to 8 queries with a 24-request / 600-second budget and save at most `min(40, 200 - backlog)` items. Scheduled limits do not apply to manual runs. `search_errors` reports partial queries/candidates without discarding useful results; all attempted queries failing is a failed run. `RecommendationService.run()` buffers `pending_items`, claims finalization and rechecks profile, mutes and learning signals in the publishing transaction. Cancellation or publication failure leaves no newly generated items. Mutes precede scoring; never materialize lazy `archived_novel_ids` as a library-wide set.

`work_analysis/` analyzes archived works. `preference_learning/` builds versioned profiles from valid reports and explicit feedback; `storage/library_analysis.py` manages cumulative authorizations. Learned profiles require explicit activation for recommendations. Text, membership or feedback changes invalidate stale evidence. Rebuilding conventional statistics must not overwrite the learning layer.

### Frontend

Use the optional `.[browser]` extra for browser login; `.[test]` also installs Playwright. For `static/js/*.js`, update every template reference to `?v=` plus the first 12 hex characters of SHA-256 after normalizing CRLF to LF. Run `python -m pytest -q tests/test_browser_bootstrap.py` to check the hashes and cache policy.

There is no JS build step for users and no `package.json`. Templates in `templates/` are server-rendered Jinja; the pinned Vue 3.4.38 global build and its MIT license ship in `static/vendor/`. `base.html` loads it from the same server with a content-versioned URL and SRI; preserve the upstream bytes through `.gitattributes` and package both files in the wheel. Vue apps mount in-page. Because Vue owns `{{ }}`, Jinja's variable delimiters are remapped to `{[ ]}` (`app.jinja_env.variable_start_string`). Visual work follows `docs/library-os-style-guide.md`; the `library-*` CSS custom properties and classes in `base.html` / `vue_components.html` are asserted by `tests/test_frontend_library_os.py`. Page logic shared across templates lives in `static/js/*.js` (AI settings, reading-progress sync, work analysis, preference learning), shipped as package data.

HTML responses carry a strict CSP (`webapp.py:_add_security_headers`). Scripts must come from the same origin or carry the per-request nonce, so every inline `<script>` needs `nonce="{[ csp_nonce() ]}"` or the browser silently skips it; `'unsafe-eval'` is allowed only because the Vue global build compiles templates in the browser. `connect-src` and `img-src` are same-origin (plus `data:` / `blob:` for images), so remote covers load through `/proxy/image`. HTML is also served `no-store`.

Tailwind is a **committed, pre-generated stylesheet**, not the Play CDN: `static/css/tailwind.css` (Tailwind v3.4.17, theme in `scripts/tailwind.config.js`, content = `templates/*.html` and `static/js/*.js`). Install and deploy never build it. When you add, change or remove a Tailwind class in a template or `static/js` file, regenerate it yourself, in the same commit:

```bash
python scripts/build_tailwind_css.py          # rewrites tailwind.css and the ?v= hash in base.html
python scripts/build_tailwind_css.py --check  # exit 1 if the committed CSS is stale
```

The script downloads the pinned standalone CLI (a single binary, no Node), checks its SHA-256 against the release's `sha256sums.txt` values hard-coded in the script, and caches it under `~/.cache/pixiv-novel-sync/`; `--cli PATH` / `TAILWINDCSS_BIN` points it at an existing v3.4.17 binary for offline use. `tests/test_tailwind_static_css.py` fails when a template class is missing from the CSS, when `?v=` doesn't match the file, or when a template assembles a Tailwind class at runtime (`'bg-' + color`, `` `text-${x}` ``): the CLI only scans source text, so write full literals or add them to `safelist` in the config. Two details are load-bearing. The `<link>` must stay the **last** stylesheet in `<head>` (after `extra_head`), because the Play CDN appended its `<style>` there and equal-specificity utilities win ties against `library-*` rules by coming last. Versioned `/static/…?v=` URLs get `Cache-Control: immutable` from `webapp.py:_cache_versioned_static`; `/static/` is exempt from the login gate because `token_login.html` extends `base.html`.

Pixiv body markup (`[newpage]`, `[chapter:]`, `[[rb:]]`, `[[jumpuri:]]`, …) has two implementations of one grammar: `templates/pixiv_markup.html` for the reader and `pixiv_markup.py` for EPUB export. They must produce the same tree — `tests/fixtures/pixiv_markup_cases.json` feeds both, and `tests/test_pixiv_markup.py` diffs them on a 3000-case fuzz corpus — so a rule change touches both files in the same commit.

`base.html` is the shared frontend layer, and using it is mandatory rather than conventional: `window.csrfFetch` / `ensureCsrfToken` / `errorText` for every request, and `window.streamSSE(url, options, handlers)` for SSE (it replaced the near-identical hand-rolled `getReader` loops; `dashboard_logs.html` moved over too, and the one survivor, the model-catalog sync in `dashboard_settings_models.html`, keeps its own loop for whitelist filtering and resumable framing). `window.aiApi` holds the shared agent/profile loaders. A template that re-implements any of these is a bug, not a style deviation: the duplicates all read `data.error` only, so `detail`-shaped failures rendered as "请求失败", and every hand-rolled fetch is a chance to miss the CSRF header that only matters in production.

Settings is four first-class pages (`/dashboard/settings/{sync,models,agents,system}`, `dashboard_settings_*.html` plus the shared `dashboard_settings_nav.html`); bare `/dashboard/settings` 302s to `sync`. The old single 124 KB template is gone — test files assert on the new paths, so a further split means migrating those assertions in the same commit. Only `sync` and `system` have field partitions in `web/managers.py:SETTINGS_SECTIONS` (saved via `PUT /api/dashboard/settings/<section>`, which writes only that partition and leaves the rest of the YAML alone); the other two pages configure database-backed AI state through the existing `ai_web.py` endpoints, so `PUT /api/dashboard/settings/models` deliberately 400s. `SETTINGS_SECTIONS` must stay a total partition of `web/utils.py:_settings_to_dict` — a field in no section can never be saved, and `tests/test_settings_sections.py` asserts both directions. The two AI settings pages (`models`/`agents`) share `dashboard_ai_health_band.html`, a read-only config-health banner driven by a zero-network projection (`GET /api/dashboard/ai/health`). (A fifth page, `/dashboard/settings/adult`, exists on the `ai-writing` branch only.)

The AI writing pages (`/dashboard/ai` project list and its chapters/notes subpages, `/dashboard/wizard`, `/dashboard/novels?category=ai`, the AI reader) live on the `ai-writing` branch; main's sidebar has no such entries and those routes 404. Conventions that carried over and still matter for main: `project_id` is injected by the route rather than parsed from `location.search` in JS, and Jinja delimiters stay `{[ ]}` because Vue owns `{{ }}`.

### AI subsystem (`ai/`)

`ai/service.py` exposes the historically named `AIWritingService`, composed on main from `core`, `admin`, `keyword_clean`. Its unified text invocation also serves work analysis and preference learning. Writing, wizard, distillation and adult mixins live on `ai-writing`. Routes in `ai_web.py` use a per-DB-path lazy proxy and reconcile stale jobs / model-sync operations at startup. Closing a service forbids reopening its Provider pool; failed schema setup closes its database connection.

- `ai/providers.py` implements OpenAI-compatible, Anthropic, and xAI adapters. Provider `base_url`s go through `validate_base_url` and are then **DNS-pinned** for the request (`_PinnedHostAdapter`); loopback/private/link-local targets are refused so a decrypted key can never be sent to cloud metadata or an internal host — `PIXIV_AI_ALLOW_PRIVATE_HOSTS=1` opts in to private/loopback for self-hosted models.
- `ai/model_pools.py` + `ai/model_router.py` own ordered candidates, `PromptBudget`, failover, and auditable attempts. Hard ceilings per job: 16 candidate attempts, 32 network requests, 64 resolved candidates, 8 pool nodes. **Business generation must go through `ModelRouter`**; only Provider implementations, Router internals, and the explicit connection test may call `stream_generate()` directly. `tests/test_ai_model_docs.py` walks `ai/` AST-wise and fails on any other call site.
- `ai/model_catalog.py` is the normalization/validation boundary for provider catalogs: `model_key` is an opaque upstream identifier (byte-exact, no NFC/case-folding, control chars rejected), while display names and metadata are NFC-normalized against a whitelist. `ai/model_sync.py` coordinates safe discovery.
- `ai/services/keyword_clean.py` implements optional keyword cleanup; work reports and personal profiles use unified text invocations with `metadata_only` retention, validated evidence, cumulative budgets and business checkpoints. Never route those requests through legacy writing resume or store their full inputs in ordinary job history.
- **Provider API keys are encrypted at rest** using `PIXIV_NOVEL_SYNC_AI_SECRET_KEY`; keep that value stable or saved keys become unreadable.

Generation flows through `ai/services/core.py` (`_start_route_job` → `_stream_route` → `_finish_route_job`). main disables generic job continue; work analysis resumes through its owned checkpoints without resetting cumulative budgets. All jobs run on the deployment host, and AI calls use the configured Provider directly. Remote controller/worker/egress/check-in code and routes have been removed; legacy execution flags are ignored. See `docs/MODEL_ROUTING_GUIDE.md` and `docs/DOCKER.md`.

## Conventions

- Modules start with `from __future__ import annotations`; dataclasses use `slots=True`.
- Code comments and user-facing strings are in Chinese — match the surrounding language. Commit subjects follow `type: subject` (Conventional Commits), Chinese or English.
- Prefer heavy, deferred imports inside functions (as `cli.py` and `jobs/tasks.py` do) to keep CLI startup fast.
- Some tests assert on non-Python files, so behaviour changes can require doc/asset edits to stay green: `test_ai_model_docs.py` (README + `docs/`), `test_frontend_library_os.py` (templates + style guide), `test_rescue_userscript.py` (userscript), `test_deployment_contract.py` (`deploy/systemd/*` vs `scripts/install_server.sh`), `test_recommendation_scheduling.py` (every scheduler task has a web label), `test_sync_engine_incremental.py` (greps sync sources for raw sleeps and for `incomplete` markers without a reason), `test_main_readme_branding.py` (README sections, wording and local links), `test_rescue_userscript_install.py` (install links in README + `docs/RESCUE_USER_GUIDE.md`), `test_tailwind_static_css.py` (template classes vs the committed `tailwind.css`).
- Source-of-truth order when docs disagree (from `docs/UNIFIED_PROJECT_REQUIREMENTS.md` §1.2): code and tests > `README.md` > `docs/frontend-api-contract.md` > `docs/frontend-pages.md` / `docs/library-os-style-guide.md` > this file. `docs/INDEX.md` maps the active guides, designs and plan.
- `docs/AI_ROUTING_DESIGN.md` and `docs/WORK_ANALYSIS_DESIGN.md` preserve current design constraints; `docs/DOCKER.md` owns NAS deployment and migration. The excluded items remain **OUT** in unified requirements §1.3; do not reintroduce `refresh_rescue_entities`, `recommendation_search_plans`, `JobType.RECOMMENDATION_SYNC` or `explanation_source`. Update the single implementation plan and STATUS in place. Writing/adult tasks remain on ai-writing. Keep generated verification output outside tracked documentation.

## Deploy

NAS deployment uses `Dockerfile` and `compose.yaml`: one Waitress process and scheduler, with writable directory mounts for `/app/config` and `/app/data`. App credentials are loaded from `/app/config/.env`, not Compose `env_file`, so saved tokens survive recreation without stale environment overrides. Default UID/GID is 1000; `INSTALL_BROWSER=true` adds Chromium for optional automatic login. The image's entrypoint is `python -m pixiv_novel_sync.container`: it refuses to start without `config/config.yaml`, `config/.env` and a non-empty `DASHBOARD_TOKEN`, probes that the config, DB and archive directories are writable, then `exec`s the normal CLI (`web-token-ui --host 0.0.0.0`); the healthcheck polls `/api/health`. See `docs/DOCKER.md` for migration and network details.

`./deploy.sh` remains the native Linux web deploy entry (venv + Nginx + systemd); `./update.sh` updates that installation. Do not run either for Docker deployments. `scripts/install_server.sh` is legacy timer-based sync only (it installs `deploy/systemd/pixiv-novel-bookmarks.{service,timer}`). `DASHBOARD_TOKEN` must be set for non-localhost access; tokenless loopback mode still enforces Host and CSRF checks.
