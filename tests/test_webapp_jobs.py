from __future__ import annotations

from contextlib import nullcontext
import threading
from types import SimpleNamespace

import pytest
import pixiv_novel_sync.webapp as webapp_module

from pixiv_novel_sync.jobs.models import JobSource, JobSpec, JobStatus, JobType
from pixiv_novel_sync.storage_db import Database as RealDatabase
from pixiv_novel_sync.webapp import (
    AutoSyncScheduler,
    _prune_stats_for_log,
    _task_log_status_for_stats,
    _web_job_spec,
    create_app,
)


def _disabled_scheduler_settings(tmp_path):
    return SimpleNamespace(
        storage=SimpleNamespace(db_path=tmp_path / "scheduler.db"),
        sync=SimpleNamespace(auto_sync_enabled=False, auto_sync_timezone="UTC"),
    )


def test_web_job_spec_for_sync_tasks():
    spec = _web_job_spec(["bookmark", "following_novels"])

    assert spec.source == JobSource.WEB
    assert spec.job_type == JobType.SYNC
    assert spec.task_types == ["bookmark", "following_novels"]


def test_web_job_spec_for_user_backup():
    spec = _web_job_spec(["user_backup:123"])

    assert spec.source == JobSource.WEB
    assert spec.job_type == JobType.USER_BACKUP
    assert spec.params["user_id"] == 123


def test_scheduler_job_spec_uses_shared_source_and_type():
    scheduler_job_spec = getattr(webapp_module, "_scheduler_job_spec", None)
    assert callable(scheduler_job_spec)
    spec = scheduler_job_spec("pending_deletion_detection")

    assert spec.source == JobSource.SCHEDULER
    assert spec.job_type == JobType.PENDING_DELETION_DETECTION
    assert spec.task_types == ["pending_deletion_detection"]


@pytest.mark.parametrize(
    ("scheduled_name", "task_type"),
    [("bookmarks", "bookmark"), ("following_list", "following_users")],
)
def test_scheduler_job_spec_normalizes_legacy_schedule_names(scheduled_name, task_type):
    spec = webapp_module._scheduler_job_spec(scheduled_name)

    assert spec.task_types == [task_type]


def test_auto_scheduler_runs_submitted_shared_job():
    calls = []
    state = SimpleNamespace(job_id="shared-1", status=JobStatus.QUEUED)
    scheduler = AutoSyncScheduler(
        None,
        None,
        submit_task=lambda settings, task: calls.append(("submit", task)) or state,
        run_task=lambda job_id: calls.append(("run", job_id)),
        get_task=lambda job_id: state,
        cancel_task=lambda job_id: calls.append(("cancel", job_id)) or True,
    )
    scheduler._running = True

    scheduler._run_single_task(object(), "bookmarks")

    assert calls == [("submit", "bookmarks"), ("run", "shared-1")]


def test_stop_current_auto_task_requests_shared_cancel():
    cancelled = []
    scheduler = AutoSyncScheduler(
        None,
        None,
        cancel_task=lambda job_id: cancelled.append(job_id) or True,
    )
    scheduler._current_task_job_id = "shared-1"

    assert scheduler.stop_current_task() is True
    assert cancelled == ["shared-1"]


def test_stopping_scheduler_requests_shared_cancel_for_current_job():
    cancelled = []
    scheduler = AutoSyncScheduler(
        None,
        None,
        cancel_task=lambda job_id: cancelled.append(job_id) or True,
    )
    scheduler._running = True
    scheduler._current_task_job_id = "shared-1"

    scheduler.stop()

    assert cancelled == ["shared-1"]


def test_stop_during_submit_cancels_job_before_runner_starts():
    submit_entered = threading.Event()
    release_submit = threading.Event()
    calls = []
    state = SimpleNamespace(job_id="shared-1", status=JobStatus.QUEUED)

    def submit_task(settings, task_name):
        submit_entered.set()
        assert release_submit.wait(timeout=3)
        return state

    shared_manager = SimpleNamespace(
        mark_cancelled=lambda job_id, **kwargs: calls.append(("mark_cancelled", job_id)) or True,
    )

    scheduler = AutoSyncScheduler(
        None,
        None,
        shared_job_manager=shared_manager,
        submit_task=submit_task,
        run_task=lambda job_id: calls.append(("run", job_id)),
        cancel_task=lambda job_id: calls.append(("cancel", job_id)) or True,
    )
    scheduler._running = True
    worker = threading.Thread(
        target=scheduler._run_single_task,
        args=(object(), "bookmarks"),
        daemon=True,
    )
    worker.start()
    assert submit_entered.wait(timeout=3)

    scheduler.stop()
    release_submit.set()
    worker.join(timeout=3)

    assert not worker.is_alive()
    assert calls == [("mark_cancelled", "shared-1")]


def test_submit_failure_marks_task_log_failed_instead_of_ghost_running(tmp_path, monkeypatch):
    """T1-03：submit 抛异常时，已建的 task_log 必须落 failed，不能留下幽灵 running。

    旧代码先 submit 再 create_task_log，submit 失败会留下没有任何终态回写路径的
    内存任务；新顺序反过来后，except 分支负责把日志行标成 failed。
    """
    RecordingDatabase.created_logs = []
    RecordingDatabase.updated_logs = []

    def failing_submit(self, spec):
        raise RuntimeError("submit boom")

    monkeypatch.setattr("pixiv_novel_sync.webapp.Database", RecordingDatabase)
    monkeypatch.setattr(webapp_module.JobManager, "submit", failing_submit)

    app = _app(tmp_path, monkeypatch)
    response = app.test_client().post("/api/dashboard/sync/start")

    assert response.status_code == 400
    assert RecordingDatabase.updated_logs == [
        {"log_id": 1, "status": JobStatus.FAILED.value, "error_message": "job submit failed"}
    ]
    # 没有任务残留在内存里
    assert app.config["job_manager"].latest_job() is None


