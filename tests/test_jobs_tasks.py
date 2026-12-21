from __future__ import annotations

from types import SimpleNamespace

import pytest

from pixiv_novel_sync.jobs.tasks import (
    _build_progress_callback,
    build_default_task_list,
    execute_task,
    merge_stats,
    task_label,
)


@pytest.fixture
def direct_sync_env(tmp_path, monkeypatch):
    created = {}

    class FakeAuthManager:
        def __init__(self, pixiv_settings):
            created["auth"] = self

        def login(self, **kwargs):
            return object(), SimpleNamespace(user_id=123)

    class FakeDatabase:
        def __init__(self, db_path):
            self.rebuild_catalog_calls = 0
            self.closed = False
            created["db"] = self

        def init_schema(self):
            pass

        def rebuild_rescue_catalog(self):
            self.rebuild_catalog_calls += 1
            return {"items": 6, "sources": 7}

        def close(self):
            self.closed = True

    class FakeStorage:
        def __init__(self, settings):
            pass

        def ensure_dirs(self, dirs):
            pass

    class FakeSyncService:
        def __init__(self, api, db, storage, settings):
            created["service"] = self

        def sync_following_lists(self, progress_callback=None):
            return {"users": 1}

        def sync_following_novels(self, **kwargs):
            return {"novels": 2}

        def sync_following_updates(self, progress_callback=None):
            return {"novels": 1, "feed_pages": 2}

        def sync_subscribed_series(self, **kwargs):
            return {"series_synced": 3}

    monkeypatch.setattr("pixiv_novel_sync.auth.PixivAuthManager", FakeAuthManager)
    monkeypatch.setattr("pixiv_novel_sync.storage_db.Database", FakeDatabase)
    monkeypatch.setattr("pixiv_novel_sync.storage_files.FileStorage", FakeStorage)
    monkeypatch.setattr("pixiv_novel_sync.sync_engine.BookmarkNovelSyncService", FakeSyncService)

    settings = SimpleNamespace(
        pixiv=SimpleNamespace(user_id=None),
        storage=SimpleNamespace(
            db_path=tmp_path / "test.db",
            public_dir=tmp_path / "public",
            private_dir=tmp_path / "private",
        ),
        sync=SimpleNamespace(
            series_sync_limit=0,
            auto_sync_following_novels_users_limit=0,
            download_assets=True,
            write_markdown=True,
            write_raw_text=False,
        ),
    )
    return settings, created, FakeDatabase, FakeSyncService


def test_build_default_task_list_uses_sync_settings():
    class Sync:
        sync_bookmarks = True
        sync_following_users = False
        sync_following_novels = True
        sync_subscribed_series = True

    class Settings:
        sync = Sync()

    assert build_default_task_list(Settings()) == ["bookmark", "following_novels", "subscribed_series"]


def test_scheduler_discovers_followed_novels_through_feed(direct_sync_env):
    from pixiv_novel_sync.jobs.models import JobSource, JobSpec, JobState

    settings, created, unused_db, unused_service = direct_sync_env
    job = JobState("feed", JobSpec(JobSource.SCHEDULER, ["following_novels"]))
    result = execute_task("following_novels", settings, {"job": job})
    assert result["feed_pages"] == 2 and result["novels"] == 1
    assert created["db"].closed


def test_task_label_for_known_and_unknown_tasks():
    assert task_label("bookmark") == "收藏小说"
    assert task_label("user_backup:123") == "用户 123 全量备份"
    assert task_label("custom") == "custom"


def test_merge_stats_adds_numbers_and_overwrites_non_numbers():
    total = {"novels": 1, "status": "old"}

    result = merge_stats(total, {"novels": 2, "status": "new", "failed": 1})

    assert result is total
    assert result == {"novels": 3, "status": "new", "failed": 1}


def test_merge_stats_does_not_add_booleans():
    total = {"ok": True}

    result = merge_stats(total, {"ok": True})

    assert result["ok"] is True


def test_merge_stats_overwrites_rescue_catalog_snapshot_values():
    total = {
        "rescue_catalog_items": 2,
        "rescue_catalog_sources": 3,
        "rescue_catalog_duration_ms": 4,
    }

    result = merge_stats(
        total,
        {
            "rescue_catalog_items": 5,
            "rescue_catalog_sources": 6,
            "rescue_catalog_duration_ms": 7,
        },
    )

    assert result == {
        "rescue_catalog_items": 5,
        "rescue_catalog_sources": 6,
        "rescue_catalog_duration_ms": 7,
    }


def test_execute_task_dispatches_bookmark(monkeypatch):
    calls = []

    def fake_run_bookmark_sync(settings, stop_requested=None):
        calls.append((settings, stop_requested))
        return {"novels": 1}

    monkeypatch.setattr("pixiv_novel_sync.jobs.quick_sync.run_bookmark_sync", fake_run_bookmark_sync)
    settings = object()
    manager = object()

    result = execute_task("bookmark", settings, {"manager": manager, "job_id": "job-1"})

    assert result == {"novels": 1}
    assert calls[0][0] is settings
    assert calls[0][1] is not None


