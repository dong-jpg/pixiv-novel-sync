from __future__ import annotations

from types import SimpleNamespace

import pytest

from pixiv_novel_sync.jobs import services


def test_catalog_rebuild_skips_when_nothing_was_written() -> None:
    assert services._catalog_inputs_changed({"novels": 0, "skipped": 4}) is False
    assert services._catalog_inputs_changed({"texts_updated": 1}) is True


class DummyReporter:
    def __init__(self) -> None:
        self.logs: list[tuple[str, str]] = []
        self.progress_updates: list[dict[str, object]] = []

    def add_log(self, level: str, message: str) -> None:
        self.logs.append((level, message))

    def update_progress(self, **kwargs: object) -> None:
        self.progress_updates.append(kwargs)


def test_rebuild_rescue_catalog_reports_chinese_stats(monkeypatch):
    reporter = DummyReporter()
    times = iter([10.0, 10.125])
    monkeypatch.setattr(services, "perf_counter", lambda: next(times), raising=False)
    db = SimpleNamespace(rebuild_rescue_catalog=lambda: {"items": 2, "sources": 3})

    result = services._rebuild_rescue_catalog(db, reporter)

    assert result == {
        "rescue_catalog_items": 2,
        "rescue_catalog_sources": 3,
        "rescue_catalog_duration_ms": 125,
    }
    assert reporter.logs == [("success", "救援目录刷新完成: 条目 2, 来源 3, 耗时 125 ms")]


def test_rebuild_rescue_catalog_ignores_reporter_failure(monkeypatch, caplog):
    class FailingReporter:
        def add_log(self, level, message):
            raise RuntimeError("reporter boom")

    monkeypatch.setattr(services, "perf_counter", lambda: 1.0)
    db = SimpleNamespace(rebuild_rescue_catalog=lambda: {"items": 2, "sources": 3})

    result = services._rebuild_rescue_catalog(db, FailingReporter())

    assert result["rescue_catalog_items"] == 2
    assert "救援目录日志记录失败: reporter boom" in caplog.text


class FakeConn:
    def __init__(self, users: list[tuple[int, str]]) -> None:
        self.users = users
        self.executed: list[tuple[str, tuple[object, ...]]] = []
        # 已删/已封禁且「近期复查过」的条目：模拟 series_status 的 7 天降频查询
        self.recently_rechecked: set[int] = set()

    def execute(self, query: str, params: tuple[object, ...] = ()):
        self.executed.append((query, params))
        if "SELECT user_id FROM users ORDER BY user_id" in query:
            return SimpleNamespace(fetchall=lambda: [(user_id,) for user_id, _name in self.users])
        if "SELECT name FROM users WHERE user_id = ?" in query:
            target_id = int(params[0])
            for user_id, name in self.users:
                if user_id == target_id:
                    return SimpleNamespace(fetchone=lambda: (name,))
            return SimpleNamespace(fetchone=lambda: None)
        if "SELECT series_id FROM series" in query and "status IN ('deleted', 'suspended')" in query:
            return SimpleNamespace(
                fetchall=lambda: [(sid,) for sid in sorted(self.recently_rechecked)]
            )
        raise AssertionError(f"Unexpected query: {query}")


class FakeDatabase:
    def get_watermark(self, sync_type, key="_"):
        if sync_type.startswith("following_public:"):
            return {"members": {str(item["user_id"]): "" for page in self.user_pages for item in page["items"]}}
        if sync_type.startswith("following_private:"):
            return {"members": {}}
        return None

    def __init__(self, db_path) -> None:
        self.db_path = db_path
        self.init_schema_called = False
        self.closed = False
        self.user_pages = [
            {"items": [{"user_id": 101, "name": "Alice"}], "total_pages": 2},
            {"items": [{"user_id": 202, "name": "Bob"}], "total_pages": 2},
        ]
        self.list_users_calls: list[tuple[int, int]] = []
        self.users_for_status_check_calls: list[int | None] = []
        self.user_status_upserts: list[tuple[int, str]] = []
        self.novel_ids = [11, 22]
        self.known_missing_novel_ids: set[int] = set()
        self.known_missing_series_ids: set[int] = set()
        self.known_suspended_user_ids: set[int] = set()
        self.novel_status_upserts: list[tuple[int, str]] = []
        self.status_batch_calls: list[int | None] = []
        self.pending_count_calls: list[str | None] = []
        self.pending_status_remaining = 0
        self.series_ids = [31, 42]
        self.series_status_upserts: list[tuple[int, str]] = []
        self.backup_users = [(101, "Alice"), (202, "Bob")]
        self.conn = FakeConn(self.backup_users)
        self.watermark_updates: list[tuple[str, dict[str, object]]] = []
        self.rebuild_catalog_calls = 0

    def init_schema(self) -> None:
        self.init_schema_called = True

    def close(self) -> None:
        self.closed = True

    def list_users(self, page: int = 1, page_size: int = 10, status: str = "all"):
        self.list_users_calls.append((page, page_size))
        return self.user_pages[page - 1] if page <= len(self.user_pages) else {"items": [], "total_pages": page - 1}

    def get_users_for_status_check(self, limit: int | None = None) -> list[dict[str, object]]:
        """状态检查专用轮转清单：这里直接摊平 user_pages，保持既有断言的用户顺序。"""
        self.users_for_status_check_calls.append(limit)
        users = [dict(item) for page in self.user_pages for item in page["items"]]
        return users[: int(limit)] if limit else users

    def upsert_user_status(self, user_id: int, status: str) -> None:
        self.user_status_upserts.append((user_id, status))

    def get_known_missing_novel_ids(self) -> set[int]:
        return set(self.known_missing_novel_ids)

    def get_known_missing_series_ids(self) -> set[int]:
        return set(self.known_missing_series_ids)

    def get_known_suspended_user_ids(self) -> set[int]:
        return set(self.known_suspended_user_ids)

    def get_all_novel_ids(self) -> list[int]:
        return list(self.novel_ids)

    def get_novel_ids_for_status_check(self, limit: int | None = None) -> list[int]:
        self.status_batch_calls.append(limit)
        ids = list(self.novel_ids)
        return ids[: int(limit)] if limit else ids

    def count_novels_pending_status_check(self, checked_before: str | None = None) -> int:
        self.pending_count_calls.append(checked_before)
        return self.pending_status_remaining

    def upsert_novel_status(self, novel_id: int, status: str) -> None:
        self.novel_status_upserts.append((novel_id, status))

    def get_all_series_ids(self) -> list[int]:
        return list(self.series_ids)

    def get_series_ids_for_status_check(self, limit: int | None = None) -> list[int]:
        ids = list(self.series_ids)
        return ids[: int(limit)] if limit else ids

    def upsert_series_status(self, series_id: int, status: str) -> None:
        self.series_status_upserts.append((series_id, status))

    def update_watermark(self, key: str, value: dict[str, object]) -> None:
        self.watermark_updates.append((key, value))

    def cleanup_old_pending_deletions(self, cleanup_confirmed_days: int = 7) -> dict[str, int]:
        """Phase 3.2: Mock cleanup方法"""
        return {"auto_confirmed": 0, "cleaned_up": 0}

    def rebuild_rescue_catalog(self) -> dict[str, int]:
        self.rebuild_catalog_calls += 1
        return {"items": 7, "sources": 8}


