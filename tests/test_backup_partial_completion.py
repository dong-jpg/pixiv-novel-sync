from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pixiv_novel_sync.jobs import quick_sync, services
from pixiv_novel_sync.jobs.manager import JobManager
from pixiv_novel_sync.jobs.models import JobSource, JobSpec, JobStatus
from pixiv_novel_sync.jobs.runner import JobRunner
from pixiv_novel_sync.jobs.tasks import execute_task
from pixiv_novel_sync.settings import PixivSettings, Settings, StorageSettings, SyncSettings
from pixiv_novel_sync.storage_db import Database
from pixiv_novel_sync.sync.author_history import AuthorHistoryCursor
from pixiv_novel_sync.sync_engine import BookmarkNovelSyncService, SyncAuthFailed
from pixiv_novel_sync.sync.following_snapshot import save_following_snapshot
from pixiv_novel_sync.webapp import _task_log_status_for_stats


@pytest.fixture
def backup_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = Settings(
        pixiv=PixivSettings(
            refresh_token="", access_token=None, proxy=None,
            timeout=30, verify_ssl=True, user_id=99,
        ),
        sync=SyncSettings(
            enabled=True, initial_manual_only=False, download_assets=False,
            write_markdown=True, write_raw_text=True, bookmark_restricts=["public"],
            max_items_per_run=None, max_pages_per_run=None,
            delay_seconds_between_items=0, delay_seconds_between_pages=0,
        ),
        storage=StorageSettings(
            public_dir=tmp_path / "public", private_dir=tmp_path / "private",
            db_path=tmp_path / "backup.db",
        ),
    )
    db = Database(settings.storage.db_path)
    try:
        db.init_schema()
        db.conn.execute("INSERT INTO users(user_id, name, raw_json) VALUES(1, 'test', '{}')")
        save_following_snapshot(db, 99, [SimpleNamespace(id=1)])
        save_following_snapshot(db, 99, [], "private")
    finally:
        db.close()
    case = SimpleNamespace(
        settings=settings, failed_ids=set(), novel_count=5, visited=[],
        stopped=False, cancel_id=None, interrupt=False, on_cancel=None,
        logs=[], rebuilds=[],
    )
    api = SimpleNamespace(
        user_novels=lambda **kwargs: SimpleNamespace(
            novels=[SimpleNamespace(id=n, title=str(n)) for n in range(1, case.novel_count + 1)],
            next_url=None,
        ),
        parse_qs=lambda value: None,
    )

    def sync_inner(self, novel_id, novel, restrict, download_assets,
                   write_markdown, write_raw_text, source_type, source_key):
        case.visited.append((int(source_key), novel_id))
        if novel_id == case.cancel_id:
            case.stopped = True
            if case.on_cancel is not None:
                case.on_cancel()
            if case.interrupt:
                raise InterruptedError("Task stopped by user")
        if novel_id in case.failed_ids:
            raise RuntimeError("simulated transient novel failure")
        return {"novels": 1, "skipped": 0, "assets_downloaded": 0}

    def rebuild(db, reporter=None):
        case.rebuilds.append(True)
        return {}

    # Only isolate network/content I/O and derived-catalog work. Keep the real
    # error wrapper, user backup, scheduled aggregation, database and Runner.
    monkeypatch.setattr(services, "_login", lambda settings, **kwargs: api)
    monkeypatch.setattr(BookmarkNovelSyncService, "_sync_novel_inner", sync_inner)
    monkeypatch.setattr(services, "_rebuild_rescue_catalog", rebuild)
    monkeypatch.setattr(quick_sync, "_rebuild_rescue_catalog", rebuild)
    case.reporter = SimpleNamespace(
        add_log=lambda level, message: case.logs.append((level, message)),
        update_progress=lambda **kwargs: None,
    )
    return case


def run_backup(case, entry):
    kwargs = {"reporter": case.reporter, "stop_requested": lambda: case.stopped}
    if entry == "direct":
        return services.run_user_backup_task(case.settings, 1, **kwargs)
    return quick_sync.run_scheduled_user_backup(case.settings, **kwargs)