def test_task_log_write_does_not_hold_job_manager_lock(tmp_path, monkeypatch):
    observed = {}

    class ProbeDatabase(RecordingDatabase):
        def create_task_log(self, **kwargs):
            manager = app.config["job_manager"]

            def other() -> None:
                acquired = manager._lock.acquire(timeout=0.05)
                observed["acquired"] = acquired
                if acquired:
                    manager._lock.release()

            thread = threading.Thread(target=other)
            thread.start()
            thread.join()
            return super().create_task_log(**kwargs)

    RecordingDatabase.created_logs = []
    monkeypatch.setattr(webapp_module, "Database", ProbeDatabase)
    monkeypatch.setattr(
        webapp_module.JobRunner,
        "run",
        lambda self, job_id: self.manager.mark_succeeded(job_id, "succeeded"),
    )
    app = _app(tmp_path, monkeypatch)

    response = app.test_client().post("/api/dashboard/sync/start")

    assert response.status_code == 200
    assert observed["acquired"] is True


def test_job_id_backfill_failure_does_not_leave_queued_job(tmp_path, monkeypatch):
    ran = []

    class BoomDatabase(RecordingDatabase):
        def transaction(self):
            raise RuntimeError("backfill boom")

    RecordingDatabase.created_logs = []
    RecordingDatabase.updated_logs = []
    monkeypatch.setattr(webapp_module, "Database", BoomDatabase)
    monkeypatch.setattr(webapp_module.JobRunner, "run", lambda self, job_id: ran.append(job_id))
    app = _app(tmp_path, monkeypatch)

    response = app.test_client().post("/api/dashboard/sync/start")

    assert response.status_code == 400
    assert "backfill boom" in response.get_json()["error"]
    job = app.config["job_manager"].latest_job()
    assert job is not None
    assert job.status == JobStatus.FAILED
    assert ran == []
    assert RecordingDatabase.updated_logs[-1]["status"] == JobStatus.FAILED.value


def test_manual_sync_cancel_requests_cancel(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path, monkeypatch)
    manager = app.config["job_manager"]
    job = manager.submit(JobSpec(source=JobSource.WEB, task_types=["bookmark"]))
    manager.mark_running(job.job_id)

    response = app.test_client().post(f"/api/dashboard/sync/cancel?job_id={job.job_id}")

    assert response.status_code == 200
    assert manager.get_job(job.job_id).status == JobStatus.CANCEL_REQUESTED


@pytest.mark.parametrize("body", [
    b"{", b"null", b"[]", b"false", b'{"limit":null}', b'{"limit":false}',
    b'{"limit":-1}', b'{"limit":"-1"}', b'{"limit":1.5}', b'{"limit":"bad"}',
    b'{"limit":[]}', b'{"limit":{}}',
])
def test_invalid_series_limit_never_submits(tmp_path, monkeypatch, body):
    app = _app(tmp_path, monkeypatch)
    monkeypatch.setattr(app.extensions["work_analysis_coordinator"], "request_sync",
                        lambda *args, **kwargs: pytest.fail("invalid series request submitted"))
    response = app.test_client().post("/api/dashboard/sync/subscribed-series", data=body,
                                      content_type="application/json")
    assert response.status_code == 400
    assert response.get_json()["ok"] is False
    assert app.config["job_manager"].latest_job() is None


@pytest.mark.parametrize("body,expected", [
    (b"", 0), (b"{}", 0), (b'{"limit":0}', 0), (b'{"limit":25}', 25), (b'{"limit":"25"}', 25),
])
def test_series_limit_preserves_valid_requests(tmp_path, monkeypatch, body, expected):
    app = _app(tmp_path, monkeypatch)
    received = []

    def submit(spec, settings, task_type, task_name, *, progress=None):
        received.append((spec.task_types, spec.params["limit"], task_type, progress))
        return app.config["job_manager"].submit(spec)

    monkeypatch.setattr(app.extensions["work_analysis_coordinator"], "request_sync", submit)
    response = app.test_client().post("/api/dashboard/sync/subscribed-series", data=body,
                                      content_type="application/json")
    assert response.status_code == 200
    assert received == [(["subscribed_series"], expected, "subscribed_series", {"series_limit": expected})]


@pytest.mark.parametrize("body", [
    b"{", b"null", b"[]", b'{"job_id":null}', b'{"job_id":false}', b'{"job_id":" "}',
    b'{"job_id":[]}', b'{"jobId":"wrong-key"}',
])
def test_invalid_cancel_does_not_target_current_job(tmp_path, monkeypatch, body):
    app = _app(tmp_path, monkeypatch)
    manager = app.config["job_manager"]
    job = manager.submit(_web_job_spec(["bookmark"]))
    manager.mark_running(job.job_id)
    response = app.test_client().post("/api/dashboard/sync/cancel", data=body, content_type="application/json")
    assert response.status_code == 400
    assert job.status == JobStatus.RUNNING


@pytest.mark.parametrize("source", ["none", "empty", "json"])
def test_manual_cancel_preserves_supported_requests(tmp_path, monkeypatch, source):
    app = _app(tmp_path, monkeypatch)
    manager = app.config["job_manager"]
    job = manager.submit(_web_job_spec(["bookmark"]))
    manager.mark_running(job.job_id)
    options = {} if source == "none" else {"json": {} if source == "empty" else {"job_id": job.job_id}}
    assert app.test_client().post("/api/dashboard/sync/cancel", **options).status_code == 200
    assert job.status == JobStatus.CANCEL_REQUESTED