class FakeBookmarkNovelSyncService:
    def __init__(self, api, db, storage, settings) -> None:
        self.api = api
        self.db = db
        self.storage = storage
        self.settings = settings
        self.calls: list[dict[str, object]] = []
        self.detection_calls: list[dict[str, object]] = []
        self.detection_result: dict[str, object] = {
            "bookmark": {"new_pending": 1},
            "series": {"new_pending": 2},
            "new_pending": 3,
        }
        self.detection_error: Exception | None = None

    def _sync_novel(
        self,
        novel,
        restrict: str,
        download_assets: bool,
        write_markdown: bool,
        write_raw_text: bool,
        source_type: str,
        source_key: str | None = None,
    ) -> dict[str, int]:
        call = {
            "novel_id": int(novel.id),
            "restrict": restrict,
            "download_assets": download_assets,
            "write_markdown": write_markdown,
            "write_raw_text": write_raw_text,
            "source_type": source_type,
            "source_key": source_key,
        }
        self.calls.append(call)
        return {"novels": 1, "assets_downloaded": 2}

    def run_detection(self, user_id: int, restricts, progress_callback=None) -> dict[str, object]:
        self.detection_calls.append(
            {
                "user_id": user_id,
                "restricts": list(restricts),
                "progress_callback": progress_callback,
            }
        )
        if self.detection_error is not None:
            raise self.detection_error
        if progress_callback is not None:
            progress_callback("phase", {"phase": "检测收藏状态"})
            progress_callback("rate_limit", {"seconds": 1})
        return dict(self.detection_result)


class FakeApi:
    def __init__(self) -> None:
        self.user_novels_calls: list[dict[str, object]] = []
        self.user_novels_pages: dict[int, list[SimpleNamespace]] = {}
        self.parse_qs_results: dict[object, dict[str, object] | None] = {}

    def user_novels(self, **query):
        self.user_novels_calls.append(dict(query))
        user_id = int(query["user_id"])
        page = int(query.get("page", 1))
        novels = self.user_novels_pages.get(
            page,
            [SimpleNamespace(id=user_id * 10 + 1), SimpleNamespace(id=user_id * 10 + 2)],
        )
        next_url = None
        if page < len(self.user_novels_pages):
            next_url = f"page-{page + 1}"
        return SimpleNamespace(novels=novels, next_url=next_url)

    def parse_qs(self, next_url):
        return self.parse_qs_results.get(next_url)


class FakeStorage:
    def __init__(self, settings) -> None:
        self.settings = settings
        self.ensure_dirs_calls: list[list[object]] = []
        self.ensure_dirs_error: Exception | None = None

    def ensure_dirs(self, dirs: list[object]) -> None:
        self.ensure_dirs_calls.append(dirs)
        if self.ensure_dirs_error is not None:
            raise self.ensure_dirs_error


class FakeAuthManager:
    def __init__(self, pixiv_settings) -> None:
        self.pixiv_settings = pixiv_settings
        self.api = FakeApi()
        self.auth_result = SimpleNamespace(user_id=999)
        self.login_called = False

    def login(self, **kwargs):
        self.login_called = True
        return self.api, self.auth_result


@pytest.fixture
def settings(tmp_path):
    return SimpleNamespace(
        pixiv=SimpleNamespace(user_id=None),
        storage=SimpleNamespace(
            db_path=tmp_path / "test.db",
            public_dir=tmp_path / "public",
            private_dir=tmp_path / "private",
        ),
        sync=SimpleNamespace(
            delay_seconds_between_skips=0,
            download_assets=True,
            write_markdown=True,
            write_raw_text=False,
            delay_seconds_between_items=0,
            delay_seconds_between_pages=0,
        ),
    )


@pytest.fixture
def service_env(monkeypatch):
    created: dict[str, object] = {}

    def make_db(db_path):
        db = FakeDatabase(db_path)
        created["db"] = db
        return db

    def make_storage(settings):
        storage = FakeStorage(settings)
        created["storage"] = storage
        return storage

    def make_auth(pixiv_settings):
        auth = FakeAuthManager(pixiv_settings)
        created["auth"] = auth
        return auth

    def make_sync_service(api, db, storage, settings):
        sync_service = FakeBookmarkNovelSyncService(api, db, storage, settings)
        created["sync_service"] = sync_service
        return sync_service

    monkeypatch.setattr(services, "Database", make_db)
    monkeypatch.setattr(services, "FileStorage", make_storage)
    monkeypatch.setattr(services, "PixivAuthManager", make_auth)
    monkeypatch.setattr(services, "time", SimpleNamespace(sleep=lambda seconds: None))
    monkeypatch.setattr(services, "perf_counter", lambda: 1.0)
    monkeypatch.setattr(services, "BookmarkNovelSyncService", make_sync_service, raising=False)
    return created


def test_run_user_status_task_calls_user_db_and_status_checker(settings, service_env, monkeypatch):
    checked_user_ids: list[int] = []

    def fake_check(api, user_id: int) -> str:
        checked_user_ids.append(user_id)
        return {101: "normal", 202: "no_novels"}[user_id]

    monkeypatch.setattr(services, "_check_pixiv_user_status", fake_check)
    reporter = DummyReporter()

    result = services.run_user_status_task(settings, reporter=reporter)

    db = service_env["db"]
    assert checked_user_ids == [101, 202]
    # 用户状态检查必须走 last_checked_at 轮转清单，不能再用列表页的 list_users 分页：
    # 后者顺序固定，熔断一次就把队尾永久饿死（生产实测 105/298 个用户 >3 天未检查）。
    assert db.users_for_status_check_calls == [None]
    assert db.list_users_calls == []
    assert db.user_status_upserts == [(101, "normal"), (202, "no_novels")]
    assert db.closed is True
    assert result == {
        "checked_count": 2,
        "total_users": 2,
        "status_counts": {"normal": 1, "no_novels": 1},
        "stopped": False,
    }
    assert reporter.progress_updates[-1]["current"] == 2
    assert reporter.progress_updates[-1]["total"] == 2