def test_execute_task_passes_finalization_claim_to_bookmark(monkeypatch):
    observed = []
    claim_finalization = lambda: True

    def fake_run_bookmark_sync(settings, stop_requested=None, claim_finalization=None):
        observed.append(claim_finalization)
        return {"novels": 1}

    monkeypatch.setattr("pixiv_novel_sync.jobs.quick_sync.run_bookmark_sync", fake_run_bookmark_sync)

    execute_task("bookmark", object(), {"claim_finalization": claim_finalization})

    assert observed == [claim_finalization]


def test_progress_reporting_failure_does_not_abort_sync(caplog):
    def broken(*args, **kwargs):
        raise OSError('sensitive detail')

    manager = SimpleNamespace(add_log=broken, update_progress=broken)
    report = _build_progress_callback(manager, 'job')
    report('page', {'page': 3})
    report('phase', {'phase': '检查'})
    assert '任务日志写入失败' in caplog.text and '任务进度写入失败' in caplog.text
    assert 'sensitive detail' not in caplog.text


def test_direct_sync_progress_callback_ignores_missing_manager_methods():
    callback = _build_progress_callback(object(), "job-1")

    assert callback is not None

    callback("page", {"page": 1})
    callback("phase", {"phase": "测试"})
    callback("user_start", {"current": 1, "total": 2})


def test_direct_sync_progress_callback_calls_manager_methods_when_available():
    logs = []
    updates = []

    class Manager:
        def add_log(self, job_id, level, message):
            logs.append((job_id, level, message))

        def update_progress(self, job_id, **kwargs):
            updates.append((job_id, kwargs))

    callback = _build_progress_callback(Manager(), "job-1")

    assert callback is not None

    callback("page", {"page": 1})
    callback("rate_limit", {"seconds": 30})
    callback("phase", {"phase": "测试"})
    callback("user_start", {"current": 1, "total": 2, "author": "作者"})

    assert logs == [("job-1", "info", "正在获取第 1 页..."), ("job-1", "info", "等待 30 秒")]
    assert updates == [
        ("job-1", {"phase": "测试", "message": "测试"}),
        ("job-1", {"phase": "同步用户小说", "current": 1, "total": 2, "author": "作者"}),
    ]


def test_direct_sync_progress_callback_raises_when_cancel_requested():
    callback = _build_progress_callback(object(), "job-1", stop_requested=lambda: True)

    assert callback is not None
    with pytest.raises(InterruptedError, match="Task stopped by user"):
        callback("page", {"page": 1})


def test_execute_task_rejects_unknown_task_with_clear_error():
    with pytest.raises(RuntimeError, match="Unsupported task type for CLI execution: custom_task"):
        execute_task("custom_task", object())


@pytest.mark.parametrize(
    ("task_type", "expected_business_key"),
    [("following_novels", "novels"), ("subscribed_series", "series_synced")],
)
def test_direct_sync_tasks_rebuild_catalog_once_after_success(
    task_type, expected_business_key, direct_sync_env
):
    settings, created, _fake_db, _fake_service = direct_sync_env

    result = execute_task(task_type, settings)

    assert expected_business_key in result
    assert result["rescue_catalog_items"] == 6
    assert result["rescue_catalog_sources"] == 7
    assert created["db"].rebuild_catalog_calls == 1
    assert created["db"].closed is True


def test_following_users_direct_sync_does_not_rebuild_catalog(direct_sync_env):
    settings, created, _fake_db, _fake_service = direct_sync_env

    result = execute_task("following_users", settings)

    assert result == {"users": 1}
    assert created["db"].rebuild_catalog_calls == 0


def test_direct_sync_keeps_stats_when_catalog_rebuild_fails(
    direct_sync_env, monkeypatch, caplog
):
    settings, created, fake_db, _fake_service = direct_sync_env

    def fail_rebuild(self):
        self.rebuild_catalog_calls += 1
        raise RuntimeError("catalog boom")

    monkeypatch.setattr(fake_db, "rebuild_rescue_catalog", fail_rebuild)

    result = execute_task("following_novels", settings)

    assert result == {"novels": 1, "feed_pages": 2}
    assert created["db"].rebuild_catalog_calls == 1
    assert "救援目录刷新失败: catalog boom" in caplog.text


@pytest.mark.parametrize("error", [RuntimeError("sync boom"), InterruptedError("cancelled")])
def test_direct_sync_propagates_business_failure_without_rebuild(
    error, direct_sync_env, monkeypatch
):
    settings, created, _fake_db, fake_service = direct_sync_env

    def fail_sync(self, **kwargs):
        raise error

    monkeypatch.setattr(fake_service, "sync_following_updates", fail_sync)

    with pytest.raises(type(error), match=str(error)):
        execute_task("following_novels", settings)

    assert created["db"].rebuild_catalog_calls == 0
    assert created["db"].closed is True