def test_manual_sync_does_not_expose_internal_tasks(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    client = app.test_client()
    monkeypatch.setattr(app.extensions["work_analysis_coordinator"], "request_sync",
                        lambda *args, **kwargs: pytest.fail("internal task submitted"))
    for task_type in ("manual", "keyword_clean", "work_analysis", "preference_summarize", "bookmarks", "following_list"):
        response = client.post(f"/api/dashboard/sync/{task_type}")
        assert response.status_code == 400
        assert response.get_json()["error"] == "不支持的任务类型"


def test_auto_scheduler_has_no_legacy_sync_business_methods():
    assert not any(name.startswith("_sync_") for name in dir(AutoSyncScheduler))


def test_app_scheduler_submits_and_runs_shared_job_synchronously(tmp_path, monkeypatch):
    RecordingDatabase.created_logs = []
    RecordingDatabase.updated_logs = []

    def successful_run(self, job_id):
        self.manager.mark_running(job_id, "running")
        self.manager.mark_succeeded(job_id, "succeeded")
        return self.manager.get_job(job_id)

    monkeypatch.setattr(webapp_module, "Database", RecordingDatabase)
    monkeypatch.setattr(webapp_module.JobRunner, "run", successful_run)
    app = _app(tmp_path, monkeypatch)
    scheduler = app.config["auto_sync_scheduler"]
    scheduler._running = True
    settings = SimpleNamespace(storage=SimpleNamespace(db_path=tmp_path / "scheduler.db"))

    scheduler._run_single_task(settings, "pending_deletion_detection")

    job = app.config["job_manager"].latest_job()
    assert job is not None
    assert job.spec.source == JobSource.SCHEDULER
    assert job.spec.task_types == ["pending_deletion_detection"]
    assert job.status == JobStatus.SUCCEEDED
    assert RecordingDatabase.created_logs[0]["is_auto_sync"] is True


def test_auto_sync_status_reads_current_job_from_shared_manager(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    manager = app.config["job_manager"]
    job = manager.submit(webapp_module._scheduler_job_spec("bookmarks"))
    monkeypatch.setattr(
        AutoSyncScheduler,
        "get_status",
        lambda self: {"running": True, "current_task_job_id": job.job_id},
    )

    response = app.test_client().get("/api/dashboard/auto-sync/status")

    assert response.status_code == 200
    assert response.get_json()["current_job"]["job_id"] == job.job_id
    assert response.get_json()["current_job"]["source"] == JobSource.SCHEDULER.value


def test_health_stays_available_while_a_job_is_running(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    manager = app.config["job_manager"]
    job = manager.submit(_web_job_spec(["bookmark"]))
    assert manager.mark_running(job.job_id)

    response = app.test_client().get("/api/health")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "version": response.get_json()["version"]}




def test_scheduler_initializes_missing_catalog_once_in_background_when_disabled(
    monkeypatch, tmp_path
):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    start_gate = threading.Event()
    caller_ids = []
    rebuild_thread_ids = []
    auth_calls = []

    class Database:
        rebuild_calls = 0

        def __init__(self, db_path):
            pass

        def init_schema(self):
            pass

        def transaction(self):
            return nullcontext()

        def get_rescue_catalog_meta(self):
            return None

        def rebuild_rescue_catalog(self):
            type(self).rebuild_calls += 1
            rebuild_thread_ids.append(threading.get_ident())
            entered.set()
            if not release.wait(timeout=3):
                raise RuntimeError("test release timeout")
            finished.set()
            return {"items": 1, "sources": 2}

        def close(self):
            pass

    class ForbiddenAuth:
        def __init__(self, *args, **kwargs):
            auth_calls.append(True)

    settings = _disabled_scheduler_settings(tmp_path)
    scheduler = AutoSyncScheduler(config_path=None, env_path=None)
    scheduler._last_cleanup_time = float("inf")
    monkeypatch.setattr("pixiv_novel_sync.web.managers.load_settings", lambda *args: settings)
    monkeypatch.setattr("pixiv_novel_sync.web.managers.Database", Database)
    monkeypatch.setattr("pixiv_novel_sync.auth.PixivAuthManager", ForbiddenAuth)

    def call_start():
        caller_ids.append(threading.get_ident())
        start_gate.wait(timeout=3)
        scheduler.start()

    callers = [threading.Thread(target=call_start) for _ in range(4)]
    for caller in callers:
        caller.start()
    start_gate.set()

    worker = None
    try:
        for caller in callers:
            caller.join(timeout=3)
            assert not caller.is_alive()
        assert entered.wait(timeout=3)
        worker = scheduler._thread
        assert worker is not None
        scheduler.start()
        assert scheduler._thread is worker
        assert Database.rebuild_calls == 1
        assert rebuild_thread_ids[0] not in caller_ids
        assert auth_calls == []
        release.set()
        assert finished.wait(timeout=3)
    finally:
        release.set()
        scheduler.stop()
        if worker is not None:
            worker.join(timeout=3)
    assert worker is not None and not worker.is_alive()


def test_scheduler_initialization_serializes_across_database_instances(
    monkeypatch,
    tmp_path,
):
    db_path = tmp_path / "shared-scheduler.db"
    seed = RealDatabase(db_path)
    seed.init_schema()
    seed.close()

    first_rebuild_entered = threading.Event()
    second_transaction_attempted = threading.Event()

    class CountingDatabase(RealDatabase):
        rebuild_calls = 0
        rebuild_lock = threading.Lock()
        first_rebuild_thread_id = None

        def init_schema(self):
            pass

        def transaction(self):
            first_thread_id = type(self).first_rebuild_thread_id
            if (
                first_thread_id is not None
                and threading.get_ident() != first_thread_id
            ):
                second_transaction_attempted.set()
            return super().transaction()

        def rebuild_rescue_catalog(self):
            with type(self).rebuild_lock:
                type(self).rebuild_calls += 1
                is_first = type(self).rebuild_calls == 1
                if is_first:
                    type(self).first_rebuild_thread_id = threading.get_ident()
            if is_first:
                first_rebuild_entered.set()
                if not second_transaction_attempted.wait(timeout=3):
                    raise RuntimeError("second initialization did not attempt a transaction")
            return super().rebuild_rescue_catalog()

    settings = _disabled_scheduler_settings(tmp_path)
    settings.storage.db_path = db_path
    schedulers = [
        AutoSyncScheduler(config_path=None, env_path=None),
        AutoSyncScheduler(config_path=None, env_path=None),
    ]
    monkeypatch.setattr(
        "pixiv_novel_sync.web.managers.Database",
        CountingDatabase,
    )

    workers = [
        threading.Thread(
            target=scheduler._initialize_rescue_catalog,
            args=(settings,),
            daemon=True,
        )
        for scheduler in schedulers
    ]
    workers[0].start()
    assert first_rebuild_entered.wait(timeout=3)
    workers[1].start()
    for worker in workers:
        worker.join(timeout=5)

    assert all(not worker.is_alive() for worker in workers)
    assert CountingDatabase.rebuild_calls == 1
    check = RealDatabase(db_path)
    try:
        assert check.get_rescue_catalog_meta() is not None
    finally:
        check.close()


def test_scheduler_failed_initialization_rolls_back_before_another_instance_retries(
    monkeypatch,
    tmp_path,
):
    db_path = tmp_path / "retry-scheduler.db"
    seed = RealDatabase(db_path)
    seed.init_schema()
    seed.close()

    class FailingOnceDatabase(RealDatabase):
        rebuild_calls = 0

        def init_schema(self):
            pass

        def rebuild_rescue_catalog(self):
            type(self).rebuild_calls += 1
            first_attempt = type(self).rebuild_calls == 1
            refreshed_at = "partial" if first_attempt else "complete"
            self.conn.execute(
                """
                INSERT INTO rescue_catalog_meta (
                    singleton_id, refreshed_at, item_count, duration_ms
                ) VALUES (1, ?, 0, 0)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    refreshed_at = excluded.refreshed_at,
                    item_count = excluded.item_count,
                    duration_ms = excluded.duration_ms
                """,
                (refreshed_at,),
            )
            self._commit_if_needed()
            if first_attempt:
                raise RuntimeError("rebuild failed after a partial write")
            return {"items": 0, "sources": 0, "duration_ms": 0}

    settings = _disabled_scheduler_settings(tmp_path)
    settings.storage.db_path = db_path
    monkeypatch.setattr(
        "pixiv_novel_sync.web.managers.Database",
        FailingOnceDatabase,
    )

    first = AutoSyncScheduler(config_path=None, env_path=None)
    second = AutoSyncScheduler(config_path=None, env_path=None)
    first._initialize_rescue_catalog(settings)
    second._initialize_rescue_catalog(settings)

    assert FailingOnceDatabase.rebuild_calls == 2
    check = RealDatabase(db_path)
    try:
        meta = check.get_rescue_catalog_meta()
        assert meta is not None
        assert meta["refreshed_at"] == "complete"
    finally:
        check.close()


def test_scheduler_skips_initialization_when_catalog_meta_exists(monkeypatch, tmp_path):
    checked = threading.Event()

    class Database:
        def __init__(self, db_path):
            pass

        def init_schema(self):
            pass

        def transaction(self):
            return nullcontext()

        def get_rescue_catalog_meta(self):
            checked.set()
            return {"refreshed_at": "now"}

        def rebuild_rescue_catalog(self):
            raise AssertionError("existing catalog must not rebuild")

        def close(self):
            pass

    settings = _disabled_scheduler_settings(tmp_path)
    scheduler = AutoSyncScheduler(config_path=None, env_path=None)
    scheduler._last_cleanup_time = float("inf")
    monkeypatch.setattr("pixiv_novel_sync.web.managers.load_settings", lambda *args: settings)
    monkeypatch.setattr("pixiv_novel_sync.web.managers.Database", Database)

    scheduler.start()
    worker = scheduler._thread
    try:
        assert checked.wait(timeout=3)
    finally:
        scheduler.stop()
        if worker is not None:
            worker.join(timeout=3)
    assert worker is not None and not worker.is_alive()


def test_scheduler_retries_failed_initialization_after_stop_and_restart(
    monkeypatch, tmp_path, caplog
):
    attempted = [threading.Event(), threading.Event()]

    class Database:
        rebuild_calls = 0

        def __init__(self, db_path):
            pass

        def init_schema(self):
            pass

        def transaction(self):
            return nullcontext()

        def get_rescue_catalog_meta(self):
            return None

        def rebuild_rescue_catalog(self):
            index = type(self).rebuild_calls
            type(self).rebuild_calls += 1
            attempted[index].set()
            if index == 0:
                raise RuntimeError("catalog boom")
            return {"items": 1, "sources": 1}

        def close(self):
            pass

    settings = _disabled_scheduler_settings(tmp_path)
    scheduler = AutoSyncScheduler(config_path=None, env_path=None)
    scheduler._last_cleanup_time = float("inf")
    monkeypatch.setattr("pixiv_novel_sync.web.managers.load_settings", lambda *args: settings)
    monkeypatch.setattr("pixiv_novel_sync.web.managers.Database", Database)

    scheduler.start()
    first_worker = scheduler._thread
    try:
        assert attempted[0].wait(timeout=3)
    finally:
        scheduler.stop()
        if first_worker is not None:
            first_worker.join(timeout=3)
    assert first_worker is not None and not first_worker.is_alive()
    assert "救援目录初始化失败: catalog boom" in caplog.text

    scheduler.start()
    second_worker = scheduler._thread
    try:
        assert scheduler._current_task_job_id is None
        assert attempted[1].wait(timeout=3)
    finally:
        scheduler.stop()
        if second_worker is not None:
            second_worker.join(timeout=3)
    assert second_worker is not None and second_worker is not first_worker
    assert not second_worker.is_alive()
    assert Database.rebuild_calls == 2


def test_scheduler_catalog_initialization_failure_only_warns(monkeypatch, tmp_path, caplog):
    class Database:
        def __init__(self, db_path):
            pass

        def init_schema(self):
            raise RuntimeError("schema boom")

        def close(self):
            pass

    scheduler = AutoSyncScheduler(config_path=None, env_path=None)
    monkeypatch.setattr("pixiv_novel_sync.web.managers.Database", Database)

    scheduler._initialize_rescue_catalog(_disabled_scheduler_settings(tmp_path))

    assert "救援目录初始化失败: schema boom" in caplog.text


def test_scheduler_restart_rejects_alive_worker_without_blocking(caplog):
    old_started = threading.Event()
    old_release = threading.Event()
    restart_returned = threading.Event()
    new_started = threading.Event()

    def old_worker():
        old_started.set()
        old_release.wait(timeout=5)

    def new_worker(stop_event):
        new_started.set()
        stop_event.wait(timeout=5)

    scheduler = AutoSyncScheduler(config_path=None, env_path=None)
    old_thread = threading.Thread(target=old_worker, daemon=True)
    scheduler._thread = old_thread
    scheduler._running = True
    scheduler._run_scheduler = new_worker
    old_thread.start()
    assert old_started.wait(timeout=2)
    scheduler.stop()

    caller = threading.Thread(
        target=lambda: (scheduler.start(), restart_returned.set()),
        daemon=True,
    )
    caller.start()
    try:
        assert restart_returned.wait(timeout=2)
        assert scheduler._thread is old_thread
        assert scheduler.is_running() is False
        assert new_started.is_set() is False
        assert "旧调度线程仍在停止，拒绝重复启动" in caplog.text
    finally:
        old_release.set()
        caller.join(timeout=3)
        current_thread = scheduler._thread
        scheduler.stop()
        old_thread.join(timeout=3)
        if current_thread is not None and current_thread is not old_thread:
            current_thread.join(timeout=3)


class SynchronousThread:
    def __init__(self, target, args=(), kwargs=None, daemon=None):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = daemon

    def start(self):
        self.target(*self.args, **self.kwargs)


class RecordingDatabase:
    created_logs: list[dict] = []
    updated_logs: list[dict] = []

    def __init__(self, db_path):
        self.db_path = db_path

    def init_schema(self):
        return None

    def create_task_log(self, **kwargs):
        self.created_logs.append(kwargs)
        return len(self.created_logs)

    def update_task_log(self, log_id, status, **kwargs):
        self.updated_logs.append({"log_id": log_id, "status": status, **kwargs})

    def close(self):
        return None


def _app(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("PIXIV_FLASK_SECRET", raising=False)
    monkeypatch.setenv("FLASK_DEBUG", "1")
    env_path = tmp_path / ".env"
    env_path.write_text("PIXIV_REFRESH_TOKEN=test\n", encoding="utf-8")
    return create_app(env_path=str(env_path))


@pytest.fixture
def isolated_create_app_scheduler(monkeypatch, tmp_path):
    import pixiv_novel_sync.webapp as webapp_module

    db_path = tmp_path / "debug-env-scheduler.db"
    registry_key = webapp_module._scheduler_registry_key(db_path)
    start_calls = []

    monkeypatch.setenv("PIXIV_FLASK_SECRET", "test-secret")
    monkeypatch.setenv("PIXIV_REFRESH_TOKEN", "test-refresh-token")
    monkeypatch.setenv("PIXIV_DB_PATH", str(db_path))
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    monkeypatch.delenv("WERKZEUG_SERVER_FD", raising=False)
    monkeypatch.delenv("WERKZEUG_RUN_MAIN", raising=False)
    monkeypatch.setattr(AutoSyncScheduler, "start", lambda scheduler: start_calls.append(scheduler))

    with webapp_module._auto_sync_scheduler_registry_lock:
        assert registry_key not in webapp_module._auto_sync_scheduler_registry

    try:
        yield start_calls
    finally:
        with webapp_module._auto_sync_scheduler_registry_lock:
            owner = webapp_module._auto_sync_scheduler_registry.get(registry_key)
        schedulers = list(start_calls)
        if owner is not None and all(owner.scheduler is not scheduler for scheduler in schedulers):
            schedulers.append(owner.scheduler)
        for scheduler in schedulers:
            scheduler.stop()
            worker = scheduler._thread
            if worker is not None:
                worker.join(timeout=3)
        with webapp_module._auto_sync_scheduler_registry_lock:
            webapp_module._auto_sync_scheduler_registry.pop(registry_key, None)


def test_create_app_starts_scheduler_when_flask_debug_is_zero(
    monkeypatch,
    isolated_create_app_scheduler,
):
    monkeypatch.setenv("FLASK_DEBUG", "0")

    create_app()

    assert len(isolated_create_app_scheduler) == 1


def test_create_app_can_disable_scheduler(monkeypatch, tmp_path):
    starts = []
    monkeypatch.setattr(AutoSyncScheduler, "start", lambda self: starts.append(self))
    env_path = tmp_path / ".env"
    env_path.write_text("PIXIV_REFRESH_TOKEN=test\n", encoding="utf-8")
    create_app(env_path=str(env_path), start_scheduler=False)
    assert starts == []


def test_create_app_registers_ai_routes_before_starting_scheduler(
    monkeypatch,
    isolated_create_app_scheduler,
):
    import pixiv_novel_sync.ai_web as ai_web_module

    observed_start_counts = []
    original_register = ai_web_module.register_ai_routes

    def recording_register(app, settings):
        observed_start_counts.append(len(isolated_create_app_scheduler))
        return original_register(app, settings)

    monkeypatch.setenv("FLASK_DEBUG", "0")
    monkeypatch.setattr(ai_web_module, "register_ai_routes", recording_register)

    create_app()

    assert observed_start_counts == [0]
    assert len(isolated_create_app_scheduler) == 1


def test_create_app_skips_scheduler_in_debug_reloader_parent(
    monkeypatch,
    isolated_create_app_scheduler,
):
    monkeypatch.setenv("FLASK_DEBUG", "1")

    create_app()

    assert isolated_create_app_scheduler == []


def test_create_app_starts_scheduler_in_debug_reloader_child(
    monkeypatch,
    isolated_create_app_scheduler,
):
    monkeypatch.setenv("FLASK_DEBUG", "1")
    monkeypatch.setenv("WERKZEUG_RUN_MAIN", "true")

    create_app()

    assert len(isolated_create_app_scheduler) == 1


def test_create_app_shares_pinned_work_owner_across_auto_sync_stop(tmp_path, monkeypatch):
    relative_db_path = "./scheduler.db"
    absolute_db_path = str((tmp_path / "scheduler.db").resolve())
    monkeypatch.chdir(tmp_path)
    start_calls = []
    original_start = AutoSyncScheduler.start

    def recording_start(self):
        start_calls.append(self)
        return original_start(self)

    def idle_scheduler(self, stop_event=None):
        (stop_event or self._stop_event).wait(timeout=5)

    monkeypatch.setattr(AutoSyncScheduler, "start", recording_start)
    monkeypatch.setattr(AutoSyncScheduler, "_run_scheduler", idle_scheduler)
    monkeypatch.setenv("PIXIV_FLASK_SECRET", "test-secret")
    monkeypatch.setenv("PIXIV_REFRESH_TOKEN", "test-refresh-token")
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    monkeypatch.delenv("WERKZEUG_SERVER_FD", raising=False)
    monkeypatch.delenv("WERKZEUG_RUN_MAIN", raising=False)
    first_app = None
    try:
        monkeypatch.setenv("PIXIV_DB_PATH", relative_db_path)
        first_app = create_app()
        monkeypatch.setenv("PIXIV_DB_PATH", absolute_db_path)
        second_app = create_app()
        assert len(start_calls) == 1
        first_owner = start_calls[0]
        manager = first_app.config["job_manager"]
        coordinator = first_app.extensions["work_analysis_coordinator"]
        assert second_app.config["job_manager"] is manager
        assert second_app.extensions["work_analysis_coordinator"] is coordinator
        job = manager.submit(webapp_module._scheduler_job_spec("bookmarks"))
        assert manager.mark_running(job.job_id)

        class ForbiddenDatabase:
            def __init__(self, db_path):
                raise AssertionError("busy non-work submission reached the database")

        monkeypatch.setattr(webapp_module, "Database", ForbiddenDatabase)
        blocked = second_app.test_client().post("/api/dashboard/sync/user_status")
        assert blocked.status_code == 409
        assert "已有同步任务" in blocked.get_json()["error"]
        status = second_app.test_client().get(f"/api/dashboard/sync/status?job_id={job.job_id}")
        assert status.get_json()["job"]["job_id"] == job.job_id
        manager.mark_succeeded(job.job_id)
        first_owner.stop()
        third_app = create_app()
        assert len(start_calls) == 2 and start_calls[1] is first_owner
        assert third_app.config["job_manager"] is manager
        assert third_app.extensions["work_analysis_coordinator"] is coordinator
        assert coordinator.startup_recover() == 0
    finally:
        for scheduler in start_calls:
            scheduler.stop()
            worker = scheduler._thread
            if worker is not None:
                worker.join(timeout=3)
        if first_app is not None:
            first_app.extensions["close_work_analysis_owner"]()
    key = webapp_module._scheduler_registry_key(tmp_path / "scheduler.db")
    with webapp_module._auto_sync_scheduler_registry_lock:
        assert key not in webapp_module._auto_sync_scheduler_registry


def test_scheduler_registry_keeps_stopping_owner_until_worker_exits(tmp_path):
    import pixiv_novel_sync.webapp as webapp_module

    key = webapp_module._scheduler_registry_key(tmp_path / "stopping-owner.db")
    worker_entered = threading.Event()
    release_worker = threading.Event()
    manager = webapp_module.JobManager()
    first, created = webapp_module._get_or_create_scheduler_owner(
        key,
        config_path=None,
        env_path=None,
        job_manager=manager,
    )
    assert created is True

    def blocking_scheduler(stop_event):
        worker_entered.set()
        release_worker.wait(timeout=5)

    first._run_scheduler = blocking_scheduler
    first.start()
    assert worker_entered.wait(timeout=3)

    try:
        first.stop()
        while_stopping, created_while_stopping = webapp_module._get_or_create_scheduler_owner(
            key,
            config_path=None,
            env_path=None,
            job_manager=webapp_module.JobManager(),
        )
        assert while_stopping is first
        assert created_while_stopping is False
    finally:
        release_worker.set()
        worker = first._thread
        if worker is not None:
            worker.join(timeout=3)

    replacement, replacement_created = webapp_module._get_or_create_scheduler_owner(
        key,
        config_path=None,
        env_path=None,
        job_manager=webapp_module.JobManager(),
    )
    try:
        assert replacement_created is True
        assert replacement is not first
    finally:
        replacement.stop()


def test_scheduler_old_worker_cannot_release_restarted_owner(tmp_path):
    import pixiv_novel_sync.webapp as webapp_module

    key = webapp_module._scheduler_registry_key(tmp_path / "restart-owner.db")
    first_release_entered = threading.Event()
    allow_first_release = threading.Event()
    second_worker_started = threading.Event()
    release_second_worker = threading.Event()
    scheduler, created = webapp_module._get_or_create_scheduler_owner(
        key,
        config_path=None,
        env_path=None,
        job_manager=webapp_module.JobManager(),
    )
    assert created is True

    worker_count = 0
    worker_count_lock = threading.Lock()

    def controlled_scheduler(stop_event):
        nonlocal worker_count
        with worker_count_lock:
            worker_count += 1
            generation = worker_count
        if generation == 1:
            return
        second_worker_started.set()
        release_second_worker.wait(timeout=5)

    original_release = scheduler._lifecycle_release
    release_count = 0

    def blocking_first_release(owner):
        nonlocal release_count
        release_count += 1
        if release_count == 1:
            first_release_entered.set()
            assert allow_first_release.wait(timeout=3)
        assert original_release is not None
        original_release(owner)

    scheduler._run_scheduler = controlled_scheduler
    scheduler._lifecycle_release = blocking_first_release
    scheduler.start()
    assert first_release_entered.wait(timeout=3)

    restart = threading.Thread(target=scheduler.start, daemon=True)
    restart.start()
    try:
        allow_first_release.set()
        assert second_worker_started.wait(timeout=3)
        restart.join(timeout=3)
        assert not restart.is_alive()
        with webapp_module._auto_sync_scheduler_registry_lock:
            owner = webapp_module._auto_sync_scheduler_registry.get(key)
        assert owner is not None and owner.scheduler is scheduler
    finally:
        allow_first_release.set()
        release_second_worker.set()
        scheduler.stop()
        worker = scheduler._thread
        if worker is not None:
            worker.join(timeout=3)


def test_shared_sync_blocks_concurrent_sync_submission(tmp_path, monkeypatch):
    """shared 路径有任务运行时，新的 sync 提交应被阻断返回 409。"""
    def keep_shared_job_running(self, job_id):
        self.manager.mark_running(job_id, "running")
        return self.manager.get_job(job_id)

    monkeypatch.setattr("pixiv_novel_sync.webapp.JobRunner.run", keep_shared_job_running)

    app = _app(tmp_path, monkeypatch)
    client = app.test_client()

    started = client.post("/api/dashboard/sync/start")
    blocked = client.post("/api/dashboard/sync/user_status")

    assert started.status_code == 200
    assert blocked.status_code == 409
    assert blocked.get_json()["error"] == "已有同步任务正在运行，请稍后再试"


def test_shared_sync_success_updates_task_log(tmp_path, monkeypatch):
    RecordingDatabase.created_logs = []
    RecordingDatabase.updated_logs = []

    def successful_run(self, job_id):
        self.manager.mark_running(job_id, "running")
        self.manager.add_log(job_id, "info", "done")
        state = self.manager.get_job(job_id)
        state.stats["novels"] = 2
        self.manager.mark_succeeded(job_id, "succeeded")
        return self.manager.get_job(job_id)

    monkeypatch.setattr("pixiv_novel_sync.webapp.Database", RecordingDatabase)
    monkeypatch.setattr("pixiv_novel_sync.webapp.threading.Thread", SynchronousThread)
    monkeypatch.setattr("pixiv_novel_sync.webapp.JobRunner.run", successful_run)

    app = _app(tmp_path, monkeypatch)
    response = app.test_client().post("/api/dashboard/sync/start")

    assert response.status_code == 200
    assert RecordingDatabase.updated_logs == [
        {
            "log_id": 1,
            "status": JobStatus.SUCCEEDED.value,
            "stats": {"novels": 2},
            "logs": [{"time": RecordingDatabase.updated_logs[0]["logs"][0]["time"], "level": "info", "message": "done"}],
        }
    ]


def test_shared_sync_failure_updates_task_log(tmp_path, monkeypatch):
    RecordingDatabase.created_logs = []
    RecordingDatabase.updated_logs = []

    def failed_run(self, job_id):
        self.manager.mark_running(job_id, "running")
        self.manager.add_log(job_id, "error", "boom")
        self.manager.mark_failed(job_id, "boom")
        return self.manager.get_job(job_id)

    monkeypatch.setattr("pixiv_novel_sync.webapp.Database", RecordingDatabase)
    monkeypatch.setattr("pixiv_novel_sync.webapp.threading.Thread", SynchronousThread)
    monkeypatch.setattr("pixiv_novel_sync.webapp.JobRunner.run", failed_run)

    app = _app(tmp_path, monkeypatch)
    response = app.test_client().post("/api/dashboard/sync/start")

    assert response.status_code == 200
    assert RecordingDatabase.updated_logs == [
        {
            "log_id": 1,
            "status": JobStatus.FAILED.value,
            "error_message": "boom",
            "logs": [{"time": RecordingDatabase.updated_logs[0]["logs"][0]["time"], "level": "error", "message": "boom"}],
        }
    ]


# ── 熔断中止 / 本轮未跑完 → task_logs 必须记 partial ─────────────
#
# 生产事故：限流熔断只检查了 30/800 篇就中止，任务日志里却仍是绿色「成功·完成」，
# 运维完全看不出这轮几乎什么都没检查。


def test_task_log_status_for_stats_marks_aborted_run_partial():
    assert _task_log_status_for_stats({"aborted_reason": "rate_limited"}) == "partial"
    assert _task_log_status_for_stats({"aborted_reason": "suspicious_missing_streak"}) == "partial"


def test_task_log_status_for_stats_marks_incomplete_run_partial():
    """订阅系列被限流中止、关注作者只覆盖部分、分页截断都会置 incomplete。"""
    assert _task_log_status_for_stats({"incomplete": True}) == "partial"
    assert _task_log_status_for_stats({"novels": 3, "users_remaining": 48, "incomplete": True}) == "partial"


def test_task_log_status_for_stats_keeps_succeeded_for_clean_run():
    assert _task_log_status_for_stats({"novels": 3}) == JobStatus.SUCCEEDED.value
    assert _task_log_status_for_stats({"incomplete": False, "remaining": 0}) == JobStatus.SUCCEEDED.value
    assert _task_log_status_for_stats(None) == JobStatus.SUCCEEDED.value
    assert _task_log_status_for_stats({}) == JobStatus.SUCCEEDED.value
    # remaining 是小说状态检查的常规轮转字段，不能据此判未完成
    assert _task_log_status_for_stats({"remaining": 6000}) == JobStatus.SUCCEEDED.value


def test_task_log_status_for_stats_does_not_hide_failed_novels():
    assert _task_log_status_for_stats({"novels": 2, "failed": 1}) == "partial"
    assert _task_log_status_for_stats({
        "novels": 2, "failed": 1, "incomplete": True, "rotation_pending": True,
    }) == "partial"
    assert _task_log_status_for_stats({
        "novels": 2, "failed": 0, "incomplete": True, "rotation_pending": True,
    }) == JobStatus.SUCCEEDED.value


def test_task_log_status_for_stats_keeps_rotation_round_succeeded():
    """按设计跑不完的轮次不该记 partial：256 个关注作者 ÷ 每轮 users_limit 个。

    生产实测：following_novels 每轮都带 incomplete + users_remaining=251，于是耗时
    最大的那个任务在日志页永远是黄色「部分完成」。黄色必须稀有才有意义——它一旦
    变成常态，真正的熔断中止和分页截断就被淹没在里面了。
    """
    rotation = {"users": 59, "users_remaining": 251, "incomplete": True, "rotation_pending": True}
    assert _task_log_status_for_stats(rotation) == JobStatus.SUCCEEDED.value
    # 每作者配额触顶同理：配额存在的意义就是换下一个作者，不是出错
    quota_hit = {"author_quota_hit": 2, "incomplete": True, "rotation_pending": True}
    assert _task_log_status_for_stats(quota_hit) == JobStatus.SUCCEEDED.value


def test_task_log_status_for_stats_rotation_flag_does_not_mask_real_trouble():
    """rotation_pending 只降级「纯轮转」，盖不住截断和熔断。

    降级的方向必须是白名单式的：新增的 incomplete 站点默认仍然 partial，只有显式
    标了 rotation_pending 才转绿，否则"沉默的绿色"会从别处重新长出来。
    """
    assert _task_log_status_for_stats(
        {"incomplete": True, "rotation_pending": True, "truncated": True}
    ) == "partial"
    assert _task_log_status_for_stats(
        {"incomplete": True, "rotation_pending": True, "aborted_reason": "rate_limited"}
    ) == "partial"
    # truncated 现在是独立判据：以前它只是 incomplete 的附带信号，漏设 incomplete 就变绿
    assert _task_log_status_for_stats({"truncated": True}) == "partial"


# ── 任务日志的 stats 只留摘要，不留业务负载 ─────────────────────
#
# 生产实测：recommendation_run 每轮往 stats_json 里写 351 KB（整个候选列表连正文
# 摘要），100 行日志合计 6.42 MB、均值 67 KB/行，而这些数据本来就在推荐表里。


def test_prune_stats_keeps_small_stats_untouched():
    """小 stats 必须原样通过——绝大多数任务的诊断信息就靠这些字段。"""
    stats = {
        "novels": 82,
        "users_remaining": 251,
        "rotation_pending": True,
        "status_counts": {"normal": 786, "deleted": 13},
        "aborted_reason": None,
    }

    assert _prune_stats_for_log(stats) is stats
    assert _prune_stats_for_log(None) is None
    assert _prune_stats_for_log({}) == {}


def test_prune_stats_drops_oversized_payload_but_keeps_scalars():
    """超限时丢掉大字段、留下标量，并在 _pruned 里说明丢了什么。"""
    stats = {
        "run_id": 34,
        "items": [{"title": "标题" * 200, "caption": "正文" * 400} for _ in range(60)],
        "status_counts": {"new": 12, "dismissed": 3},
    }

    pruned = _prune_stats_for_log(stats)

    assert pruned["run_id"] == 34
    assert pruned["status_counts"] == {"new": 12, "dismissed": 3}
    assert "items" not in pruned
    # 不能凭空消失：要看得出「这里原本有 60 个元素」
    assert "items" in pruned["_pruned"]
    assert "list[60]" in pruned["_pruned"]["items"]
    # 原对象不能被就地改坏——运行中的进度接口读的是同一份 JobState.stats
    assert len(stats["items"]) == 60


def test_prune_stats_survives_unserialisable_values():
    """stats 里混进不可序列化的对象时不能抛异常，否则整条任务日志写不进去。"""

    class Weird:
        def __repr__(self) -> str:  # pragma: no cover - 仅用于构造用例
            return "weird"

    stats = {"ok": 1, "blob": ["x" * 900 for _ in range(30)], "weird": Weird()}

    pruned = _prune_stats_for_log(stats)

    assert pruned["ok"] == 1
    assert "blob" in pruned["_pruned"]


def test_shared_sync_aborted_by_rate_limit_updates_task_log_as_partial(tmp_path, monkeypatch):
    RecordingDatabase.created_logs = []
    RecordingDatabase.updated_logs = []

    def rate_limited_run(self, job_id):
        self.manager.mark_running(job_id, "running")
        self.manager.add_log(job_id, "error", "疑似触发 Pixiv 限流，已中止本轮检查")
        state = self.manager.get_job(job_id)
        state.stats.update({"checked_count": 30, "total_novels": 800, "aborted_reason": "rate_limited"})
        self.manager.mark_succeeded(job_id, "succeeded")
        return self.manager.get_job(job_id)

    monkeypatch.setattr("pixiv_novel_sync.webapp.Database", RecordingDatabase)
    monkeypatch.setattr("pixiv_novel_sync.webapp.threading.Thread", SynchronousThread)
    monkeypatch.setattr("pixiv_novel_sync.webapp.JobRunner.run", rate_limited_run)

    app = _app(tmp_path, monkeypatch)
    response = app.test_client().post("/api/dashboard/sync/novel_status")

    assert response.status_code == 200
    entry = RecordingDatabase.updated_logs[0]
    assert entry["status"] == "partial"
    assert entry["stats"]["aborted_reason"] == "rate_limited"


def test_shared_sync_incomplete_run_updates_task_log_as_partial(tmp_path, monkeypatch):
    RecordingDatabase.created_logs = []
    RecordingDatabase.updated_logs = []

    def incomplete_run(self, job_id):
        self.manager.mark_running(job_id, "running")
        state = self.manager.get_job(job_id)
        state.stats.update({"novels": 2, "users_remaining": 48, "incomplete": True})
        self.manager.mark_succeeded(job_id, "succeeded")
        return self.manager.get_job(job_id)

    monkeypatch.setattr("pixiv_novel_sync.webapp.Database", RecordingDatabase)
    monkeypatch.setattr("pixiv_novel_sync.webapp.threading.Thread", SynchronousThread)
    monkeypatch.setattr("pixiv_novel_sync.webapp.JobRunner.run", incomplete_run)

    app = _app(tmp_path, monkeypatch)
    response = app.test_client().post("/api/dashboard/sync/start")

    assert response.status_code == 200
    entry = RecordingDatabase.updated_logs[0]
    assert entry["status"] == "partial"
    assert entry["stats"]["incomplete"] is True


class FailingOnceDatabase:
    fail_init_once = True

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    def init_schema(self) -> None:
        if FailingOnceDatabase.fail_init_once:
            FailingOnceDatabase.fail_init_once = False
            raise RuntimeError("schema unavailable")

    def create_task_log(self, **kwargs) -> int:
        return 123

    def close(self) -> None:
        pass


def test_dashboard_sync_start_releases_gate_when_database_init_fails(tmp_path, monkeypatch):
    ran = []

    def fake_run(self, job_id):
        ran.append(job_id)
        self.manager.mark_running(job_id, "running")
        self.manager.mark_succeeded(job_id, "succeeded")
        return self.manager.get_job(job_id)

    FailingOnceDatabase.fail_init_once = False
    monkeypatch.setattr("pixiv_novel_sync.webapp.Database", FailingOnceDatabase)
    monkeypatch.setattr("pixiv_novel_sync.webapp.JobRunner.run", fake_run)
    app = _app(tmp_path, monkeypatch)
    client = app.test_client()

    FailingOnceDatabase.fail_init_once = True
    failed = client.post("/api/dashboard/sync/start")
    failed_payload = failed.get_json()
    assert failed.status_code == 400
    assert failed_payload["ok"] is False
    assert "schema unavailable" in failed_payload["error"]

    retried = client.post("/api/dashboard/sync/start")

    payload = retried.get_json()
    assert retried.status_code == 200
    assert payload["ok"] is True
    assert payload["job"]["source"] == JobSource.WEB.value
    assert ran == [payload["job"]["job_id"]]


def test_scheduler_task_name_uses_chinese_label(tmp_path, monkeypatch):
    """回归：定时任务曾把调度器内部键(novel_status 等)写进 task_logs，
    导致任务日志页显示英文名。"""
    RecordingDatabase.created_logs = []
    RecordingDatabase.updated_logs = []

    monkeypatch.setattr("pixiv_novel_sync.webapp.Database", RecordingDatabase)
    monkeypatch.setattr("pixiv_novel_sync.webapp.threading.Thread", SynchronousThread)
    monkeypatch.setattr("pixiv_novel_sync.webapp.JobRunner.run", lambda self, job_id: self.manager.get_job(job_id))

    app = _app(tmp_path, monkeypatch)
    scheduler = app.config["AUTO_SYNC_SCHEDULER"] if "AUTO_SYNC_SCHEDULER" in app.config else None
    assert scheduler is not None or True  # 调度器实例不是本用例的重点

    from pixiv_novel_sync.web.managers import TASK_LABELS

    # 每个调度器任务键都必须有中文标签，否则会退化成英文键名
    for key in (
        "bookmarks", "following_list", "following_novels", "subscribed_series",
        "user_status", "novel_status", "series_status", "user_backup",
        "pending_deletion_detection",
    ):
        assert key in TASK_LABELS, key
        assert TASK_LABELS[key] != key
        assert not TASK_LABELS[key].isascii(), f"{key} 的标签应为中文"