def test_run_novel_status_task_calls_novel_db_and_status_checker(settings, service_env, monkeypatch):
    checked_novel_ids: list[int] = []

    def fake_check(api, novel_id: int) -> str:
        checked_novel_ids.append(novel_id)
        return {11: "normal", 22: "restricted"}[novel_id]

    monkeypatch.setattr(services, "_check_novel_status", fake_check)

    result = services.run_novel_status_task(settings)

    db = service_env["db"]
    assert checked_novel_ids == [11, 22]
    assert db.novel_status_upserts == [(11, "normal"), (22, "restricted")]
    assert db.closed is True
    assert result == {
        "checked_count": 2,
        "total_novels": 2,
        "status_counts": {"normal": 1, "restricted": 1},
        "stopped": False,
        "batch_size": services.NOVEL_STATUS_BATCH_SIZE,
        "remaining": 0,
        "rescue_catalog_items": 7,
        "rescue_catalog_sources": 8,
        "rescue_catalog_duration_ms": 0,
    }
    assert db.rebuild_catalog_calls == 1


def test_novel_status_task_checks_one_batch_per_round(settings, service_env, monkeypatch):
    """每轮只取一批，避免全量扫描把任务槽占满并触发限流。"""
    monkeypatch.setattr(services, "_check_novel_status", lambda api, novel_id: "normal")
    monkeypatch.setattr(
        FakeDatabase,
        "count_novels_pending_status_check",
        lambda self, checked_before=None: 4242,
        raising=False,
    )
    reporter = DummyReporter()

    result = services.run_novel_status_task(settings, reporter=reporter)

    db = service_env["db"]
    assert db.status_batch_calls == [services.NOVEL_STATUS_BATCH_SIZE]
    assert result["batch_size"] == services.NOVEL_STATUS_BATCH_SIZE
    assert result["remaining"] == 4242
    assert any("待轮转检查" in message for _level, message in reporter.logs)


def test_novel_status_task_batch_size_comes_from_settings(settings, service_env, monkeypatch):
    settings.sync.novel_status_batch_size = 1
    monkeypatch.setattr(services, "_check_novel_status", lambda api, novel_id: "normal")

    result = services.run_novel_status_task(settings)

    assert service_env["db"].status_batch_calls == [1]
    assert result["batch_size"] == 1


def test_series_status_limits_new_migrated_series_per_round(settings, service_env, monkeypatch):
    monkeypatch.setattr(FakeDatabase, "get_series_ids_for_status_check", lambda self: list(range(1, 502)))
    checked = []

    def check(api, series_id):
        checked.append(series_id)
        return "normal"

    monkeypatch.setattr(services, "_check_series_status", check)
    result = services.run_series_status_task(settings)
    assert checked == list(range(1, 301))
    assert result["series_status_remaining"] == 201 and result["rotation_pending"]


def test_user_status_without_complete_membership_does_not_scan_other_authors(settings, service_env, monkeypatch):
    monkeypatch.setattr(FakeDatabase, "get_watermark", lambda *args: None)
    monkeypatch.setattr(services, "_check_pixiv_user_status", lambda *args: pytest.fail("No complete membership"))
    result = services.run_user_status_task(settings)
    assert result["checked_count"] == 0
    assert result["aborted_reason"] == "following_snapshot_unavailable"


def test_novel_status_task_aborts_and_skips_catalog_when_rate_limited(settings, service_env, monkeypatch):
    """连续 unknown 触发熔断：中止本轮、标记原因，且不重建救援目录。"""
    monkeypatch.setattr(services, "_check_novel_status", lambda api, novel_id: "unknown")
    # 条目数跟着阈值走，别写死：阈值调整时这个测试要继续验证熔断而不是变成"跑完了"
    monkeypatch.setattr(
        FakeDatabase,
        "get_novel_ids_for_status_check",
        lambda self, limit=None: list(range(1, services.MAX_CONSECUTIVE_UNKNOWN + 6)),
        raising=False,
    )
    reporter = DummyReporter()

    result = services.run_novel_status_task(settings, reporter=reporter)

    db = service_env["db"]
    assert result["aborted_reason"] == "rate_limited"
    assert result["stopped"] is True
    assert result["checked_count"] == services.MAX_CONSECUTIVE_UNKNOWN
    assert result["status_counts"] == {"unknown": services.MAX_CONSECUTIVE_UNKNOWN}
    assert len(db.novel_status_upserts) == services.MAX_CONSECUTIVE_UNKNOWN
    assert db.rebuild_catalog_calls == 0
    assert any("疑似触发 Pixiv 限流" in message for level, message in reporter.logs if level == "error")


def test_novel_status_task_aborts_and_skips_catalog_on_deleted_streak(settings, service_env, monkeypatch):
    """连续大量 deleted 疑似限流伪装成「不存在」：中止本轮，且不重建救援目录。"""
    monkeypatch.setattr(services, "_check_novel_status", lambda api, novel_id: "deleted")
    monkeypatch.setattr(
        FakeDatabase,
        "get_novel_ids_for_status_check",
        lambda self, limit=None: list(range(1, services.MAX_CONSECUTIVE_MISSING + 20)),
        raising=False,
    )
    reporter = DummyReporter()

    result = services.run_novel_status_task(settings, reporter=reporter)

    db = service_env["db"]
    assert result["aborted_reason"] == "suspicious_missing_streak"
    assert result["stopped"] is True
    assert result["checked_count"] == services.MAX_CONSECUTIVE_MISSING
    assert db.rebuild_catalog_calls == 0
    assert any(
        "疑似 API 限流伪装成不存在" in message for level, message in reporter.logs if level == "error"
    )


def test_novel_status_task_rebuilds_catalog_after_success(settings, service_env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        services,
        "_process_status_items",
        lambda **kwargs: {"checked_novels": 1},
    )
    monkeypatch.setattr(
        FakeDatabase,
        "rebuild_rescue_catalog",
        lambda self: calls.append(True) or {"items": 1},
        raising=False,
    )

    result = services.run_novel_status_task(settings)

    assert result["rescue_catalog_items"] == 1
    assert calls == [True]