def test_direct_sync_skips_rebuild_when_cancelled_after_service_returns(
    direct_sync_env, monkeypatch
):
    settings, created, _fake_db, fake_service = direct_sync_env

    class Manager:
        cancelled = False

        def add_log(self, job_id, level, message):
            pass

        def update_progress(self, job_id, **kwargs):
            pass

        def is_cancel_requested(self, job_id):
            return self.cancelled

    manager = Manager()

    def sync_then_cancel(self, **kwargs):
        manager.cancelled = True
        return {"novels": 2}

    monkeypatch.setattr(fake_service, "sync_following_updates", sync_then_cancel)

    with pytest.raises(InterruptedError, match="Task stopped by user"):
        execute_task("following_novels", settings, {"manager": manager, "job_id": "job-1"})

    assert created["db"].rebuild_catalog_calls == 0
    assert created["db"].closed is True


@pytest.mark.parametrize("task_type", ["following_novels", "subscribed_series"])
def test_direct_sync_skips_rebuild_when_finalization_claim_is_rejected(
    task_type, direct_sync_env
):
    settings, created, _fake_db, _fake_service = direct_sync_env
    claim_calls = []

    with pytest.raises(InterruptedError, match="Task stopped by user"):
        execute_task(
            task_type,
            settings,
            {"claim_finalization": lambda: claim_calls.append(True) or False},
        )

    assert claim_calls == [True]
    assert created["db"].rebuild_catalog_calls == 0
    assert created["db"].closed is True



def test_execute_task_dispatches_user_backup_service(monkeypatch):
    calls = []

    def fake_run_user_backup_task(settings, user_id, reporter=None, stop_requested=None):
        calls.append((settings, user_id, reporter, stop_requested))
        return {"novels": 2}

    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_user_backup_task", fake_run_user_backup_task)
    settings = object()
    manager = object()

    result = execute_task("user_backup:123", settings, {"manager": manager, "job_id": "job-1"})

    assert result == {"novels": 2}
    assert calls[0][0] is settings
    assert calls[0][1] == 123
    assert calls[0][2] is not None
    assert calls[0][3] is not None


def test_execute_task_dispatches_scheduled_user_backup_batch(monkeypatch):
    calls = []
    claim_finalization = lambda: True

    def fake_run_scheduled_user_backup(
        settings,
        reporter=None,
        stop_requested=None,
        claim_finalization=None,
        include_private=False,
    ):
        assert include_private
        calls.append((settings, reporter, stop_requested, claim_finalization))
        return {"novels": 3}

    monkeypatch.setattr(
        "pixiv_novel_sync.jobs.quick_sync.run_scheduled_user_backup",
        fake_run_scheduled_user_backup,
        raising=False,
    )
    settings = object()
    manager = object()

    result = execute_task(
        "user_backup",
        settings,
        {
            "manager": manager,
            "job_id": "job-1",
            "claim_finalization": claim_finalization,
        },
    )

    assert result == {"novels": 3}
    assert calls[0][0] is settings
    assert calls[0][1] is not None
    assert calls[0][2] is not None
    assert calls[0][3] is claim_finalization


def test_scheduled_user_backup_rotates_batch_and_rebuilds_catalog_once(monkeypatch):
    from pixiv_novel_sync.jobs import quick_sync
    from pixiv_novel_sync.jobs.services import JobReporter

    run_batch = getattr(quick_sync, "run_scheduled_user_backup", None)
    assert callable(run_batch)
    calls = []
    watermark_updates = []

    class Connection:
        def execute(self, sql):
            assert "SELECT user_id FROM users ORDER BY user_id" in sql
            return self

        def fetchall(self):
            return [(10,), (20,)]

    class Database:
        conn = Connection()
        rebuild_calls = 0

        def __init__(self, db_path):
            pass

        def init_schema(self):
            pass

        def get_watermark(self, key, owner):
            assert key == "user_backup_rotation_v2"
            return {}

        def update_watermark(self, key, value, owner):
            assert key == "user_backup_rotation_v2"
            watermark_updates.append(dict(value))

        def rebuild_rescue_catalog(self):
            type(self).rebuild_calls += 1
            return {"items": 2, "sources": 3}

        def close(self):
            pass

    def fake_user_backup(settings, user_id, **kwargs):
        calls.append((user_id, kwargs.get("rebuild_catalog")))
        return {"novels": 1, "skipped": 2, "assets_downloaded": 3, "stopped": False}

    monkeypatch.setattr(quick_sync, "Database", Database)
    monkeypatch.setattr(quick_sync.job_services, "_login", lambda settings, **kwargs: object())
    monkeypatch.setattr(quick_sync, "read_following_snapshot", lambda db, owner: [SimpleNamespace(id=10), SimpleNamespace(id=20)])
    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_user_backup_task", fake_user_backup)
    settings = SimpleNamespace(
        storage=SimpleNamespace(db_path="db.sqlite"),
        pixiv=SimpleNamespace(user_id=99), sync=SimpleNamespace(user_backup_users_per_run=5),
    )

    result = run_batch(
        settings,
        reporter=JobReporter(),
        stop_requested=lambda: False,
        claim_finalization=lambda: True,
    )

    assert calls == [(10, False), (20, False)]
    assert result["novels"] == 2
    assert result["skipped"] == 4
    assert result["assets_downloaded"] == 6
    assert result["stopped"] is False
    assert result["rescue_catalog_items"] == 2
    assert Database.rebuild_calls == 1
    assert watermark_updates[-1]["last_author"] == 20