def test_author_cursor_rejects_invalid_pages_without_advancing(backup_case):
    db = Database(backup_case.settings.storage.db_path)
    try:
        cursor = AuthorHistoryCursor(db, 99, 1)
        cursor.advance(0, [1], 30)
        saved = db.get_watermark("user_backup_page", "99:1")
        for offset, ids, next_offset in [(0, [2], None), (30, [2, 2], None), (30, [False], None), (30, [], 60)]:
            with pytest.raises(ValueError, match="invalid author page"):
                cursor.advance(offset, ids, next_offset)
            assert cursor.offset == 30 and cursor.digest == saved["pass_digest"]
            assert not cursor.enumerated
            assert db.get_watermark("user_backup_page", "99:1") == saved
    finally:
        db.close()


def test_author_cursor_mismatch_stops_before_processing_page(backup_case, monkeypatch):
    def mismatched_cursor(db, owner, author):
        cursor = AuthorHistoryCursor(db, owner, author)
        cursor.offset = 30
        return cursor

    monkeypatch.setattr(services, "AuthorHistoryCursor", mismatched_cursor)
    result = services.run_user_backup_task(backup_case.settings, 1, scheduled_owner=99)
    assert result["aborted_reason"] == "upstream_error_page"
    assert not result["history_enumerated"] and not backup_case.visited


def test_scheduled_backup_resumes_third_page_and_retries_failed_page(backup_case, monkeypatch):
    offsets = []

    def user_novels(*, user_id, offset=0):
        offsets.append(offset)
        return SimpleNamespace(novels=[SimpleNamespace(id=offset + 1)], next_url=str(offset + 1) if offset < 2 else None)

    api = SimpleNamespace(user_novels=user_novels, parse_qs=lambda url: {"offset": url, "user_id": "1"} if url else None)
    monkeypatch.setattr(services, "_login", lambda settings, **kwargs: api)
    first = run_backup(backup_case, "scheduled")
    assert first["authors_with_more_pages"] == 1 and first["rotation_pending"]
    assert _task_log_status_for_stats(first) == "succeeded"
    assert backup_case.logs[-1][0] == "info"
    assert "本轮作者备份完成（轮转待继续）" in backup_case.logs[-1][1]
    backup_case.failed_ids = {3}
    second = run_backup(backup_case, "scheduled")
    assert second["failed"] == 1 and _task_log_status_for_stats(second) == "partial"
    assert second["authors_with_more_pages"] == 1
    backup_case.failed_ids.clear()
    third = run_backup(backup_case, "scheduled")
    assert third["resumed_users"] == 1 and third["authors_with_more_pages"] == 1
    assert offsets == [0, 1, 2, 2]
    run_backup(backup_case, "scheduled")
    fifth = run_backup(backup_case, "scheduled")
    assert fifth["resumed_users"] == 1 and not fifth["authors_with_more_pages"]
    assert offsets == [0, 1, 2, 2, 0, 1, 2]


def test_scheduled_backup_rejects_cross_author_or_repeated_offset(backup_case, monkeypatch):
    for next_query in ({"offset": "1", "user_id": "2"}, {"offset": "0", "user_id": "1"}):
        api = SimpleNamespace(user_novels=lambda **kwargs: SimpleNamespace(novels=[], next_url="next"),
                              parse_qs=lambda url: next_query)
        monkeypatch.setattr(services, "_login", lambda settings, **kwargs: api)
        result = run_backup(backup_case, "scheduled")
        assert _task_log_status_for_stats(result) == "partial"
        assert result["pages_read"] == 1


def test_history_enumeration_records_unavailable_ids_without_claiming_complete(backup_case, monkeypatch):
    from pixiv_novel_sync.pixiv_fetch import PixivFetchError

    def unavailable(self, *args, **kwargs):
        raise PixivFetchError("content_unavailable")

    monkeypatch.setattr(BookmarkNovelSyncService, "_sync_novel_inner", unavailable)
    stats = services.run_user_backup_task(backup_case.settings, 1, scheduled_owner=99)
    assert stats["history_enumerated"] and not stats["history_complete"]
    assert stats["unavailable_count"] == 5 and stats["incomplete"]
    db = Database(backup_case.settings.storage.db_path)
    try:
        checkpoint = db.get_watermark("user_backup_page", "99:1")
        assert checkpoint["completed_at"] and checkpoint["unavailable_ids"] == [1, 2, 3, 4, 5]
    finally:
        db.close()