def test_novel_status_task_keeps_stats_when_catalog_rebuild_fails(settings, service_env, monkeypatch):
    reporter = DummyReporter()
    monkeypatch.setattr(
        services,
        "_process_status_items",
        lambda **kwargs: {"checked_novels": 1, "stopped": False},
    )

    def fail_rebuild(self):
        raise RuntimeError("catalog boom")

    monkeypatch.setattr(FakeDatabase, "rebuild_rescue_catalog", fail_rebuild, raising=False)

    result = services.run_novel_status_task(settings, reporter=reporter)

    assert result == {
        "checked_novels": 1,
        "stopped": False,
        "batch_size": services.NOVEL_STATUS_BATCH_SIZE,
        "remaining": 0,
    }
    assert [log for log in reporter.logs if log[0] == "warning"] == [
        ("warning", "救援目录刷新失败: catalog boom")
    ]


def test_run_series_status_task_calls_series_db_and_status_checker(settings, service_env, monkeypatch):
    checked_series_ids: list[int] = []

    def fake_check(api, series_id: int) -> str:
        checked_series_ids.append(series_id)
        return {31: "normal", 42: "deleted"}[series_id]

    monkeypatch.setattr(services, "_check_series_status", fake_check)

    result = services.run_series_status_task(settings)

    db = service_env["db"]
    assert checked_series_ids == [31, 42]
    assert db.series_status_upserts == [(31, "normal"), (42, "deleted")]
    assert db.closed is True
    assert result == {
        "checked_count": 2,
        "total_series": 2,
        "status_counts": {"normal": 1, "deleted": 1},
        "stopped": False,
        "rescue_catalog_items": 7,
        "rescue_catalog_sources": 8,
        "rescue_catalog_duration_ms": 0,
    }
    assert db.rebuild_catalog_calls == 1


def test_series_status_task_rebuilds_catalog_after_success(settings, service_env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        services,
        "_process_status_items",
        lambda **kwargs: {"checked_series": 1},
    )
    monkeypatch.setattr(
        FakeDatabase,
        "rebuild_rescue_catalog",
        lambda self: calls.append(True) or {"items": 2},
        raising=False,
    )

    result = services.run_series_status_task(settings)

    assert result["rescue_catalog_items"] == 2
    assert calls == [True]


@pytest.mark.parametrize("runner_name", ["run_novel_status_task", "run_series_status_task"])
def test_status_tasks_do_not_rebuild_catalog_when_stopped(
    runner_name, settings, service_env, monkeypatch
):
    monkeypatch.setattr(
        services,
        "_process_status_items",
        lambda **kwargs: {"checked_count": 1, "stopped": True},
    )

    result = getattr(services, runner_name)(settings)

    assert result["stopped"] is True
    assert service_env["db"].rebuild_catalog_calls == 0


@pytest.mark.parametrize("runner_name", ["run_novel_status_task", "run_series_status_task"])
def test_status_tasks_skip_rebuild_when_cancelled_after_business_success(
    runner_name, settings, service_env, monkeypatch
):
    monkeypatch.setattr(
        services,
        "_process_status_items",
        lambda **kwargs: {"checked_count": 1, "stopped": False},
    )

    result = getattr(services, runner_name)(settings, stop_requested=lambda: True)

    assert result["stopped"] is True
    assert service_env["db"].rebuild_catalog_calls == 0


@pytest.mark.parametrize("runner_name", ["run_novel_status_task", "run_series_status_task"])
def test_status_tasks_skip_rebuild_when_finalization_claim_is_rejected(
    runner_name, settings, service_env, monkeypatch
):
    claim_calls = []
    monkeypatch.setattr(
        services,
        "_process_status_items",
        lambda **kwargs: {"checked_count": 1, "stopped": False},
    )

    result = getattr(services, runner_name)(
        settings,
        claim_finalization=lambda: claim_calls.append(True) or False,
    )

    assert result["stopped"] is True
    assert claim_calls == [True]
    assert service_env["db"].rebuild_catalog_calls == 0


@pytest.mark.parametrize("error", [RuntimeError("status boom"), InterruptedError("cancelled")])
def test_novel_status_task_propagates_business_failure_without_rebuild(
    error, settings, service_env, monkeypatch
):
    def fail_status_items(**kwargs):
        raise error

    monkeypatch.setattr(services, "_process_status_items", fail_status_items)

    with pytest.raises(type(error), match=str(error)):
        services.run_novel_status_task(settings)

    assert service_env["db"].rebuild_catalog_calls == 0
    assert service_env["db"].closed is True


def test_run_user_status_task_stops_when_requested(settings, service_env, monkeypatch):
    monkeypatch.setattr(services, "_check_pixiv_user_status", lambda api, user_id: "normal")
    stop_calls = iter([False, True])

    result = services.run_user_status_task(settings, stop_requested=lambda: next(stop_calls))

    db = service_env["db"]
    assert db.user_status_upserts == [(101, "normal")]
    assert result == {
        "checked_count": 1,
        "total_users": 2,
        "status_counts": {"normal": 1},
        "stopped": True,
    }


def test_run_novel_status_task_accepts_missing_reporter(settings, service_env, monkeypatch):
    monkeypatch.setattr(services, "_check_novel_status", lambda api, novel_id: "normal")

    result = services.run_novel_status_task(settings, reporter=None)

    assert result["checked_count"] == 2
    assert result["stopped"] is False


def test_run_user_backup_task_syncs_target_user_novels_with_expected_options(settings, service_env):
    reporter = DummyReporter()

    result = services.run_user_backup_task(settings, user_id=202, reporter=reporter)

    auth = service_env["auth"]
    db = service_env["db"]
    storage = service_env["storage"]
    sync_service = service_env["sync_service"]

    assert settings.pixiv.user_id == 999
    assert sync_service.api is auth.api
    assert sync_service.db is db
    assert sync_service.storage is storage
    assert sync_service.settings is settings
    assert auth.api.user_novels_calls == [{"user_id": 202}]
    assert sync_service.calls == [
        {
            "novel_id": 2021,
            # 全量备份不知道作品属于哪个收藏列表，传 None 沿用已归档的 restrict（S10）
            "restrict": None,
            "download_assets": True,
            "write_markdown": True,
            "write_raw_text": False,
            "source_type": "user_backup",
            "source_key": "202",
        },
        {
            "novel_id": 2022,
            "restrict": None,
            "download_assets": True,
            "write_markdown": True,
            "write_raw_text": False,
            "source_type": "user_backup",
            "source_key": "202",
        },
    ]
    assert db.closed is True
    assert result == {
        "user_id": 202,
        "novels_created": 0, "metadata_updated": 0, "texts_updated": 0,
        "failed_assets": 0, "assets_repaired": 0, "body_rechecks": 0,
        "novels": 2,
        "skipped": 0,
        # 没有上次全部重抓的记录 => 本轮全部重抓（P19）
        "skipped_archived": 0,
        "full_refresh": True,
        "assets_downloaded": 4,
        "stopped": False,
        "rescue_catalog_items": 7,
        "rescue_catalog_sources": 8,
        "rescue_catalog_duration_ms": 0,
    }
    assert db.rebuild_catalog_calls == 1
    assert reporter.progress_updates[-1]["current"] == 2
    assert reporter.progress_updates[-1]["total"] == 2