def test_scheduled_user_backup_watermark_only_advances_completed_users(monkeypatch):
    from pixiv_novel_sync.jobs import quick_sync
    from pixiv_novel_sync.jobs.services import JobReporter

    run_batch = getattr(quick_sync, "run_scheduled_user_backup", None)
    assert callable(run_batch)
    stopped = False
    watermark_updates = []

    class Connection:
        def execute(self, sql):
            return self

        def fetchall(self):
            return [(10,), (20,)]

    class Database:
        conn = Connection()

        def __init__(self, db_path):
            pass

        def init_schema(self):
            pass

        def get_watermark(self, key, owner):
            return {}

        def update_watermark(self, key, value, owner):
            watermark_updates.append(dict(value))

        def rebuild_rescue_catalog(self):
            raise AssertionError("cancelled batches must not rebuild the catalog")

        def close(self):
            pass

    def fake_user_backup(settings, user_id, **kwargs):
        nonlocal stopped
        stopped = True
        return {"novels": 1, "skipped": 0, "assets_downloaded": 0, "stopped": False}

    monkeypatch.setattr(quick_sync, "Database", Database)
    monkeypatch.setattr(quick_sync.job_services, "_login", lambda settings, **kwargs: object())
    monkeypatch.setattr(quick_sync, "read_following_snapshot", lambda db, owner: [SimpleNamespace(id=10), SimpleNamespace(id=20)])
    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_user_backup_task", fake_user_backup)
    settings = SimpleNamespace(
        storage=SimpleNamespace(db_path="db.sqlite"),
        pixiv=SimpleNamespace(user_id=99), sync=SimpleNamespace(user_backup_users_per_run=5),
    )

    result = run_batch(
        settings,
        reporter=JobReporter(),
        stop_requested=lambda: stopped,
        claim_finalization=lambda: pytest.fail("cancelled batch must not finalize"),
    )

    assert result["stopped"] is True
    assert watermark_updates[-1]["last_author"] == 10


def test_scheduled_user_backup_empty_batch_has_no_inverted_range_log(monkeypatch):
    from pixiv_novel_sync.jobs import quick_sync

    logs = []

    class Connection:
        def execute(self, sql):
            return self

        def fetchall(self):
            return []

    class Database:
        conn = Connection()

        def __init__(self, db_path):
            pass

        def init_schema(self):
            pass

        def get_watermark(self, key, owner):
            return None

        def update_watermark(self, key, value):
            raise AssertionError("empty batches must not update the watermark")

        def rebuild_rescue_catalog(self):
            return {"items": 0, "sources": 0}

        def close(self):
            pass

    class Reporter:
        def add_log(self, level, message):
            logs.append(message)

        def update_progress(self, **kwargs):
            raise AssertionError("empty batches have no per-user progress")

    monkeypatch.setattr(quick_sync, "Database", Database)
    monkeypatch.setattr(quick_sync, "read_following_snapshot", lambda db, owner: [])
    settings = SimpleNamespace(
        storage=SimpleNamespace(db_path="db.sqlite"),
        pixiv=SimpleNamespace(user_id=99), sync=SimpleNamespace(user_backup_users_per_run=5),
    )

    result = quick_sync.run_scheduled_user_backup(
        settings,
        reporter=Reporter(),
        stop_requested=lambda: False,
        claim_finalization=lambda: True,
    )

    assert result["stopped"] is False
    assert logs
    assert all("1-0/0" not in message for message in logs)


def test_scheduled_user_backup_closes_database_when_schema_init_fails(monkeypatch):
    from pixiv_novel_sync.jobs import quick_sync

    class Database:
        closed = False

        def __init__(self, db_path):
            pass

        def init_schema(self):
            raise RuntimeError("schema unavailable")

        def close(self):
            type(self).closed = True

    monkeypatch.setattr(quick_sync, "Database", Database)
    settings = SimpleNamespace(
        storage=SimpleNamespace(db_path="db.sqlite"),
        sync=SimpleNamespace(auto_sync_following_novels_users_limit=10),
    )

    with pytest.raises(RuntimeError, match="schema unavailable"):
        quick_sync.run_scheduled_user_backup(settings)

    assert Database.closed is True


