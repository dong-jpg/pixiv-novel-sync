from pathlib import Path
from types import SimpleNamespace

import pytest

from pixiv_novel_sync.models import NovelRecord, NovelTextRecord, UserRecord
from pixiv_novel_sync.settings import PixivSettings, Settings, StorageSettings, SyncSettings
from pixiv_novel_sync.storage_db import Database
from pixiv_novel_sync.storage_files import FileStorage
from pixiv_novel_sync.sync.utils import asset_filename
from pixiv_novel_sync.sync_engine import BookmarkNovelSyncService
from pixiv_novel_sync.web import epub
from pixiv_novel_sync.webapp import _remove_archive_files


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        pixiv=PixivSettings(refresh_token="", access_token=None, proxy=None, timeout=30, verify_ssl=True, user_id=None),
        sync=SyncSettings(
            enabled=True,
            initial_manual_only=False,
            download_assets=True,
            write_markdown=True,
            write_raw_text=True,
            bookmark_restricts=["public"],
            max_items_per_run=None,
            max_pages_per_run=None,
            delay_seconds_between_items=0,
            delay_seconds_between_pages=0,
        ),
        storage=StorageSettings(
            public_dir=tmp_path / "public",
            private_dir=tmp_path / "private",
            db_path=tmp_path / "state" / "sync.db",
        ),
    )


def insert_novel(db: Database, novel_id: int = 100, cover_url: str | None = "https://i.pximg.net/c/cover.jpg") -> None:
    db.upsert_user(UserRecord(user_id=1, name="作者A", account="a", raw_json="{}"))
    db.upsert_novel(NovelRecord(
        novel_id=novel_id,
        user_id=1,
        series_id=None,
        title="测试小说",
        caption="简介",
        visible=True,
        restrict="public",
        x_restrict=0,
        text_length=6000,
        total_bookmarks=10,
        total_views=100,
        cover_url=cover_url,
        tags_json="[]",
        create_date=None,
        raw_json="{}",
        meta_hash="meta",
    ))


def test_existing_novel_ids_require_text_and_requested_assets(tmp_path: Path):
    settings = make_settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    insert_novel(db)

    assert db.get_existing_novel_ids([100]) == set()

    db.upsert_novel_text(NovelTextRecord(novel_id=100, text_raw="正文", text_markdown=None, text_hash="text"))
    assert db.get_existing_novel_ids([100]) == {100}
    assert db.get_existing_novel_ids([100], require_assets=True) == set()

    cover_url = "https://i.pximg.net/c/cover.jpg"
    db.record_asset(100, "inline_image", cover_url, str(tmp_path / "inline.jpg"), "hash")
    assert not db.novel_archive_complete(100, require_assets=True)
    assert db.get_existing_novel_ids([100], require_assets=True) == set()

    db.record_asset(100, "cover", cover_url, str(tmp_path / "cover.jpg"), "hash")
    assert db.novel_archive_complete(100, require_assets=True)
    assert db.get_existing_novel_ids([100], require_assets=True) == {100}
    db.close()


@pytest.fixture
def cover_service(tmp_path: Path, monkeypatch):
    settings = make_settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    storage = FileStorage(settings)

    def download(url, target, **kwargs):
        return storage.write_bytes(target, url.encode())

    monkeypatch.setattr(storage, "download_asset", download)
    try:
        yield BookmarkNovelSyncService(SimpleNamespace(), db, storage, settings)
    finally:
        db.close()


def test_same_filename_cover_urls_keep_separate_files(cover_service):
    old_url = "https://i.pximg.net/c/cover.jpg?v=1"
    new_url = "https://i.pximg.net/c/cover.jpg?v=2"
    for url in (old_url, new_url):
        insert_novel(cover_service.db, cover_url=url)
        assert cover_service._download_and_record_assets(
            None, "public", 1, "作者A", 100, "测试小说", [("cover", url)]
        ) == 1
    paths = cover_service.db.get_recorded_asset_paths(100)
    for url in (old_url, new_url):
        path = Path(paths["cover", url])
        assert path.name == asset_filename(url)
        assert path.read_bytes() == url.encode()


@pytest.fixture
def cover_versions(cover_service):
    db, storage = cover_service.db, cover_service.storage
    old_url = "https://i.pximg.net/old/cover.jpg"
    new_url = "https://i.pximg.net/new/cover.jpg"
    insert_novel(db, cover_url=new_url)
    db.upsert_novel_text(NovelTextRecord(novel_id=100, text_raw="正文", text_markdown=None, text_hash="text"))
    novel_dir = storage.novel_dir("public", 1, "作者A", 100, "测试小说")
    legacy = storage.asset_path(novel_dir, "cover", "cover.jpg")
    db.record_asset(100, "cover", old_url, str(legacy), storage.write_bytes(legacy, b"old"))
    cover_service._download_and_record_assets(
        novel_dir, "public", 1, "作者A", 100, "测试小说", [("cover", new_url)]
    )
    current = Path(db.get_recorded_asset_paths(100)["cover", new_url])
    return legacy, current, new_url