def test_user_backup_task_rebuilds_catalog_after_success(settings, service_env, monkeypatch):
    calls = []
    monkeypatch.setattr(
        FakeDatabase,
        "rebuild_rescue_catalog",
        lambda self: calls.append(True) or {"items": 4, "sources": 5},
        raising=False,
    )

    result = services.run_user_backup_task(settings, user_id=202)

    assert result["rescue_catalog_items"] == 4
    assert result["rescue_catalog_sources"] == 5
    assert calls == [True]


def test_user_backup_skips_rebuild_when_cancelled_after_last_novel(
    settings, service_env
):
    stop_calls = iter([False, False, False, False, True])

    result = services.run_user_backup_task(
        settings,
        user_id=101,
        stop_requested=lambda: next(stop_calls),
    )

    assert result["stopped"] is True
    assert service_env["db"].rebuild_catalog_calls == 0


def test_user_backup_skips_rebuild_when_finalization_claim_is_rejected(
    settings, service_env
):
    claim_calls = []

    result = services.run_user_backup_task(
        settings,
        user_id=101,
        claim_finalization=lambda: claim_calls.append(True) or False,
    )

    assert result["stopped"] is True
    assert claim_calls == [True]
    assert service_env["db"].rebuild_catalog_calls == 0


def test_run_user_backup_task_accepts_missing_reporter(settings, service_env):
    result = services.run_user_backup_task(settings, user_id=101, reporter=None)

    assert result["user_id"] == 101
    assert result["novels"] == 2
    assert result["stopped"] is False


def test_run_pending_deletion_detection_task_calls_service_and_returns_stats(settings, service_env):
    settings.sync.bookmark_restricts = ["public", "private"]
    reporter = DummyReporter()

    result = services.run_pending_deletion_detection_task(settings, reporter=reporter)

    auth = service_env["auth"]
    db = service_env["db"]
    storage = service_env["storage"]
    sync_service = service_env["sync_service"]

    assert settings.pixiv.user_id == 999
    assert sync_service.api is auth.api
    assert sync_service.db is db
    assert sync_service.storage is storage
    assert sync_service.settings is settings
    assert sync_service.detection_calls == [
        {
            "user_id": 999,
            "restricts": ["public", "private"],
            "progress_callback": sync_service.detection_calls[0]["progress_callback"],
        }
    ]
    assert db.closed is True
    # 检测写完 pending_deletions 后重建拯救目录：拯救页按「有没有 pending 行」排除条目，
    # 不重建就要等下一个同步任务才生效。rescue_catalog_duration_ms 是非确定计时，单列断言。
    assert result["bookmark"] == {"new_pending": 1}
    assert result["series"] == {"new_pending": 2}
    assert result["new_pending"] == 3
    assert result["stopped"] is False
    assert result["auto_confirmed"] == 0  # Phase 3.2: cleanup结果
    assert result["cleaned_up"] == 0
    assert result["rescue_catalog_items"] == 7
    assert result["rescue_catalog_sources"] == 8
    assert db.rebuild_catalog_calls == 1
    assert reporter.logs[0] == ("info", "=== 开始检测取消收藏/追更 ===")
    assert reporter.logs[1] == ("success", "登录成功, 用户ID: 999")
    assert ("success", "检测完成: 发现 3 条新的待确认记录") in reporter.logs
    # 目录刷新是收尾步骤，所以它才是最后一条
    assert reporter.logs[-1][0] == "success"
    assert reporter.logs[-1][1].startswith("救援目录刷新完成")
    assert reporter.progress_updates == [{"phase": "pending_deletion_detection", "current": 0, "total": 0}]



def test_run_pending_deletion_detection_task_preserves_existing_stopped_flag(settings, service_env, monkeypatch):
    original_factory = services.BookmarkNovelSyncService

    def make_sync_service(api, db, storage, settings):
        sync_service = original_factory(api, db, storage, settings)
        sync_service.detection_result = {
            "bookmark": {"new_pending": 0},
            "series": {"new_pending": 0},
            "new_pending": 0,
            "stopped": True,
        }
        service_env["sync_service"] = sync_service
        return sync_service

    monkeypatch.setattr(services, "BookmarkNovelSyncService", make_sync_service)

    result = services.run_pending_deletion_detection_task(settings)

    assert result["stopped"] is True
    # 中止时不重建目录：半途状态不该写进去（与 _run_status_task 同一语义）
    assert "rescue_catalog_items" not in result
    assert service_env["db"].rebuild_catalog_calls == 0
    assert service_env["db"].closed is True

    monkeypatch.setattr(services, "BookmarkNovelSyncService", original_factory)



def test_pending_detection_lifts_nested_abort_markers_to_the_top_level(settings, service_env, monkeypatch):
    """回归（审查 2026-10-28 S4）：收藏翻页失败、追更清单拉不到时，中止标记嵌在
    bookmark / series 子字典里，任务日志的 partial 判定只看顶层，这一轮记成绿色。"""
    from pixiv_novel_sync.webapp import _task_log_status_for_stats

    original_factory = services.BookmarkNovelSyncService

    def make_sync_service(api, db, storage, settings):
        sync_service = original_factory(api, db, storage, settings)
        sync_service.detection_result = {
            "bookmark": {"new_pending": 0, "truncated": True, "incomplete": True, "aborted_reason": "fetch_failed"},
            "series": {"new_pending": 0, "skipped_no_remote": 1, "aborted_reason": "watchlist_unavailable"},
            "new_pending": 0,
        }
        return sync_service

    monkeypatch.setattr(services, "BookmarkNovelSyncService", make_sync_service)

    result = services.run_pending_deletion_detection_task(settings)

    assert result["aborted_reason"] == "fetch_failed"
    assert result["truncated"] is True
    assert result["incomplete"] is True
    assert _task_log_status_for_stats(result) == "partial"