def test_execute_task_passes_finalization_claim_to_rebuilding_services(monkeypatch):
    observed = []
    claim_finalization = lambda: True

    def fake_user_backup(
        settings,
        user_id,
        reporter=None,
        stop_requested=None,
        claim_finalization=None,
    ):
        observed.append(("user_backup", claim_finalization))
        return {"novels": 1}

    def fake_novel_status(
        settings,
        reporter=None,
        stop_requested=None,
        claim_finalization=None,
    ):
        observed.append(("novel_status", claim_finalization))
        return {"checked_novels": 1}

    def fake_series_status(
        settings,
        reporter=None,
        stop_requested=None,
        claim_finalization=None,
    ):
        observed.append(("series_status", claim_finalization))
        return {"checked_series": 1}

    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_user_backup_task", fake_user_backup)
    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_novel_status_task", fake_novel_status)
    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_series_status_task", fake_series_status)
    context = {"claim_finalization": claim_finalization}

    execute_task("user_backup:123", object(), context)
    execute_task("novel_status", object(), context)
    execute_task("series_status", object(), context)

    assert observed == [
        ("user_backup", claim_finalization),
        ("novel_status", claim_finalization),
        ("series_status", claim_finalization),
    ]



def test_execute_task_dispatches_status_services(monkeypatch):
    calls = []

    def fake_user_status(settings, reporter=None, stop_requested=None):
        calls.append(("user_status", settings, reporter, stop_requested))
        return {"checked_users": 1}

    def fake_novel_status(settings, reporter=None, stop_requested=None):
        calls.append(("novel_status", settings, reporter, stop_requested))
        return {"checked_novels": 2}

    def fake_series_status(settings, reporter=None, stop_requested=None):
        calls.append(("series_status", settings, reporter, stop_requested))
        return {"checked_series": 3}

    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_user_status_task", fake_user_status)
    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_novel_status_task", fake_novel_status)
    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_series_status_task", fake_series_status)
    settings = object()

    assert execute_task("user_status", settings, {"manager": object(), "job_id": "job-1"}) == {"checked_users": 1}
    assert execute_task("novel_status", settings, {"manager": object(), "job_id": "job-2"}) == {"checked_novels": 2}
    assert execute_task("series_status", settings, {"manager": object(), "job_id": "job-3"}) == {"checked_series": 3}
    assert [call[0] for call in calls] == ["user_status", "novel_status", "series_status"]
    assert all(call[2] is not None for call in calls)
    assert all(call[3] is not None for call in calls)



def test_execute_task_stop_requested_uses_job_manager_cancel_state(monkeypatch):
    observed = []

    def fake_run_user_status_task(settings, reporter=None, stop_requested=None):
        observed.append(stop_requested())
        return {"checked_users": 0}

    class Manager:
        def add_log(self, job_id, level, message):
            pass

        def update_progress(self, job_id, **kwargs):
            pass

        def is_cancel_requested(self, job_id):
            assert job_id == "job-1"
            return True

    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_user_status_task", fake_run_user_status_task)

    result = execute_task("user_status", object(), {"manager": Manager(), "job_id": "job-1"})

    assert result == {"checked_users": 0}
    assert observed == [True]


def test_execute_task_dispatches_pending_deletion_detection_service(monkeypatch):
    calls = []

    def fake_pending_detection(settings, reporter=None, stop_requested=None):
        calls.append((settings, reporter, stop_requested))
        return {"new_pending": 4}

    monkeypatch.setattr("pixiv_novel_sync.jobs.services.run_pending_deletion_detection_task", fake_pending_detection)
    settings = object()

    result = execute_task("pending_deletion_detection", settings, {"manager": object(), "job_id": "job-1"})

    assert result == {"new_pending": 4}
    assert calls[0][0] is settings
    assert calls[0][1] is not None
    assert calls[0][2] is not None


