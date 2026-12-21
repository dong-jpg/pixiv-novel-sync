from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from pixiv_novel_sync.storage_db import Database
from pixiv_novel_sync.sync.rescan import BookmarkSweep
from pixiv_novel_sync.sync_engine import BookmarkNovelSyncService
from test_sync_engine_incremental import _settings, _Storage


class _PagedBookmarks:
    def __init__(self):
        self.calls = []
        self.ids = {"public": [1, 2, 3, 4, 5], "private": [11, 12, 13, 14, 15]}

    def user_bookmarks_novel(self, *, user_id, restrict, offset=0):
        self.calls.append((restrict, offset))
        index = offset // 30
        ids = self.ids[restrict]
        return {
            "novels": [{"id": ids[index]}],
            "next_url": f"https://app-api.pixiv.net/v1/user/bookmarks/novel?offset={offset + 30}"
            if index + 1 < len(ids) else None,
        }


def _bookmark_service(settings, db, api, processed):
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)
    service._archive_complete_on_disk = lambda identity, *args: identity in processed
    service._sync_novel = lambda novel, *args, **kwargs: processed.append(novel.id) or {"novels": 1}
    db.upsert_source = lambda *args: None
    db.touch_novel = lambda *args: None
    return service


@pytest.mark.parametrize("days", [0, 7])
def test_initial_bookmark_backfill_resumes_even_without_scheduled_refresh(tmp_path, days):
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    settings.sync.archive_rescan_days = days
    api, processed = _PagedBookmarks(), []
    for offset in (30, 60, 90, 120):
        with Database(settings.storage.db_path) as db:
            db.init_schema()
            service = _bookmark_service(settings, db, api, processed)
            api.calls.clear()
            service.sync(1, ["public"])
            assert api.calls == [("public", 0), ("public", offset)]
    assert processed == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("budget", [1, 2])