def test_pending_detection_without_sub_aborts_stays_green(settings, service_env):
    from pixiv_novel_sync.webapp import _task_log_status_for_stats

    result = services.run_pending_deletion_detection_task(settings)

    assert "aborted_reason" not in result
    assert "incomplete" not in result
    assert _task_log_status_for_stats(result) == "succeeded"


def test_run_pending_deletion_detection_task_returns_stopped_when_cancelled_during_detection(
    settings, service_env
):
    stop_calls = iter([False, False, False, True])

    result = services.run_pending_deletion_detection_task(settings, stop_requested=lambda: next(stop_calls))

    assert result == {
        "bookmark": {},
        "series": {},
        "new_pending": 0,
        "stopped": True,
    }
    assert service_env["db"].closed is True



def test_run_pending_deletion_detection_task_accepts_missing_reporter(settings, service_env):
    result = services.run_pending_deletion_detection_task(settings, reporter=None)

    assert result["bookmark"] == {"new_pending": 1}
    assert result["series"] == {"new_pending": 2}
    assert result["new_pending"] == 3
    assert result["stopped"] is False
    assert result["auto_confirmed"] == 0  # Phase 3.2
    assert result["cleaned_up"] == 0
    assert result["rescue_catalog_items"] == 7
    assert service_env["db"].closed is True



def test_run_pending_deletion_detection_task_stops_before_initialization_when_requested(settings, service_env):
    result = services.run_pending_deletion_detection_task(settings, stop_requested=lambda: True)

    assert "auth" not in service_env
    assert "db" not in service_env
    assert "storage" not in service_env
    assert "sync_service" not in service_env
    assert result == {
        "bookmark": {},
        "series": {},
        "new_pending": 0,
        "stopped": True,
    }
    assert settings.pixiv.user_id is None



def test_run_pending_deletion_detection_task_closes_db_when_storage_init_fails(settings, service_env, monkeypatch):
    storage = service_env.setdefault("storage", FakeStorage(settings))
    storage.ensure_dirs_error = RuntimeError("storage init failed")
    monkeypatch.setattr(services, "FileStorage", lambda current_settings: storage)

    with pytest.raises(RuntimeError, match="storage init failed"):
        services.run_pending_deletion_detection_task(settings)

    assert service_env["db"].init_schema_called is True
    assert service_env["db"].closed is True
    assert "sync_service" not in service_env
    assert settings.pixiv.user_id == 999



def test_run_pending_deletion_detection_task_closes_db_and_propagates_errors(settings, service_env, monkeypatch):
    original_factory = services.BookmarkNovelSyncService

    def make_sync_service(api, db, storage, settings):
        sync_service = original_factory(api, db, storage, settings)
        sync_service.detection_error = RuntimeError("boom")
        service_env["sync_service"] = sync_service
        return sync_service

    monkeypatch.setattr(services, "BookmarkNovelSyncService", make_sync_service)

    with pytest.raises(RuntimeError, match="boom"):
        services.run_pending_deletion_detection_task(settings)

    assert service_env["db"].closed is True
    assert settings.pixiv.user_id == 999

    monkeypatch.setattr(services, "BookmarkNovelSyncService", original_factory)



def test_run_user_backup_task_stops_before_initialization_when_requested(settings, service_env):
    result = services.run_user_backup_task(settings, user_id=101, stop_requested=lambda: True)

    assert "auth" not in service_env
    assert "db" not in service_env
    assert "storage" not in service_env
    assert "sync_service" not in service_env
    assert result == {
        "user_id": 101,
        "novels": 0,
        "skipped": 0,
        "assets_downloaded": 0,
        "stopped": True,
    }
    assert settings.pixiv.user_id is None


def test_run_user_backup_task_raises_on_failed_sync_counter_and_closes_db(settings, service_env, monkeypatch):
    original_factory = services.BookmarkNovelSyncService

    def make_sync_service(api, db, storage, settings):
        sync_service = original_factory(api, db, storage, settings)

        def fail_sync(*args, **kwargs):
            return {"novels": 0, "skipped": 0, "assets_downloaded": 0, "failed": 1}

        sync_service._sync_novel = fail_sync
        service_env["sync_service"] = sync_service
        return sync_service

    monkeypatch.setattr(services, "BookmarkNovelSyncService", make_sync_service)
    # 失败比例要处理满 USER_BACKUP_FAILURE_MIN_SAMPLE 本才判，所以给够 10 本、全部失败
    auth = FakeAuthManager(settings.pixiv)
    auth.api.user_novels_pages = {1: [SimpleNamespace(id=1010 + i) for i in range(10)]}
    service_env["auth"] = auth
    monkeypatch.setattr(services, "PixivAuthManager", lambda pixiv_settings: auth)

    with pytest.raises(RuntimeError, match="backup aborted.*threshold exceeded"):
        services.run_user_backup_task(settings, user_id=101)

    assert service_env["db"].closed is True
    assert service_env["auth"].api.user_novels_calls == [{"user_id": 101}]

    monkeypatch.setattr(services, "BookmarkNovelSyncService", original_factory)




def test_run_user_backup_task_closes_db_on_sync_error(settings, service_env, monkeypatch):
    original_factory = services.BookmarkNovelSyncService

    def make_sync_service(api, db, storage, settings):
        sync_service = original_factory(api, db, storage, settings)

        def raise_sync_error(*args, **kwargs):
            raise RuntimeError("boom")

        sync_service._sync_novel = raise_sync_error
        service_env["sync_service"] = sync_service
        return sync_service

    monkeypatch.setattr(services, "BookmarkNovelSyncService", make_sync_service)

    with pytest.raises(RuntimeError, match="boom"):
        services.run_user_backup_task(settings, user_id=101)

    assert service_env["db"].closed is True
    assert service_env["auth"].api.user_novels_calls == [{"user_id": 101}]
    assert settings.pixiv.user_id == 999
    assert service_env["storage"].ensure_dirs_calls
    assert service_env["db"].init_schema_called is True
    assert service_env["db"].watermark_updates == []
    assert service_env["db"].conn.executed[-1] == ("SELECT name FROM users WHERE user_id = ?", (101,))
    assert service_env["auth"].api.parse_qs(None) is None
    assert "sync_service" in service_env
    assert service_env["db"].rebuild_catalog_calls == 0

    monkeypatch.setattr(services, "BookmarkNovelSyncService", original_factory)



def test_run_user_backup_task_closes_db_after_success(settings, service_env):
    services.run_user_backup_task(settings, user_id=101)

    assert service_env["db"].closed is True