def test_preference_analyze_defaults_scope_limit(monkeypatch):
    captured = {}

    class FakeReporter:
        def add_log(self, level, message):
            pass

    class FakeDb:
        def init_schema(self):
            pass

        def get_default_preference_profile(self):
            return None  # 不存在 -> 走 create 分支

        def create_preference_profile(self, data):
            captured["profile"] = data
            return 1

        def transaction(self):
            from contextlib import nullcontext
            return nullcontext()

        def update_preference_profile(self, profile_id, data):
            captured["updated"] = (profile_id, data)

        def reset_preference_accumulator(self):
            captured["reset"] = True

        def close(self):
            pass

    class FakeAnalyzer:
        def __init__(self, db):
            self.db = db

        def analyze_incremental(self, batch_size, max_batches, min_text_length=1000, progress=None):
            captured["incremental"] = {
                "batch_size": batch_size,
                "max_batches": max_batches,
                "min_text_length": min_text_length,
            }
            return {
                "processed_this_run": 5,
                "analyzed_total": 5,
                "remaining": 0,
                "done": True,
            }

        def rebuild_profile_from_accumulator(self):
            return {
                "source_scope": {"min_text_length": 1000, "incremental": True},
                "stats": {"novel_count": 5, "total_chars": 5000},
                "profile": {"positive_preferences": {"tags": ["甜文"]}},
            }

        def build_profile(self, stats):
            captured["rebuilt_stats"] = stats
            return {"positive_preferences": {"tags": ["甜文"]}}

    monkeypatch.setattr("pixiv_novel_sync.jobs.tasks._job_reporter_from_context", lambda context: FakeReporter())
    monkeypatch.setattr("pixiv_novel_sync.jobs.tasks.Database", lambda path: FakeDb(), raising=False)
    monkeypatch.setattr("pixiv_novel_sync.preferences.PreferenceAnalyzer", FakeAnalyzer)
    monkeypatch.setattr("pixiv_novel_sync.jobs.tasks.PreferenceAnalyzer", FakeAnalyzer, raising=False)
    monkeypatch.setattr("pixiv_novel_sync.storage_db.Database", lambda path: FakeDb())

    sync_obj = type("Sync", (), {"preference_analyze_batch_size": 200})()
    settings = type("Settings", (), {
        "storage": type("Storage", (), {"db_path": "ignored"})(),
        "sync": sync_obj,
    })()

    result = execute_task(
        "preference_analyze",
        settings,
        {"params": {"scope": {"min_text_length": 1000}, "is_default": True}},
    )

    assert result["profile_id"] == 1
    assert result["done"] is True
    assert result["analyzed_total"] == 5
    # 增量分析使用 settings 的 batch_size,手动触发默认跑多批
    assert captured["incremental"]["batch_size"] == 200
    assert captured["incremental"]["max_batches"] == 10
    # 默认画像不存在时走创建分支,且标记为默认
    assert captured["profile"]["is_default"] is True


def test_preference_analyze_keeps_manual_fields_when_nothing_new(monkeypatch):
    captured = {}
    ai_calls = []

    class FakeReporter:
        def add_log(self, level, message):
            pass

    class FakeDb:
        def transaction(self):
            from contextlib import nullcontext
            return nullcontext()

        def init_schema(self):
            pass

        def get_default_preference_profile(self):
            return {
                "id": 7,
                "name": "手工画像",
                "description": "手工说明",
                "stats": {"refined_keywords": ["旧词"]},
                "profile": {
                    "negative_preferences": {
                        "excluded_tags": ["不要"],
                        "excluded_keywords": ["排除词"],
                        "avoid_themes": ["虐"],
                    }
                },
            }

        def update_preference_profile(self, profile_id, data):
            captured["updated"] = (profile_id, data)

        def close(self):
            pass

    class FakeAnalyzer:
        def __init__(self, db):
            pass

        def analyze_incremental(self, batch_size, max_batches, min_text_length=1000, progress=None):
            return {"processed_this_run": 0, "analyzed_total": 3, "remaining": 0, "done": True}

        def rebuild_profile_from_accumulator(self):
            return {
                "source_scope": {"incremental": True},
                "stats": {"top_keywords": [{"name": "噪声"}], "top_tags": []},
                "profile": {},
            }

        def build_profile(self, stats):
            return {
                "positive_preferences": {"tags": []},
                "negative_preferences": {
                    "excluded_tags": ["屏蔽标签"],
                    "excluded_keywords": [],
                    "avoid_themes": [],
                },
            }

    class FakeAI:
        def __init__(self, path):
            pass

        def clean_keywords(self, *args, **kwargs):
            ai_calls.append(args)
            raise RuntimeError("ai down")

    monkeypatch.setattr("pixiv_novel_sync.jobs.tasks._job_reporter_from_context", lambda context: FakeReporter())
    monkeypatch.setattr("pixiv_novel_sync.storage_db.Database", lambda path: FakeDb())
    monkeypatch.setattr("pixiv_novel_sync.preferences.PreferenceAnalyzer", FakeAnalyzer)
    monkeypatch.setattr("pixiv_novel_sync.ai.service.AIWritingService", FakeAI)

    settings = type("Settings", (), {
        "storage": type("Storage", (), {"db_path": "ignored"})(),
        "sync": type("Sync", (), {"preference_analyze_batch_size": 200})(),
    })()

    execute_task("preference_analyze", settings, {"params": {}})

    profile_id, payload = captured["updated"]
    assert profile_id == 7
    assert payload["name"] == "手工画像"
    assert payload["description"] == "手工说明"
    assert payload["stats"]["refined_keywords"] == ["旧词"]
    negative = payload["profile"]["negative_preferences"]
    assert negative["excluded_keywords"] == ["排除词"]
    assert negative["avoid_themes"] == ["虐"]
    assert negative["excluded_tags"] == ["不要", "屏蔽标签"]
    assert ai_calls == []