def test_missing_hashed_cover_is_repaired_without_using_legacy_cover(cover_service, cover_versions):
    legacy, current, new_url = cover_versions
    current.unlink()
    assert not cover_service._archive_complete_on_disk(100, require_assets=True)
    repair = cover_service._repair_archived_assets(100, "public", "user_backup", "1")
    assert repair is not None
    result, attempted = repair
    assert attempted == {("cover", new_url)}
    assert result["assets_repaired"] == 1
    assert current.read_bytes() == new_url.encode()
    assert legacy.read_bytes() == b"old"
    assert cover_service._archive_complete_on_disk(100, require_assets=True)


def test_epub_does_not_fall_back_to_legacy_cover(cover_service, cover_versions):
    db, storage = cover_service.db, cover_service.storage
    _, current, _ = cover_versions
    assert epub._cover_path(db, storage, db.get_novel_detail(100)) == current
    current.unlink()
    assert epub._cover_path(db, storage, db.get_novel_detail(100)) == current


def test_epub_ignores_previous_cover_when_current_download_has_no_record(cover_service, cover_versions):
    db, storage = cover_service.db, cover_service.storage
    legacy, current, new_url = cover_versions
    current.unlink()
    db.conn.execute("DELETE FROM assets WHERE novel_id=100 AND remote_url=?", (new_url,))
    assert epub._cover_path(db, storage, db.get_novel_detail(100)) is None
    db.conn.execute("DELETE FROM assets WHERE novel_id=100")
    assert epub._cover_path(db, storage, db.get_novel_detail(100)) == legacy


def test_remove_archive_files_deletes_only_storage_paths(tmp_path: Path):
    settings = make_settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    insert_novel(db)
    db.upsert_novel_text(NovelTextRecord(novel_id=100, text_raw="正文", text_markdown=None, text_hash="text"))

    storage = FileStorage(settings)
    novel_dir = storage.novel_dir("public", 1, "作者A", 100, "测试小说")
    asset_path = storage.asset_path(novel_dir, "cover", "cover.jpg")
    storage.write_text(novel_dir / "text.txt", "正文")
    storage.write_bytes(asset_path, b"image")
    db.record_asset(100, "cover", "https://i.pximg.net/c/cover.jpg", str(asset_path), "hash")
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")

    refs = db.list_novel_archive_refs(novel_ids=[100])
    refs[0]["asset_paths"].append(str(outside))
    stats = _remove_archive_files(settings, refs)

    assert stats["dirs_removed"] == 1
    assert stats["skipped"] == 1
    assert not novel_dir.exists()
    assert outside.exists()
    db.close()


def test_concurrent_read_write_with_thread_local_connections(tmp_path: Path):
    """回归测试Phase 1.1: threading.local每线程连接,多线程并发读写不冲突。
    旧bug: 共享单连接导致游标交错、ProgrammingError偶发崩溃。"""
    import threading
    import time
    
    settings = make_settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    
    errors = []
    
    def writer(base_id: int, count: int):
        try:
            for i in range(count):
                novel_id = base_id + i
                insert_novel(db, novel_id=novel_id, cover_url=f"https://example.com/{novel_id}.jpg")
                db.upsert_novel_text(NovelTextRecord(
                    novel_id=novel_id, text_raw=f"正文{novel_id}", 
                    text_markdown=None, text_hash=f"hash{novel_id}"
                ))
                time.sleep(0.001)  # 模拟真实写入间隔
        except Exception as e:
            errors.append(f"writer-{base_id}: {e}")
    
    def reader(expected_min: int):
        try:
            for _ in range(20):
                rows = db.conn.execute("SELECT COUNT(*) FROM novels").fetchone()
                assert rows[0] >= 0, "读取novels表失败"
                time.sleep(0.002)
        except Exception as e:
            errors.append(f"reader: {e}")
    
    # 3写1读并发
    threads = [
        threading.Thread(target=writer, args=(1000, 10)),
        threading.Thread(target=writer, args=(2000, 10)),
        threading.Thread(target=writer, args=(3000, 10)),
        threading.Thread(target=reader, args=(0,)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    
    assert not errors, f"并发错误: {errors}"
    assert db.conn.execute("SELECT COUNT(*) FROM novels").fetchone()[0] == 30
    db.close()