def test_run_user_backup_task_stops_before_syncing_next_page_and_closes_db(settings, service_env, monkeypatch):
    settings.pixiv.user_id = 999
    auth = FakeAuthManager(settings.pixiv)
    auth.api.user_novels_pages = {
        1: [SimpleNamespace(id=1011), SimpleNamespace(id=1012)],
        2: [SimpleNamespace(id=1013)],
    }
    auth.api.parse_qs_results = {"page-2": {"user_id": 101, "offset": 2}}
    service_env["auth"] = auth
    monkeypatch.setattr(services, "PixivAuthManager", lambda pixiv_settings: auth)
    stop_calls = iter([False, False, False, False, True])

    result = services.run_user_backup_task(settings, user_id=101, stop_requested=lambda: next(stop_calls))

    assert result == {
        "user_id": 101,
        "novels": 2,
        "novels_created": 0, "metadata_updated": 0, "texts_updated": 0,
        "failed_assets": 0, "assets_repaired": 0, "body_rechecks": 0,
        "skipped": 0,
        # 没有上次全部重抓的记录 => 本轮全部重抓（P19）
        "skipped_archived": 0,
        "full_refresh": True,
        "assets_downloaded": 4,
        "stopped": True,
    }
    assert auth.api.user_novels_calls == [{"user_id": 101}]
    assert [call["novel_id"] for call in service_env["sync_service"].calls] == [1011, 1012]
    assert service_env["db"].closed is True
    assert service_env["db"].rebuild_catalog_calls == 0



def test_run_user_backup_task_stops_before_syncing_next_novel_and_closes_db(settings, service_env):
    stop_calls = iter([False, False, False, True])

    result = services.run_user_backup_task(settings, user_id=101, stop_requested=lambda: next(stop_calls))

    assert result == {
        "user_id": 101,
        "novels": 1,
        "novels_created": 0, "metadata_updated": 0, "texts_updated": 0,
        "failed_assets": 0, "assets_repaired": 0, "body_rechecks": 0,
        "skipped": 0,
        # 没有上次全部重抓的记录 => 本轮全部重抓（P19）
        "skipped_archived": 0,
        "full_refresh": True,
        "assets_downloaded": 2,
        "stopped": True,
    }
    assert [call["novel_id"] for call in service_env["sync_service"].calls] == [1011]
    assert service_env["db"].closed is True
    assert service_env["db"].rebuild_catalog_calls == 0


def test_sleep_with_cancel_returns_true_when_cancel_requested(monkeypatch):
    slept: list[float] = []
    stop_calls = iter([False, True])
    monkeypatch.setattr(services.time, "sleep", lambda seconds: slept.append(seconds))

    result = services._sleep_with_cancel(1.0, lambda: next(stop_calls), interval=0.25)

    assert result is True
    assert slept == [0.25]