@pytest.mark.parametrize("signals", [
    {"incomplete": True, "aborted_reason": "search_errors", "query_errors": 1},
    {"incomplete": True, "aborted_reason": "candidate_errors", "candidate_errors": 1},
    {"truncated": True},
    {},
])
def test_recommendation_job_keeps_results_and_reports_partial_search(tmp_path, monkeypatch, signals):
    from pixiv_novel_sync.jobs.manager import JobManager
    from pixiv_novel_sync.jobs.models import JobSource, JobSpec, JobType
    from pixiv_novel_sync.jobs.runner import JobRunner
    from pixiv_novel_sync.webapp import _prune_stats_for_log, _task_log_status_for_stats

    metrics = dict(series_cache_hits=2, network_requests=8, search_ms=350, series_ms=120, score_ms=4, publish_ms=3)
    result = {"run_id": 17, "stats": {"saved": 89, **metrics, **signals}}

    class FakeService:
        def __init__(self, db, settings):
            self.stop_requested = None

        def run(self, **kwargs):
            return result

    monkeypatch.setattr("pixiv_novel_sync.recommendations.RecommendationService", FakeService)
    settings = SimpleNamespace(storage=SimpleNamespace(db_path=tmp_path / "rec.db"))
    manager = JobManager()
    job = manager.submit(JobSpec(source=JobSource.WEB, task_types=["recommendation_run"],
                                 job_type=JobType.RECOMMENDATION_RUN, params={}))
    runner = JobRunner(manager, lambda task_type, context: execute_task(task_type, settings, context))
    state = runner.run(job.job_id)
    assert state.error is None
    stats = _prune_stats_for_log(state.stats)
    assert stats["run_id"] == 17
    assert {key: stats[key] for key in metrics} == metrics
    assert stats["stats"] == result["stats"]
    assert _task_log_status_for_stats(stats) == ("partial" if signals else "succeeded")
    assert set(result) == {"run_id", "stats"}


def test_recommendation_run_task_propagates_interrupted_error(tmp_path, monkeypatch):
    """用户取消推荐任务时 InterruptedError 必须向上传播,由 JobRunner 收口为 cancelled,
    而不是被吞掉返回 {"stopped": True} 让任务显示成功。"""

    class FakeService:
        def __init__(self, db, settings):
            self.stop_requested = None

        def run(self, profile_id=None, search_plan=None, progress_callback=None, claim_finalization=None):
            raise InterruptedError("Task stopped by user")

    monkeypatch.setattr("pixiv_novel_sync.recommendations.RecommendationService", FakeService)

    settings = SimpleNamespace(storage=SimpleNamespace(db_path=tmp_path / "rec.db"))

    with pytest.raises(InterruptedError, match="Task stopped by user"):
        execute_task("recommendation_run", settings, {"params": {}})


def test_recommendation_run_cancel_marks_job_cancelled(tmp_path, monkeypatch):
    """端到端: 经 JobRunner 执行被取消的推荐任务,job 终态应为 cancelled。"""
    from pixiv_novel_sync.jobs.manager import JobManager
    from pixiv_novel_sync.jobs.models import JobSource, JobSpec, JobStatus, JobType
    from pixiv_novel_sync.jobs.runner import JobRunner

    class FakeService:
        def __init__(self, db, settings):
            self.stop_requested = None

        def run(self, profile_id=None, search_plan=None, progress_callback=None, claim_finalization=None):
            raise InterruptedError("Task stopped by user")

    monkeypatch.setattr("pixiv_novel_sync.recommendations.RecommendationService", FakeService)

    settings = SimpleNamespace(storage=SimpleNamespace(db_path=tmp_path / "rec.db"))
    manager = JobManager()
    spec = JobSpec(source=JobSource.WEB, task_types=["recommendation_run"], job_type=JobType.RECOMMENDATION_RUN, params={})
    state = manager.submit(spec)
    runner = JobRunner(manager, lambda task_type, context: execute_task(task_type, settings, context))

    runner.run(state.job_id)

    assert manager.get_job(state.job_id).status == JobStatus.CANCELLED