def test_public_and_private_share_a_small_budget_across_restarts(tmp_path, budget):
    settings = _settings(tmp_path)
    settings.sync.max_items_per_run = budget
    api, processed = _PagedBookmarks(), []
    for unused in range(2 // budget):
        with Database(settings.storage.db_path) as db:
            db.init_schema()
            service = _bookmark_service(settings, db, api, processed)
            result = service.sync(1, ["public", "private"])
            assert result["budget_exhausted"]
    assert processed == [1, 11]


def test_bookmark_burst_longer_than_page_budget_resumes_before_old_sweep(tmp_path):
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    api, processed = _PagedBookmarks(), []
    with Database(settings.storage.db_path) as db:
        db.init_schema()
        service = _bookmark_service(settings, db, api, processed)
        for unused in range(3):
            service.sync(1, ["public"])
        assert processed == [1, 2, 3, 4]
        api.ids["public"][:0] = [21, 22, 23]
        service.sync(1, ["public"])
        assert processed[-2:] == [21, 22]
        service.sync(1, ["public"])
        assert processed[-1] == 23
        for unused in range(6):
            service.sync(1, ["public"])
        assert sorted(processed) == sorted(api.ids["public"])


def test_bookmark_burst_after_completed_sweep_resumes_past_two_known_pages(tmp_path):
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    settings.sync.archive_rescan_days = 0
    api, processed = _PagedBookmarks(), []
    with Database(settings.storage.db_path) as db:
        db.init_schema()
        service = _bookmark_service(settings, db, api, processed)
        for unused in range(4):
            service.sync(1, ["public"])
        key = "bookmark_sweep_v1:1:public"
        baseline = db.get_watermark(key)["completed_at"]
        api.ids["public"][:0] = [21, 22, 23, 24]
        for unused in range(5):
            service.sync(1, ["public"])
        assert processed[-4:] == [21, 22, 23, 24]
        saved = db.get_watermark(key)
        assert saved["completed_at"] == baseline and "cursor" not in saved


def test_bookmark_cooldown_defers_retry_without_blocking_next_pages(tmp_path):
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    api, processed = _PagedBookmarks(), []
    with Database(settings.storage.db_path) as db:
        db.init_schema()
        service = _bookmark_service(settings, db, api, processed)
        original = service._sync_novel
        service._sync_novel = lambda novel, *args, **kwargs: (
            {"failed": 1, "failed_cooldown": 1} if novel.id == 2 else original(novel)
        )
        for unused in range(4):
            service.sync(1, ["public"])
        assert processed == [1, 3, 4, 5]
        saved = db.get_watermark("bookmark_sweep_v1:1:public")
        assert saved["cursor"]["offset"] == 30 and "completed_at" not in saved
        service._sync_novel = original
        service.sync(1, ["public"])
        assert processed[-1] == 2


def test_sweep_preserves_newest_page_and_resumes_within_page_budget(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    with Database(settings.storage.db_path) as db:
        db.init_schema()
        now = datetime.now(timezone.utc)
        key = "bookmark_sweep_v1:1:public"
        db.update_watermark(key, {"baseline_at": (now - timedelta(days=8)).isoformat()})
        calls, refreshed = [], []

        class API:
            def user_bookmarks_novel(self, **query):
                offset = query.get("offset", 0)
                calls.append(offset)
                return SimpleNamespace(
                    novels=[SimpleNamespace(id=offset + 1)],
                    next_url=f"https://app-api.pixiv.net/v1/user/bookmarks/novel?offset={offset + 30}" if offset < 90 else None,
                )

            def parse_qs(self, url):
                return {"user_id": 1, "restrict": "public", "offset": int(url)} if url else None

        service = BookmarkNovelSyncService(API(), db, _Storage(), settings)
        monkeypatch.setattr(service, "_archive_complete_on_disk", lambda *args: True)
        monkeypatch.setattr(db, "upsert_source", lambda *args: None)
        monkeypatch.setattr(db, "touch_novel", lambda *args: None)
        monkeypatch.setattr(
            service,
            "_sync_novel",
            lambda novel, *args, **kwargs: refreshed.append(novel.id) or {"skipped": 1},
        )
        service.sync(1, ["public"])
        assert calls == [0, 30]
        assert db.get_watermark(key)["cursor"]["offset"] == 60
        calls.clear()
        service.sync(1, ["public"])
        assert calls == [0, 60]
        calls.clear()
        service.sync(1, ["public"])
        assert calls == [0, 90]
        assert "completed_at" in db.get_watermark(key)
        assert {1, 31, 61, 91} <= set(refreshed)


def test_single_page_budget_alternates_head_and_saved_sweep(tmp_path):
    with Database(tmp_path / "sweep.db") as db:
        db.init_schema()
        now = datetime.now(timezone.utc)
        db.update_watermark(
            "bookmark_sweep_v1:1:private",
            {
                "baseline_at": (now - timedelta(days=8)).isoformat(),
                "started_at": now.isoformat(),
                "cursor": {"user_id": 1, "restrict": "private", "offset": 60},
            },
        )
        head = BookmarkSweep(db, 1, "private", 7, 1, now=now)
        assert head.initial_query() == {"user_id": 1, "restrict": "private"}
        head.next_query({"offset": 30}, 1, page_ok=True)
        continuation = BookmarkSweep(db, 1, "private", 7, 1, now=now)
        assert continuation.initial_query()["offset"] == 60
        continuation.next_query(None, 1, page_ok=True)
        assert "completed_at" in db.get_watermark("bookmark_sweep_v1:1:private")


def test_failed_page_preserves_checkpoint_and_restricts_are_independent(tmp_path):
    with Database(tmp_path / "sweep.db") as db:
        db.init_schema()
        now = datetime.now(timezone.utc)
        db.update_watermark(
            "bookmark_sweep_v1:1:public", {"baseline_at": (now - timedelta(days=8)).isoformat()}
        )
        sweep = BookmarkSweep(db, 1, "public", 7, 2, now=now)
        sweep.next_query({"offset": 30}, 1, page_ok=False)
        assert db.get_watermark(sweep.key)["cursor"].get("offset", 0) == 0
        assert db.get_watermark("bookmark_sweep_v1:1:private") is None


def test_real_bookmark_id_cursor_is_preserved(tmp_path):
    with Database(tmp_path / "sweep.db") as db:
        db.init_schema()
        now = datetime.now(timezone.utc)
        db.update_watermark(
            "bookmark_sweep_v1:1:public", {"baseline_at": (now - timedelta(days=8)).isoformat()}
        )
        first = BookmarkSweep(db, 1, "public", 7, 2, now=now)
        first.next_query({"user_id": "1", "restrict": "public", "max_bookmark_id": "12345"}, 1, page_ok=True)
        resumed = BookmarkSweep(db, 1, "public", 7, 2, now=now)
        assert resumed.next_query({"max_bookmark_id": "99999"}, 1, page_ok=True)["max_bookmark_id"] == 12345
        assert not resumed.can_stop_incremental(2, page_unchanged=True)