def test_sleep_with_cancel_sleeps_remaining_time_without_cancel(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(services.time, "sleep", lambda seconds: slept.append(seconds))

    result = services._sleep_with_cancel(0.6, lambda: False, interval=0.25)

    assert result is False
    assert slept == [0.25, 0.25, 0.09999999999999998]


def test_run_user_status_task_stops_when_cancelled_during_delay(settings, service_env, monkeypatch):
    settings.sync.delay_seconds_between_skips = 1.0
    monkeypatch.setattr(services, "_check_pixiv_user_status", lambda api, user_id: "normal")
    monkeypatch.setattr(services.time, "sleep", lambda seconds: None)
    stop_calls = iter([False, False, True])

    result = services.run_user_status_task(settings, stop_requested=lambda: next(stop_calls))

    db = service_env["db"]
    assert db.user_status_upserts == [(101, "normal")]
    assert result == {
        "checked_count": 1,
        "total_users": 2,
        "status_counts": {"normal": 1},
        "stopped": True,
    }


def test_run_user_backup_task_pagination_has_safety_limit(settings, service_env, monkeypatch):
    """user_novels 返回自引用 next_url 时，翻页应在兜底上限处停止而非死循环。"""

    class EndlessApi:
        def __init__(self) -> None:
            self.user_novels_calls = 0

        def user_novels(self, **query):
            self.user_novels_calls += 1
            return SimpleNamespace(novels=[], next_url="loop")

        def parse_qs(self, next_url):
            if next_url == "loop":
                return {"user_id": 202, "page": self.user_novels_calls + 1}
            return None

    class EndlessAuthManager:
        def __init__(self, pixiv_settings) -> None:
            self.api = EndlessApi()

        def login(self, **kwargs):
            return self.api, SimpleNamespace(user_id=999)

    created_auth: dict[str, object] = {}

    def make_auth(pixiv_settings):
        auth = EndlessAuthManager(pixiv_settings)
        created_auth["auth"] = auth
        return auth

    monkeypatch.setattr(services, "PixivAuthManager", make_auth)
    reporter = DummyReporter()

    result = services.run_user_backup_task(settings, user_id=202, reporter=reporter)

    api = created_auth["auth"].api
    assert api.user_novels_calls == 1
    assert result["stopped"] is False
    assert result["aborted_reason"] == "upstream_error_page"


def test_run_user_backup_task_page_cap_marks_truncated_and_incomplete(
    settings, service_env, monkeypatch
):
    """T1-13：user_backup 触及自有的 user_backup_max_pages_per_run 上限时，
    结果必须标 truncated + incomplete（日志页据此显示 partial 而非绿色）。
    """
    settings.pixiv.user_id = 999
    settings.sync.user_backup_max_pages_per_run = 1

    auth = FakeAuthManager(settings.pixiv)
    # 两页数据，第一页有 next_url 指向第二页
    auth.api.user_novels_pages = {
        1: [SimpleNamespace(id=2021)],
        2: [SimpleNamespace(id=2022)],
    }
    auth.api.parse_qs_results = {"page-2": {"user_id": 202, "offset": 1}}
    monkeypatch.setattr(services, "PixivAuthManager", lambda pixiv_settings: auth)

    reporter = DummyReporter()
    result = services.run_user_backup_task(settings, user_id=202, reporter=reporter)

    assert auth.api.user_novels_calls == [{"user_id": 202}]  # 只请求了第一页
    assert result["truncated"] is True
    assert result["incomplete"] is True


def test_user_backup_production_combo_page_cap(tmp_path, monkeypatch):
    """「专用字段未设 + max_pages_per_run=2」的生产组合：
    带着自引用 next_url 时应翻满 200 页，而不是 2 页（旧回退链的截断）。"""

    class CountingApi:
        def __init__(self) -> None:
            self.user_novels_calls = 0

        def user_novels(self, **query):
            self.user_novels_calls += 1
            return SimpleNamespace(novels=[SimpleNamespace(id=self.user_novels_calls)], next_url="more")

        def parse_qs(self, next_url):
            return {"user_id": 202, "offset": self.user_novels_calls} if next_url == "more" else None

    counting_api = CountingApi()

    monkeypatch.setattr(
        services,
        "PixivAuthManager",
        lambda pixiv_settings: SimpleNamespace(
            login=lambda **kwargs: (counting_api, SimpleNamespace(user_id=999))
        ),
    )
    monkeypatch.setattr(
        services, "_ensure_storage_dirs", lambda settings: SimpleNamespace()
    )
    monkeypatch.setattr(
        services,
        "Database",
        lambda db_path: SimpleNamespace(
            __enter__=lambda s: s,
            __exit__=lambda s, *a: False,
            close=lambda: None,
        ),
    )
    monkeypatch.setattr(services, "prepare_schema", lambda db: None)
    monkeypatch.setattr(
        services,
        "BookmarkNovelSyncService",
        lambda api, db, storage, settings: SimpleNamespace(stop_requested=None, _sync_novel=lambda *args, **kwargs: {}),
    )
    monkeypatch.setattr(services, "_lookup_user_name", lambda db, user_id: "测试作者")
    monkeypatch.setattr(services, "_load_full_refresh_marks", lambda db: {})
    monkeypatch.setattr(
        services, "_rebuild_rescue_catalog", lambda db, reporter: {}
    )
    settings = SimpleNamespace(
        pixiv=SimpleNamespace(user_id=999),
        storage=SimpleNamespace(db_path=tmp_path / "t.db"),
        sync=SimpleNamespace(
            max_pages_per_run=2,  # 生产共享上限
            user_backup_max_pages_per_run=None,  # 专用字段未设（生产缺行）
            delay_seconds_between_items=0,
            delay_seconds_between_pages=0,
            download_assets=False,
            write_markdown=False,
            write_raw_text=False,
        ),
    )
    reporter = DummyReporter()
    result = services.run_user_backup_task(settings, user_id=202, reporter=reporter)
    assert counting_api.user_novels_calls == services.USER_BACKUP_MAX_PAGES
    assert result["truncated"] is True
    assert result["incomplete"] is True


def test_series_status_known_deleted_block_no_false_missing_streak(settings, service_env, monkeypatch):
    """生产事故回归（2026-11）：已知 deleted 系列连号复查不得触发 30 连熔断。

    生产形态：45 个已删系列按 last_checked_at 聚集，每轮 99% 完成度处凑满
    30 连把整轮打成 suspicious_missing_streak。豁免后这批应计 confirmed_missing。
    """
    # 45 个已知 deleted 系列 + 2 个正常系列，顺序模拟「已删块在队列尾部」
    known_deleted = list(range(100, 145))
    db = FakeDatabase(settings.storage.db_path)
    db.known_missing_series_ids = set(known_deleted)
    db.series_ids = [200, 201] + known_deleted
    monkeypatch.setattr(services, "Database", lambda db_path: db)

    status_map: dict[int, str] = {sid: "normal" for sid in (200, 201)}
    status_map.update({sid: "deleted" for sid in known_deleted})

    monkeypatch.setattr(services, "_check_series_status", lambda api, sid: status_map[sid])
    monkeypatch.setattr(services, "_rebuild_rescue_catalog", lambda db, reporter: {})

    result = services.run_series_status_task(settings)

    assert result["stopped"] is False
    assert "aborted_reason" not in result
    assert result["status_counts"]["deleted"] == 45
    # 45 个全部是「早已知删除的再次确认」，不推进 consecutive_missing
    assert result.get("confirmed_missing") == 45
    assert result["checked_count"] == 47


def test_series_status_new_missing_still_triggers_streak_guard(settings, service_env, monkeypatch):
    """豁免只对已知 deleted 生效：未知系列的连续删除仍是异常信号，30 连照常熔断。"""
    db = FakeDatabase(settings.storage.db_path)
    db.known_missing_series_ids = set()
    db.series_ids = list(range(300, 340))  # 40 个全新「消失」的系列
    monkeypatch.setattr(services, "Database", lambda db_path: db)

    monkeypatch.setattr(
        services, "_check_series_status", lambda api, sid: "deleted"
    )
    monkeypatch.setattr(services, "_rebuild_rescue_catalog", lambda db, reporter: {})

    result = services.run_series_status_task(settings)

    assert result["stopped"] is True
    assert result["aborted_reason"] == "suspicious_missing_streak"
    assert result["checked_count"] == 30  # 到 30 连即中止


def test_series_status_recently_rechecked_deleted_deferred(settings, service_env, monkeypatch):
    """7 天内复查过的已删系列不进本批（省请求），并计入 deleted_recheck_deferred。"""
    db = FakeDatabase(settings.storage.db_path)
    db.conn.recently_rechecked = {100, 101}
    db.series_ids = [100, 101, 200]
    monkeypatch.setattr(services, "Database", lambda db_path: db)

    def fake_check(api, sid: int) -> str:
        assert sid == 200, "已降频的系列不得发检查请求"
        return "normal"

    monkeypatch.setattr(services, "_check_series_status", fake_check)
    monkeypatch.setattr(services, "_rebuild_rescue_catalog", lambda db, reporter: {})

    result = services.run_series_status_task(settings)

    assert result["checked_count"] == 1
    assert result["status_counts"] == {"normal": 1}
    assert result.get("deleted_recheck_deferred") == 2


def test_user_status_known_suspended_confirmed_not_streak(settings, service_env, monkeypatch):
    """已知 suspended 用户再次确认不计入 30 连（MISSING_STATUSES 含 suspended）。"""
    db = FakeDatabase(settings.storage.db_path)
    db.known_suspended_user_ids = {101}

    monkeypatch.setattr(services, "Database", lambda db_path: db)
    monkeypatch.setattr(
        services,
        "_check_pixiv_user_status",
        lambda api, uid: "suspended",
    )

    # 单页 101/202 两人：101 已知 suspended，202 不在名单
    db.user_pages = [
        {"items": [{"user_id": 101, "name": "Alice"}, {"user_id": 202, "name": "Bob"}], "total_pages": 1},
    ]

    result = services.run_user_status_task(settings)
    assert result["stopped"] is False
    assert result["status_counts"]["suspended"] == 2
    # 只有 202 是新确认；101 是已知封禁的再次确认
    assert result.get("confirmed_missing") == 1