def test_preference_analyze_cancel_accepted_never_publishes_profile(tmp_path, monkeypatch):
    """A14-02：取消已被接受后，增量统计可以保留，但默认画像绝不能被覆盖发布。"""
    from pixiv_novel_sync.jobs.models import JobSource, JobSpec, JobStatus, JobType
    from pixiv_novel_sync.jobs.runner import JobRunner
    from pixiv_novel_sync.jobs.manager import JobManager

    published = {"create": 0, "update": 0}

    class FakeReporter:
        def add_log(self, level, message):
            pass

    class FakeDb:
        def __init__(self, path):
            pass

        def init_schema(self):
            pass

        def get_default_preference_profile(self):
            return {"id": 7, "stats": {"refined_keywords": ["old_keyword"]}, "profile": {}}

        def create_preference_profile(self, data):
            published["create"] += 1
            return 99

        def update_preference_profile(self, profile_id, data):
            published["update"] += 1

        def close(self):
            pass

    class FakeAnalyzer:
        def __init__(self, db):
            pass

        def analyze_incremental(self, batch_size, max_batches, min_text_length=1000, progress=None):
            return {"processed_this_run": 3, "analyzed_total": 3, "remaining": 0, "done": True}

        def rebuild_profile_from_accumulator(self):
            return {
                "source_scope": {"incremental": True},
                "stats": {"top_keywords": [{"name": "new_keyword"}]},
                "profile": {"positive_preferences": {"tags": ["新tag"]}},
            }

        def build_profile(self, stats):
            return {"positive_preferences": {"tags": ["新tag"]}}

    monkeypatch.setattr("pixiv_novel_sync.jobs.tasks._job_reporter_from_context", lambda context: FakeReporter())
    monkeypatch.setattr("pixiv_novel_sync.preferences.PreferenceAnalyzer", FakeAnalyzer)
    monkeypatch.setattr("pixiv_novel_sync.jobs.tasks.PreferenceAnalyzer", FakeAnalyzer, raising=False)
    monkeypatch.setattr("pixiv_novel_sync.storage_db.Database", lambda path: FakeDb(path))

    settings = SimpleNamespace(storage=SimpleNamespace(db_path=tmp_path / "pref.db"), sync=SimpleNamespace(preference_analyze_batch_size=200))
    manager = JobManager()
    spec = JobSpec(
        source=JobSource.WEB,
        task_types=["preference_analyze"],
        job_type=JobType.PREFERENCE_ANALYZE,
        params={},
    )
    state = manager.submit(spec)

    def executor(task_type, context):
        # 模拟统计批次完成后、AI 清洗/画像发布前取消到达
        manager.request_cancel(state.job_id)
        return execute_task(task_type, settings, context)

    runner2 = JobRunner(manager, executor)
    runner2.run(state.job_id)

    # 任务按取消收口，且默认画像没有任何写入
    assert manager.get_job(state.job_id).status == JobStatus.CANCELLED
    assert published == {"create": 0, "update": 0}


def test_preference_analyze_passes_job_cancel_callback_to_keyword_cleaning(
    tmp_path, monkeypatch
):
    """A5：取消信号必须穿进 AI 路由，调度让位也走同一条 request_cancel 路径。"""
    from pixiv_novel_sync.jobs.manager import JobManager
    from pixiv_novel_sync.jobs.models import JobSource, JobSpec, JobStatus, JobType
    from pixiv_novel_sync.jobs.runner import JobRunner

    captured = {"before": None, "after": None, "closed": False, "published": 0}

    class FakeReporter:
        def add_log(self, level, message):
            pass

    class FakeDb:
        def init_schema(self):
            pass

        def get_default_preference_profile(self):
            return {
                "id": 7,
                "stats": {"refined_keywords": ["old_keyword"]},
                "profile": {},
            }

        def update_preference_profile(self, profile_id, data):
            captured["published"] += 1
            return True

        def close(self):
            pass

    class FakeAnalyzer:
        def __init__(self, db):
            pass

        def analyze_incremental(self, batch_size, max_batches, min_text_length=1000, progress=None):
            return {"processed_this_run": 3, "analyzed_total": 3, "remaining": 0, "done": True}

        def rebuild_profile_from_accumulator(self):
            return {
                "source_scope": {"incremental": True},
                "stats": {"top_keywords": [{"name": "new_keyword"}], "top_tags": []},
                "profile": {"positive_preferences": {"tags": ["新tag"]}},
            }

        def build_profile(self, stats):
            return {"positive_preferences": {"tags": ["新tag"]}}

    class FakeAI:
        def __init__(self, path):
            pass

        def keyword_clean_signature(self):
            return "test-agent"

        def clean_keywords(self, *args, **kwargs):
            is_cancelled = kwargs.get("is_cancelled")
            captured["before"] = callable(is_cancelled) and is_cancelled()
            if captured["before"] is False:
                manager.request_cancel(state.job_id)
            captured["after"] = callable(is_cancelled) and is_cancelled()
            return {"keywords": ["cleaned_keyword"], "dropped_sample": []}

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr("pixiv_novel_sync.jobs.tasks._job_reporter_from_context", lambda context: FakeReporter())
    monkeypatch.setattr("pixiv_novel_sync.storage_db.Database", lambda path: FakeDb())
    monkeypatch.setattr("pixiv_novel_sync.preferences.PreferenceAnalyzer", FakeAnalyzer)
    monkeypatch.setattr("pixiv_novel_sync.ai.service.AIWritingService", FakeAI)

    settings = SimpleNamespace(
        storage=SimpleNamespace(db_path=tmp_path / "pref.db"),
        sync=SimpleNamespace(preference_analyze_batch_size=200),
    )
    manager = JobManager()
    spec = JobSpec(
        source=JobSource.WEB,
        task_types=["preference_analyze"],
        job_type=JobType.PREFERENCE_ANALYZE,
        params={},
    )
    state = manager.submit(spec)

    def executor(task_type, context):
        return execute_task(task_type, settings, context)

    runner = JobRunner(manager, executor)
    runner.run(state.job_id)

    assert manager.get_job(state.job_id).status == JobStatus.CANCELLED
    assert captured["before"] is False
    assert captured["after"] is True
    assert captured["closed"] is True
    assert captured["published"] == 0