def test_scheduled_history_skips_completed_authors_and_reconciles_after_thirty_days(backup_case):
    from datetime import datetime, timedelta, timezone

    first = quick_sync.run_scheduled_user_backup(backup_case.settings, include_private=True)
    second = quick_sync.run_scheduled_user_backup(backup_case.settings, include_private=True)
    assert first["authors_enumerated_30d"] == 1
    assert first["authors_ever_enumerated"] == first["authors_complete_at_last_scan"] == 1
    assert second["pages_read"] == 0
    db = Database(backup_case.settings.storage.db_path)
    try:
        db.update_watermark("user_backup_page", {"completed_at": (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()}, "99:1")
    finally:
        db.close()
    assert quick_sync.run_scheduled_user_backup(backup_case.settings, include_private=True)["pages_read"] == 1


def test_backup_summary_does_not_claim_all_authors_complete(backup_case):
    backup_case.settings.sync.user_backup_users_per_run = 1
    db = Database(backup_case.settings.storage.db_path)
    try:
        save_following_snapshot(db, 99, [SimpleNamespace(id=1), SimpleNamespace(id=2)])
    finally:
        db.close()
    result = quick_sync.run_scheduled_user_backup(
        backup_case.settings, reporter=backup_case.reporter, include_private=True,
    )
    assert _task_log_status_for_stats(result) == "succeeded"
    summary = backup_case.logs[-1][1]
    assert "本轮作者备份完成" in summary
    assert "近30天目录核验 1/2 位作者" in summary
    assert "最近核验正文齐全 1/2 位作者" in summary
    assert "全量备份完成" not in summary


def test_backup_summary_keeps_content_gap_during_cooldown(backup_case, monkeypatch):
    from pixiv_novel_sync.pixiv_fetch import PixivFetchError

    def unavailable(self, *args, **kwargs):
        raise PixivFetchError("content_unavailable")

    monkeypatch.setattr(BookmarkNovelSyncService, "_sync_novel_inner", unavailable)
    first = quick_sync.run_scheduled_user_backup(
        backup_case.settings, reporter=backup_case.reporter, include_private=True,
    )
    assert _task_log_status_for_stats(first) == "partial"
    quiet = quick_sync.run_scheduled_user_backup(
        backup_case.settings, reporter=backup_case.reporter, include_private=True,
    )
    assert quiet["pages_read"] == 0
    assert _task_log_status_for_stats(quiet) == "succeeded"
    level, summary = backup_case.logs[-1]
    assert level == "info"
    assert "本轮作者备份完成（轮转待继续）" in summary
    assert "近30天目录核验 1/1 位作者" in summary
    assert "最近核验正文齐全 0/1 位作者" in summary
    assert "正文待补 5 篇" in summary


def test_history_reconciliation_keeps_last_completed_observation(backup_case, monkeypatch):
    first = services.run_user_backup_task(backup_case.settings, 1, scheduled_owner=99)
    assert first["history_complete"]
    db = Database(backup_case.settings.storage.db_path)
    try:
        original = db.get_watermark("user_backup_page", "99:1")["completed_at"]
        api = SimpleNamespace(user_novels=lambda **query: SimpleNamespace(novels=[SimpleNamespace(id=1)], next_url="more"),
                              parse_qs=lambda url: {"offset": 30})
        backup_case.settings.sync.user_backup_max_pages_per_run = 1
        result = services.run_user_backup_task(backup_case.settings, 1, scheduled_owner=99, api=api)
        assert result["resumed"] is False and not result["history_enumerated"]
        checkpoint = db.get_watermark("user_backup_page", "99:1")
        assert checkpoint["last_enumerated_at"] == original
        assert checkpoint["completed_at"] is None and checkpoint["last_archive_complete"]
    finally:
        db.close()


def test_failed_first_page_retries_without_starving_other_authors(backup_case, monkeypatch):
    backup_case.settings.sync.user_backup_users_per_run = 1
    db = Database(backup_case.settings.storage.db_path)
    try:
        save_following_snapshot(db, 99, [SimpleNamespace(id=1), SimpleNamespace(id=2)])
    finally:
        db.close()
    requests = []

    def user_novels(*, user_id, offset=0):
        requests.append((user_id, offset))
        return SimpleNamespace(novels=[SimpleNamespace(id=user_id)], next_url="next" if not offset else None)

    api = SimpleNamespace(user_novels=user_novels, parse_qs=lambda url: {"offset": 30} if url else None)
    monkeypatch.setattr(services, "_login", lambda settings, **kwargs: api)
    backup_case.failed_ids = {1}
    first = run_backup(backup_case, "scheduled")
    assert requests == [(1, 0)]
    assert first["authors_with_more_pages"] == 1
    assert _task_log_status_for_stats(first) == "partial"
    run_backup(backup_case, "scheduled")
    run_backup(backup_case, "scheduled")
    assert requests == [(1, 0), (1, 0), (2, 0), (2, 30)]


def test_cold_backup_shares_one_login_with_list_and_authors(backup_case, monkeypatch):
    db = Database(backup_case.settings.storage.db_path)
    try:
        db.update_watermark("following_public:99", {})
    finally:
        db.close()
    logins = []
    api = SimpleNamespace(
        user_following=lambda **query: SimpleNamespace(user_previews=[SimpleNamespace(id=1), SimpleNamespace(id=2)], next_url=None),
        user_novels=lambda **query: SimpleNamespace(novels=[], next_url=None),
        parse_qs=lambda url: None,
    )

    def login(settings, **kwargs):
        logins.append(settings)
        return api

    monkeypatch.setattr(services, "_login", login)
    result = run_backup(backup_case, "scheduled")
    assert result["users_total"] == result["pages_read"] == 2
    assert logins == [backup_case.settings]


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_backup_auth_failure_does_not_continue_to_next_author(backup_case, monkeypatch, entry):
    db = Database(backup_case.settings.storage.db_path)
    try:
        save_following_snapshot(db, 99, [SimpleNamespace(id=1), SimpleNamespace(id=2)])
    finally:
        db.close()
    requests = []

    def user_novels(**query):
        requests.append(query)
        return {"error": {"message": "invalid_grant"}}

    monkeypatch.setattr(services, "_login", lambda settings, **kwargs: SimpleNamespace(user_novels=user_novels))
    if entry == "direct":
        with pytest.raises(SyncAuthFailed):
            run_backup(backup_case, entry)
    else:
        result = run_backup(backup_case, entry)
        assert result["aborted_reason"] == "auth_failed"
        assert _task_log_status_for_stats(result) == "partial"
    assert requests == [{"user_id": 1}]


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_four_successes_then_one_failure_marks_backup_partial(backup_case, entry):
    backup_case.failed_ids = {5}
    result = run_backup(backup_case, entry)

    assert result["novels"] == 4
    assert result.get("failed", 0) == 1
    assert result["incomplete"] is True
    assert result["aborted_reason"] == "novel_backup_errors"
    assert result["stopped"] is False
    assert result.get("failed_users", 0) == 0
    assert _task_log_status_for_stats(result) == "partial"
    assert backup_case.logs[-1][0] == "warning"
    assert backup_case.visited == [(1, n) for n in range(1, 6)]


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_all_successful_novels_keep_successful_terminal_state(backup_case, entry):
    result = run_backup(backup_case, entry)

    assert result["novels"] == 5
    assert result.get("failed", 0) == 0
    assert not result.get("incomplete")
    assert not result.get("aborted_reason")
    assert result["stopped"] is False
    assert _task_log_status_for_stats(result) == "succeeded"
    assert backup_case.logs[-1][0] == "success"


def test_scheduled_backup_sums_failed_novels_across_users(backup_case):
    db = Database(backup_case.settings.storage.db_path)
    try:
        db.conn.execute("INSERT INTO users(user_id, name, raw_json) VALUES(2, 'test', '{}')")
        save_following_snapshot(db, 99, [SimpleNamespace(id=1), SimpleNamespace(id=2)])
    finally:
        db.close()
    backup_case.failed_ids = {5}

    result = run_backup(backup_case, "scheduled")

    assert result["novels"] == 8
    assert result.get("failed", 0) == 2
    assert result["failed_users"] == 0
    assert result["incomplete"] is True
    assert result["aborted_reason"] == "novel_backup_errors"
    assert _task_log_status_for_stats(result) == "partial"


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_cancel_before_backup_does_not_count_failure(backup_case, entry):
    backup_case.stopped = True
    result = run_backup(backup_case, entry)

    assert result["stopped"] is True
    assert result.get("failed", 0) == 0
    assert result.get("failed_users", 0) == 0
    assert not result.get("incomplete")
    assert backup_case.visited == []
    assert backup_case.rebuilds == []


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
@pytest.mark.parametrize("interrupt", [False, True])
def test_real_runner_cancellation_wins_over_backup_completion(backup_case, entry, interrupt):
    manager = JobManager()
    task_type = "user_backup:1" if entry == "direct" else "user_backup"
    job = manager.submit(JobSpec(source=JobSource.CLI, task_types=[task_type]))
    backup_case.cancel_id = 4
    backup_case.interrupt = interrupt
    backup_case.on_cancel = lambda: manager.request_cancel(job.job_id)

    result = JobRunner(
        manager, lambda kind, context: execute_task(kind, backup_case.settings, context),
    ).run(job.job_id)

    assert result.status == JobStatus.CANCELLED
    assert result.stats.get("failed", 0) == 0
    assert result.stats.get("failed_users", 0) == 0
    assert backup_case.visited == [(1, n) for n in range(1, 5)]
    assert backup_case.rebuilds == []


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_cancelled_backup_keeps_prior_nonfatal_failure_count(backup_case, entry):
    manager = JobManager()
    task_type = "user_backup:1" if entry == "direct" else "user_backup"
    job = manager.submit(JobSpec(source=JobSource.CLI, task_types=[task_type]))
    backup_case.failed_ids = {5}
    backup_case.novel_count = 6
    backup_case.cancel_id = 6
    backup_case.on_cancel = lambda: manager.request_cancel(job.job_id)

    result = JobRunner(
        manager, lambda kind, context: execute_task(kind, backup_case.settings, context),
    ).run(job.job_id)

    assert result.status == JobStatus.CANCELLED
    assert result.stats.get("failed", 0) == 1
    assert result.stats["incomplete"] is True
    assert result.stats.get("failed_users", 0) == 0
    assert backup_case.rebuilds == []


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
@pytest.mark.parametrize(
    ("novel_count", "failed_ids", "expected_failure"),
    # 比例阈值只在处理满 USER_BACKUP_FAILURE_MIN_SAMPLE 本后才判：第 11 本失败时 3/11 > 20%
    [
        (15, {1, 2, 11}, "3/11"),
        (50, set(range(41, 51)), "10/50"),
        (20, {1, 2, 3}, "3/10"),
    ],
    ids=["ratio-threshold", "absolute-threshold", "ratio-crossed-on-success"],
)
def test_existing_failure_thresholds_still_abort_user(
    backup_case, entry, novel_count, failed_ids, expected_failure,
):
    backup_case.novel_count = novel_count
    backup_case.failed_ids = failed_ids
    if entry == "direct":
        with pytest.raises(RuntimeError, match=expected_failure + " novels failed"):
            run_backup(backup_case, entry)
    else:
        result = run_backup(backup_case, entry)
        assert result["failed_users"] == 1
        assert result["incomplete"] is True
        assert result["aborted_reason"] == "user_backup_errors"
        assert result["stopped"] is False
        assert _task_log_status_for_stats(result) == "partial"
    assert len(backup_case.visited) == int(expected_failure.split("/")[1])
    assert backup_case.rebuilds == []


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_failure_ratio_at_exactly_twenty_percent_does_not_abort(backup_case, entry):
    backup_case.novel_count = 10
    backup_case.failed_ids = {1, 2}

    result = run_backup(backup_case, entry)

    assert len(backup_case.visited) == 10
    assert result["novels"] == 8
    assert result["failed"] == 2
    assert result.get("failed_users", 0) == 0
    assert result["aborted_reason"] == "novel_backup_errors"


def test_archived_skips_do_not_pad_failure_ratio_sample(backup_case, monkeypatch):
    backup_case.novel_count = 25
    backup_case.failed_ids = {6, 7, 8}
    db = Database(backup_case.settings.storage.db_path)
    try:
        db.conn.executemany(
            """INSERT INTO novels(
                novel_id, user_id, title, visible, restrict_value, x_restrict,
                text_length, total_bookmarks, total_views, tags_json, raw_json, meta_hash
            ) VALUES (?, 1, 'archived', 1, 'public', 0, 0, 0, 0, '[]', '{}', 'hash')""",
            [(novel_id,) for novel_id in range(1, 6)],
        )
        services._mark_full_refresh(db, 1)
    finally:
        db.close()
    monkeypatch.setattr(
        BookmarkNovelSyncService, "_archive_complete_on_disk",
        lambda self, novel_id, download_assets: novel_id <= 5,
    )

    with pytest.raises(RuntimeError, match="3/10 novels failed"):
        run_backup(backup_case, "direct")

    assert backup_case.visited == [(1, n) for n in range(6, 16)]
    assert backup_case.rebuilds == []


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_cancel_during_last_item_does_not_mark_full_refresh(backup_case, entry):
    backup_case.cancel_id = backup_case.novel_count
    assert backup_case.settings.sync.delay_seconds_between_items == 0

    result = run_backup(backup_case, entry)

    assert result["stopped"] is True
    assert backup_case.visited == [(1, n) for n in range(1, 6)]
    assert backup_case.rebuilds == []
    db = Database(backup_case.settings.storage.db_path)
    try:
        assert not services._load_full_refresh_marks(db)
    finally:
        db.close()


class _ErrorPageApi:
    """第一页正常、第二页回 {"error": {...}} 的假 api（A14-01 场景）。"""

    def __init__(self, first_page_novels):
        self.first_page_novels = first_page_novels
        self.calls = 0

    def user_novels(self, **query):
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(
                novels=list(self.first_page_novels),
                next_url="page-2",
            )
        return {"error": {"message": "temporary page failure"}}

    def parse_qs(self, value):
        return {"user_id": 1, "offset": 5} if value == "page-2" else None


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_upstream_error_page_marks_backup_partial_not_success(backup_case, entry, monkeypatch):
    """A14-01：错误页曾被 getattr(result, "novels", []) 当成空页记成功。"""
    novels = [SimpleNamespace(id=n, title=str(n)) for n in range(1, 6)]
    error_api = _ErrorPageApi(novels)

    # fixture 已 mock _sync_novel_inner / 目录重建；这里只把 api 换成错误页版本
    monkeypatch.setattr(services, "_login", lambda settings, **kwargs: error_api)

    if entry == "direct":
        result = run_backup(backup_case, entry)
        # 第一页的 5 本正常同步；错误页不算任何一本失败，但必须标 partial
        assert result["novels"] == 5
        assert result.get("failed", 0) == 0
        assert result["incomplete"] is True
        assert result["aborted_reason"] == "upstream_error_page"
        assert _task_log_status_for_stats(result) == "partial"
        assert any(level == "error" for level, _ in backup_case.logs)
    else:
        # 调度路径：users 表只有 user 1，错误页同样要聚合为 partial
        result = run_backup(backup_case, entry)
        assert result["novels"] == 5
        assert result["incomplete"] is True
        assert result["aborted_reason"] == "upstream_error_page"
        assert _task_log_status_for_stats(result) == "partial"


@pytest.mark.parametrize("entry", ["direct", "scheduled"])
def test_early_single_failure_does_not_abort_the_whole_user(backup_case, entry):
    """审查「user_backup 失败比例阈值没有最小样本」：以前第 1 本失败就是 1/1 > 20%，
    整个用户中止，在轮转里被跳过一整圈。现在样本不足时只记失败，其余照常备份。"""
    backup_case.novel_count = 5
    backup_case.failed_ids = {1}

    result = run_backup(backup_case, entry)

    assert backup_case.visited == [(1, n) for n in range(1, 6)]
    assert result["novels"] == 4
    assert result.get("failed", 0) == 1
    assert result.get("failed_users", 0) == 0
    assert result["incomplete"] is True
    assert result["aborted_reason"] == "novel_backup_errors"
    assert _task_log_status_for_stats(result) == "partial"
