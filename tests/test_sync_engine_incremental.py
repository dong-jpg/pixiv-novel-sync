from __future__ import annotations

import logging
import json
from copy import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from pixivpy3 import PixivError

from pixiv_novel_sync.models import NovelRecord, NovelTextRecord, UserRecord
from pixiv_novel_sync.pixiv_fetch import _stable_meta_for_hash
from pixiv_novel_sync.storage_db import Database
import pytest

from pixiv_novel_sync import sync_engine
from pixiv_novel_sync.sync_engine import BookmarkNovelSyncService, _to_plain
from pixiv_novel_sync.utils_hashing import sha256_text, stable_json_dumps
from pixiv_novel_sync.utils_text import normalize_text


def _settings(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        pixiv=SimpleNamespace(timeout=1, verify_ssl=True, proxy=None, web_cookie=None),
        sync=SimpleNamespace(
            delay_seconds_between_pages=0,
            delay_seconds_between_items=0,
            delay_seconds_between_skips=0,
            delay_seconds_between_series=0,
            delay_seconds_between_chapters=0,
            max_items_per_run=None,
            max_pages_per_run=None,
            following_max_novels_per_author=None,
            series_max_pages_per_run=None,
            download_assets=True,
            write_markdown=True,
            write_raw_text=True,
            sync_bookmarks=True,
            sync_following_novels=False,
            sync_subscribed_series=False,
        ),
        storage=SimpleNamespace(
            public_dir=tmp_path / "public",
            private_dir=tmp_path / "private",
            db_path=tmp_path / "test.db",
        ),
    )


class _ImageUrls:
    large = "https://i.pximg.net/img-original/img/1.jpg"
    medium = None
    square_medium = None


class _User:
    id = 1
    name = "author"
    account = "acc"


class _Novel:
    id = 100
    user = _User()
    caption = "caption"
    tags = []
    image_urls = _ImageUrls()
    series = None
    title = "title"
    visible = True
    x_restrict = 0
    text_length = 4
    total_bookmarks = 2
    total_view = 3
    create_date = "2026-01-01T00:00:00+00:00"


class _Api:
    def __init__(self, novel: object = _Novel(), body: str = "body") -> None:
        self.novel = novel
        self.body = body
        self.bookmark_calls = []

    def novel_detail(self, novel_id: int) -> SimpleNamespace:
        detail = self.novel
        if getattr(detail, "id", None) != novel_id:
            detail = copy(detail)
            detail.id = novel_id
        return SimpleNamespace(novel=detail)

    def webview_novel(self, novel_id: int) -> dict:
        return {"text": self.body}

    def user_bookmarks_novel(self, **kwargs):
        self.bookmark_calls.append(kwargs)
        return SimpleNamespace(novels=[SimpleNamespace(id=100), SimpleNamespace(id=101)], next_url=None)

    def parse_qs(self, next_url):
        return None


class _Storage:
    def __init__(self) -> None:
        self.text_writes = []
        self.downloads = []

    def novel_dir(self, restrict, user_id, user_name, novel_id, title):
        return Path("archive") / str(novel_id)

    def write_text(self, path, text):
        self.text_writes.append((path, text))

    def asset_path(self, novel_dir, asset_type, filename):
        return novel_dir / asset_type / filename

    def download_asset(self, url, target, timeout, verify_ssl, proxy, stop_requested=None):
        self.downloads.append((url, target))
        return "asset-hash"

    def relative_novel_dir(self, user_id, user_name, novel_id, title):
        return f"authors/{user_id}/novels/{novel_id}"

    def base_dir(self, restrict):
        return Path("archive")

    def resolve_archive_dir(self, restrict, archive_dir, user_id, user_name, novel_id, title):
        if archive_dir:
            return Path("archive") / str(archive_dir)
        return self.novel_dir(restrict, user_id, user_name, novel_id, title)


def test_unchanged_novel_skips_text_db_writes_and_repairs_missing_assets(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    novel = _Novel()
    body = normalize_text("body")
    meta_plain = _stable_meta_for_hash(_to_plain(novel))
    db.upsert_user(UserRecord(user_id=1, name="author", account="acc", raw_json="{}"))
    db.upsert_novel(
        NovelRecord(
            novel_id=100,
            user_id=1,
            series_id=None,
            title="title",
            caption="caption",
            visible=True,
            restrict="public",
            x_restrict=0,
            text_length=4,
            total_bookmarks=2,
            total_views=3,
            cover_url="https://i.pximg.net/img-original/img/1.jpg",
            tags_json="[]",
            create_date="2026-01-01T00:00:00+00:00",
            raw_json=stable_json_dumps(meta_plain),
            meta_hash=sha256_text(stable_json_dumps(meta_plain)),
        )
    )
    db.upsert_novel_text(NovelTextRecord(novel_id=100, text_raw=body, text_markdown=None, text_hash=sha256_text(body)))
    storage = _Storage()
    service = BookmarkNovelSyncService(_Api(novel, body), db, storage, settings)

    result = service._sync_novel_inner(
        100,
        novel,
        "public",
        download_assets=True,
        write_markdown=True,
        write_raw_text=True,
        source_type="bookmark_public",
        source_key="1",
    )

    assert result["skipped"] == 1
    assert result["assets_downloaded"] == 1
    novel.total_bookmarks = 99
    novel.total_view = 500
    result = service._sync_novel_inner(
        100,
        novel,
        "public",
        download_assets=False,
        write_markdown=True,
        write_raw_text=True,
        source_type="bookmark_public",
        source_key="1",
    )
    assert result["skipped"] == 1
    assert result["assets_downloaded"] == 0
    assert storage.text_writes == []
    assert db.get_recorded_asset_urls(100) == {"https://i.pximg.net/img-original/img/1.jpg"}
    assert db.conn.execute("SELECT 1 FROM sources WHERE novel_id = 100 AND source_type = 'bookmark_public'").fetchone() is not None


def test_local_dto_keeps_raw_archive_hash_sources_and_file_before_database_order(tmp_path):
    metadata = SimpleNamespace(
        id=100, title="标题", caption="<p>简介</p>", user=SimpleNamespace(id=7, name="作者", account="author"),
        tags=[{"name": "标签", "translated_name": None}], image_urls=SimpleNamespace(large=None),
        series=None, visible=True, x_restrict=0, text_length=10, total_bookmarks=1, total_view=2,
        is_original=True, novel_ai_type=0, marker={"page": 2},
        future_readonly_metadata={"labels": ["original"]}, create_date="2026-11-12T12:00:00+09:00",
    )
    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    storage = _Storage()
    original_write = storage.write_text
    def write_before_db(path, text):
        assert db.conn.execute("SELECT 1 FROM novels WHERE novel_id=100").fetchone() is None
        original_write(path, text)
    storage.write_text = write_before_db
    service = BookmarkNovelSyncService(_Api(metadata, "内容\r\n"), db, storage, settings)
    expected_raw = _to_plain(metadata)
    try:
        result = service._sync_novel_inner(100, metadata, "private", False, True, True, "bookmark_private", "7")
        assert result["novels"] == 1
        row = db.conn.execute("SELECT raw_json,meta_hash,restrict_value FROM novels WHERE novel_id=100").fetchone()
        assert row["raw_json"] == stable_json_dumps(expected_raw)
        assert row["meta_hash"] == sha256_text(stable_json_dumps(_stable_meta_for_hash(expected_raw)))
        assert row["restrict_value"] == "private"
        archive = next(text for path, text in storage.text_writes if path.name == "meta.json")
        assert json.loads(archive) == expected_raw
        assert db.conn.execute("SELECT text_raw FROM novel_texts WHERE novel_id=100").fetchone()[0] == "内容\n"
        assert db.conn.execute("SELECT raw_json FROM users WHERE user_id=7").fetchone()[0] == stable_json_dumps(expected_raw["user"])
        assert db.conn.execute("SELECT source_key FROM sources WHERE novel_id=100 AND source_type='bookmark_private'").fetchone()[0] == "7"
        initial_writes = list(storage.text_writes)
        metadata.total_bookmarks = 999
        metadata.total_view = 888
        repeated = service._sync_novel_inner(100, metadata, None, False, True, True, "following_user", "7")
        assert repeated["skipped"] == 1 and storage.text_writes == initial_writes
        assert db.conn.execute("SELECT restrict_value FROM novels WHERE novel_id=100").fetchone()[0] == "private"
    finally:
        db.close()


@pytest.mark.parametrize("failure", ["detail_error", "text_error", "wrong_id", "cancel_after_detail"])
def test_failed_or_cancelled_fetch_cannot_overwrite_an_existing_archive(tmp_path, failure):
    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    storage = _Storage()
    api = _Api()
    flag = {"cancel": False}
    service = BookmarkNovelSyncService(api, db, storage, settings, stop_requested=lambda: flag["cancel"])
    try:
        service._sync_novel_inner(100, _Novel(), "public", False, True, True, "bookmark_public")
        initial_writes = list(storage.text_writes)
        original = dict(db.conn.execute("SELECT * FROM novels WHERE novel_id=100").fetchone())
        if failure == "detail_error":
            api.novel_detail = lambda novel_id: {"error": {"message": "Rate Limit", "user_message": ""}}
        elif failure == "text_error":
            api.webview_novel = lambda novel_id: {"error": {"message": "authentication failed", "user_message": ""}}
        elif failure == "wrong_id":
            api.novel_detail = lambda novel_id: SimpleNamespace(novel=SimpleNamespace(id=101))
        else:
            def detail(novel_id):
                flag["cancel"] = True
                return SimpleNamespace(novel=_Novel())
            api.novel_detail = detail
        if failure == "cancel_after_detail":
            with pytest.raises(InterruptedError):
                service._sync_novel(_Novel(), "public", False, True, True, "bookmark_public")
        elif failure == "detail_error":
            with pytest.raises(sync_engine.SyncRateLimited):
                service._sync_novel(_Novel(), "public", False, True, True, "bookmark_public")
        else:
            assert service._sync_novel(_Novel(), "public", False, True, True, "bookmark_public")["failed"] == 1
        assert storage.text_writes == initial_writes
        after = dict(db.conn.execute("SELECT * FROM novels WHERE novel_id=100").fetchone())
        assert after == original
        assert db.conn.execute("SELECT text_raw FROM novel_texts WHERE novel_id=100").fetchone()[0] == "body\n"
    finally:
        db.close()


def test_sleep_with_progress_cancel_raises_when_progress_callback_requests_stop(monkeypatch) -> None:
    slept = []
    events = []

    def progress_callback(event_type, data):
        events.append((event_type, data))
        if event_type == "_cancel_check":
            raise InterruptedError("Task stopped by user")

    monkeypatch.setattr(sync_engine.time, "sleep", lambda seconds: slept.append(seconds))

    with pytest.raises(InterruptedError, match="Task stopped by user"):
        sync_engine._sleep_with_progress_cancel(1.0, progress_callback, interval=0.25)

    assert slept == []
    assert events == [("_cancel_check", {})]


def test_sync_uses_cancellable_sleep_for_item_delay(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    settings.sync.delay_seconds_between_items = 1.0
    db = Database(settings.storage.db_path)
    db.init_schema()
    storage = _Storage()
    service = BookmarkNovelSyncService(_Api(), db, storage, settings)
    sleep_calls = []

    def fake_sleep(seconds, progress_callback, interval=0.2):
        sleep_calls.append((seconds, progress_callback, interval))

    monkeypatch.setattr(sync_engine, "_sleep_with_progress_cancel", fake_sleep)

    try:
        result = service.sync(1, ["public"], progress_callback=lambda event_type, data: None)
    finally:
        db.close()

    assert result["novels"] == 2
    assert sleep_calls == [(1.0, sleep_calls[0][1], 0.2), (1.0, sleep_calls[1][1], 0.2)]


def test_sync_engine_sleep_calls_are_routed_through_cancellable_helper() -> None:
    from pixiv_novel_sync.sync import following_rotation, subscribed_series
    source = '\n'.join(Path(module.__file__).read_text(encoding='utf-8')
                       for module in (sync_engine, following_rotation, subscribed_series))
    raw_sleep_lines = [
        line.strip()
        for line in source.splitlines()
        if "time.sleep(" in line and "time.sleep(seconds)" not in line and "time.sleep(sleep_for)" not in line
    ]

    assert raw_sleep_lines == []


def test_sync_novel_propagates_interrupted_error(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    service = BookmarkNovelSyncService(_Api(), db, _Storage(), settings)

    monkeypatch.setattr(
        service,
        "_sync_novel_inner",
        lambda *args, **kwargs: (_ for _ in ()).throw(InterruptedError("Task stopped by user")),
    )

    try:
        with pytest.raises(InterruptedError, match="Task stopped by user"):
            service._sync_novel(_Novel(), "public", True, True, True, source_type="bookmark_public")
    finally:
        db.close()


def test_stop_requested_from_progress_returns_none_when_no_callback() -> None:
    assert sync_engine._stop_requested_from_progress(None) is None


def test_stop_requested_from_progress_bridges_interrupted_error() -> None:
    events: list[str] = []

    def progress_callback(event_type: str, data) -> None:
        events.append(event_type)
        raise InterruptedError("Task stopped by user")

    stop = sync_engine._stop_requested_from_progress(progress_callback)
    assert stop is not None
    assert stop() is True
    assert events == ["_cancel_check"]


def test_stop_requested_from_progress_returns_false_when_not_stopped() -> None:
    def progress_callback(event_type: str, data) -> None:
        return None

    stop = sync_engine._stop_requested_from_progress(progress_callback)
    assert stop is not None
    assert stop() is False


def test_sync_subscribed_series_propagates_interrupted_error(tmp_path: Path, monkeypatch) -> None:
    """回归：章节循环里的取消必须上抛，不能被 series 的 except Exception 吞掉。

    InterruptedError 是 Exception 子类；修复前它会落到 `except Exception` 分支，
    被当成"获取系列失败"记 warning 并继续下一个系列，取消信号被彻底湮灭。
    """
    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    # DB fallback 里放一个订阅系列（web_cookie=None 会走 DB 分支）
    db.conn.execute(
        """
        INSERT INTO series (series_id, title, user_id, cover_url, total_novels, is_subscribed)
        VALUES (777, '测试系列', 1, '', 2, 1)
        """
    )
    db.conn.commit()

    class _SeriesApi:
        def novel_series(self, series_id, **kwargs):
            return {
                "novel_series_detail": {
                    "title": "测试系列",
                    "caption": "",
                    "user": {"id": 1, "name": "作者", "account": "acc"},
                    "content_count": 2,
                },
                "novels": [{"id": 501}, {"id": 502}],
                "next_url": None,
            }

        def parse_qs(self, url):
            return None

    service = BookmarkNovelSyncService(_SeriesApi(), db, _Storage(), settings)
    # 章节实际同步时抛取消（模拟用户在系列同步中途点停止）
    monkeypatch.setattr(
        service,
        "_sync_novel",
        lambda *args, **kwargs: (_ for _ in ()).throw(InterruptedError("Task stopped by user")),
    )
    # 让本地判定为"未完整"，从而进入章节同步而非跳过
    monkeypatch.setattr(db, "novel_archive_complete", lambda *a, **k: False)

    try:
        with pytest.raises(InterruptedError, match="Task stopped by user"):
            service.sync_subscribed_series(progress_callback=lambda event_type, data: None)
    finally:
        db.close()


def _iso_days_ago(days: float) -> str:
    """N 天前的 UTC ISO 时间戳。

    轮转降频是按「距今多少天」判断的，写死日期会随着时间推移让断言逐渐失真
    （复查窗口 30 天，一个写死 2026-08 的时间戳过一个月就自动越过窗口）。
    """
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


class _FollowingFakeDb:
    """sync_following_novels 所需的最小 DB 假件。"""
    def __init__(self) -> None:
        self.watermark_updates: list[dict] = []
        # 已确认「Pixiv 上没有小说」的作者。默认空集：绝大多数测试不关心降频。
        self.authors_without_novels: set[int] = set()

    def novel_archive_complete(self, novel_id, require_assets=False):
        return False

    def get_watermark(self, key):
        return None

    def update_watermark(self, key, value):
        self.watermark_updates.append(value)

    def get_authors_without_novels(self):
        return set(self.authors_without_novels)


def test_sync_following_novels_outer_pagination_has_safety_limit(tmp_path: Path) -> None:
    """关注列表接口返回自引用 next_url 时，外层翻页必须在兜底上限处停止。"""

    class EndlessFollowingApi:
        def __init__(self) -> None:
            self.following_calls = 0

        def user_following(self, **kwargs):
            self.following_calls += 1
            return SimpleNamespace(user_previews=[], next_url="loop")

        def parse_qs(self, next_url):
            if next_url == "loop":
                return {"user_id": 1, "restrict": "public", "page": self.following_calls + 1}
            return None

    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    assert settings.sync.max_pages_per_run is None  # 默认无限页数配置
    api = EndlessFollowingApi()
    service = BookmarkNovelSyncService(api, _FollowingFakeDb(), _Storage(), settings)

    service.sync_following_novels()

    # 关注列表用专属上限，不受 max_pages_per_run 影响
    assert api.following_calls == sync_engine.FOLLOWING_LIST_MAX_PAGES


def test_sync_following_novels_author_pagination_has_safety_limit(tmp_path: Path) -> None:
    """单作者作品列表返回自引用 next_url 时，内层翻页必须在兜底上限处停止。"""

    class EndlessAuthorNovelsApi:
        def __init__(self) -> None:
            self.user_novels_calls = 0

        def user_following(self, **kwargs):
            return SimpleNamespace(
                user_previews=[SimpleNamespace(user=SimpleNamespace(id=7, name="作者"))],
                next_url=None,
            )

        def user_novels(self, **kwargs):
            self.user_novels_calls += 1
            return SimpleNamespace(novels=[], next_url="loop")

        def parse_qs(self, next_url):
            if next_url == "loop":
                return {"user_id": 7, "page": self.user_novels_calls + 1}
            return None

    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    api = EndlessAuthorNovelsApi()
    service = BookmarkNovelSyncService(api, _FollowingFakeDb(), _Storage(), settings)

    service.sync_following_novels()

    assert api.user_novels_calls == 100  # safety_limit 兜底


# ── 未完成/中止标记 + 连续已存在提前退出 ─────────────────────────


def _seed_subscribed_series(db: Database, count: int, start: int = 900) -> list[int]:
    """在 DB 里写入若干订阅系列（sync_subscribed_series 的 DB fallback 数据源）。"""
    series_ids: list[int] = []
    for offset in range(count):
        series_id = start + offset
        db.conn.execute(
            "INSERT INTO series (series_id, title, description, user_id, cover_url, total_novels, is_subscribed)"
            " VALUES (?, ?, '', 1, '', 0, 1)",
            (series_id, f"系列{series_id}"),
        )
        series_ids.append(series_id)
    db.conn.commit()
    return series_ids


def test_sync_subscribed_series_marks_abort_reason_after_consecutive_failures(tmp_path: Path) -> None:
    """连续 5 次系列详情失败中止时，stats 必须带 aborted_reason，不能伪装成"跑完了"。"""

    class _NoDetailApi:
        def __init__(self) -> None:
            self.calls = 0

        def novel_series(self, series_id, **kwargs):
            self.calls += 1
            return {"novel_series_detail": None}

        def parse_qs(self, url):
            return None

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    _seed_subscribed_series(db, 8)
    api = _NoDetailApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_subscribed_series()
    finally:
        db.close()

    assert api.calls == 5  # 连续失败达到阈值立即中止，剩余 3 个系列没被触碰
    assert stats["aborted_reason"] == "series_detail_unavailable"
    assert stats["incomplete"] is True
    assert stats["series_synced"] == 0
    assert stats["series_total"] == 8
    assert stats["series_processed"] == 5
    assert stats["series_remaining"] == 3


DEAD_SERIES_ERROR = {
    "error": {
        "user_message": "抱歉，您所指定的系列已经从个人信息删除，或者不存在。",
        "message": "",
        "reason": "",
    }
}
RATE_LIMITED_ERROR = {"error": {"user_message": "", "message": "Rate Limit", "reason": ""}}


def test_sync_subscribed_series_treats_deleted_series_as_conclusion_not_failure(
    tmp_path: Path,
) -> None:
    """Pixiv 明确回「系列已删除」不是抓取失败，不能触发 rate_limited 熔断。

    生产事故：watchlist 里长期躺着 24 个已删系列，队尾连续 5 个以上，导致每一轮
    追更同步都在 processed 213/214 处被误判成风控中止，队尾的真系列永远同步不到。
    """

    class _DeletedSeriesApi:
        def __init__(self) -> None:
            self.calls = 0

        def novel_series(self, series_id, **kwargs):
            self.calls += 1
            return dict(DEAD_SERIES_ERROR)

        def parse_qs(self, url):
            return None

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    series_ids = _seed_subscribed_series(db, 8, start=2100)
    api = _DeletedSeriesApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_subscribed_series()
        statuses = {
            row[0]
            for row in db.conn.execute(
                "SELECT status FROM series WHERE series_id IN "
                f"({','.join(str(sid) for sid in series_ids)})"
            ).fetchall()
        }
    finally:
        db.close()

    # 8 个系列全部走完，没有在第 5 个处中止
    assert api.calls == 8
    assert "aborted_reason" not in stats
    assert stats.get("incomplete") is not True
    assert stats["series_processed"] == 8
    assert stats["series_remaining"] == 0
    assert stats["series_deleted"] == 8
    # 状态写回，后续轮次不必再猜
    assert statuses == {"deleted"}


def test_sync_subscribed_series_still_aborts_on_rate_limited_error(tmp_path: Path) -> None:
    """明确限流在第一次响应时中止，不消耗后续系列请求。"""

    class _RateLimitedApi:
        def __init__(self) -> None:
            self.calls = 0

        def novel_series(self, series_id, **kwargs):
            self.calls += 1
            return dict(RATE_LIMITED_ERROR)

        def parse_qs(self, url):
            return None

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    _seed_subscribed_series(db, 8, start=2200)
    api = _RateLimitedApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_subscribed_series()
    finally:
        db.close()

    assert api.calls == 1
    assert stats["aborted_reason"] == "rate_limited"
    assert stats["incomplete"] is True
    assert stats.get("series_deleted") is None


def test_sync_subscribed_series_deleted_series_resets_failure_streak(tmp_path: Path) -> None:
    """一个「确定已删除」的响应证明 API 还活着，应该重置连续失败计数。

    否则 4 次未知失败 + 1 个已删系列 + 4 次未知失败 会被累加成 8 连败误判风控。
    """
    responses = [
        {"novel_series_detail": None},  # unknown ×4
        {"novel_series_detail": None},
        {"novel_series_detail": None},
        {"novel_series_detail": None},
        dict(DEAD_SERIES_ERROR),  # 确定结论 → 重置
        {"novel_series_detail": None},  # unknown ×4，仍未达阈值
        {"novel_series_detail": None},
        {"novel_series_detail": None},
        {"novel_series_detail": None},
    ]

    class _MixedApi:
        def __init__(self) -> None:
            self.calls = 0

        def novel_series(self, series_id, **kwargs):
            response = responses[self.calls]
            self.calls += 1
            return response

        def parse_qs(self, url):
            return None

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    _seed_subscribed_series(db, len(responses), start=2300)
    api = _MixedApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_subscribed_series()
    finally:
        db.close()

    assert api.calls == len(responses)
    assert "aborted_reason" not in stats
    assert stats["series_deleted"] == 1


def test_sync_subscribed_series_marks_abort_reason_on_empty_responses(tmp_path: Path) -> None:
    """空响应路径同样要产出 aborted_reason 标记。"""

    class _EmptyApi:
        def __init__(self) -> None:
            self.calls = 0

        def novel_series(self, series_id, **kwargs):
            self.calls += 1
            return {}

        def parse_qs(self, url):
            return None

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    _seed_subscribed_series(db, 6, start=1200)
    api = _EmptyApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_subscribed_series()
    finally:
        db.close()

    assert api.calls == 5
    assert stats["aborted_reason"] == "series_detail_unavailable"
    assert stats["incomplete"] is True


def test_sync_subscribed_series_completes_without_abort_markers(tmp_path: Path, monkeypatch) -> None:
    """正常跑完时不能出现 aborted_reason / truncated / incomplete。"""

    class _SeriesApi:
        def novel_series(self, series_id, **kwargs):
            return {
                "novel_series_detail": {
                    "title": "普通系列",
                    "caption": "",
                    "user": {"id": 1, "name": "作者", "account": "acc"},
                    "content_count": 1,
                },
                "novels": [{"id": 601}],
                "next_url": None,
            }

        def parse_qs(self, url):
            return None

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    _seed_subscribed_series(db, 2, start=1300)
    monkeypatch.setattr(db, "novel_archive_complete", lambda *a, **k: True)
    service = BookmarkNovelSyncService(_SeriesApi(), db, _Storage(), settings)

    try:
        stats = service.sync_subscribed_series()
    finally:
        db.close()

    assert "aborted_reason" not in stats
    assert "truncated" not in stats
    assert "incomplete" not in stats
    assert stats["series_processed"] == 2
    assert stats["series_remaining"] == 0


def test_sync_subscribed_series_marks_rotation_when_page_limit_reached(tmp_path: Path, monkeypatch) -> None:
    """已保存且可继续的系列分页属于正常轮转，异常续页仍保留截断标记。"""

    class _PagedSeriesApi:
        def __init__(self) -> None:
            self.calls = 0

        def novel_series(self, series_id, **kwargs):
            self.calls += 1
            return {
                "novel_series_detail": {
                    "title": "长系列",
                    "caption": "",
                    "user": {"id": 1, "name": "作者", "account": "acc"},
                    "content_count": 60,
                },
                "novels": [{"id": 1000 + self.calls}],
                "next_url": f"https://app-api.pixiv.net/v2/novel/series?last_order={self.calls}",
            }

        def parse_qs(self, url):
            return {"last_order": "10"}

    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    db = Database(settings.storage.db_path)
    db.init_schema()
    _seed_subscribed_series(db, 1, start=11471205)
    monkeypatch.setattr(db, "novel_archive_complete", lambda *a, **k: True)
    api = _PagedSeriesApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_subscribed_series()
    finally:
        db.close()

    assert api.calls == 2  # 首页 + 1 次翻页后触顶
    assert stats["rotation_pending"] is True
    assert stats["series_pages_pending"] == 1
    assert not stats.get("truncated")
    assert stats["incomplete"] is True
    assert "aborted_reason" not in stats  # 截断不是风控中止


def test_sync_bookmarks_marks_truncated_when_page_limit_reached(tmp_path: Path) -> None:
    """收藏同步触及翻页上限时，同样要标记未取完。"""

    class _EndlessBookmarkApi:
        def __init__(self) -> None:
            self.calls = 0

        def user_bookmarks_novel(self, **kwargs):
            self.calls += 1
            return SimpleNamespace(novels=[SimpleNamespace(id=self.calls)],
                next_url=f"https://app-api.pixiv.net/v1/user/bookmarks/novel?offset={self.calls * 30}")

        def parse_qs(self, next_url):
            if next_url == "loop":
                return {"user_id": 1, "restrict": "public", "offset": self.calls * 30}
            return None

    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    db = Database(settings.storage.db_path)
    db.init_schema()
    api = _EndlessBookmarkApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync(1, ["public"])
    finally:
        db.close()

    assert api.calls == 2
    assert stats["truncated"] is True
    assert stats["incomplete"] is True


def test_sync_following_novels_marks_truncated_on_author_page_limit(tmp_path: Path) -> None:
    """单作者作品列表触及翻页上限时，stats 必须标记未取完。"""

    class EndlessAuthorNovelsApi:
        def __init__(self) -> None:
            self.user_novels_calls = 0

        def user_following(self, **kwargs):
            return SimpleNamespace(
                user_previews=[SimpleNamespace(user=SimpleNamespace(id=7, name="作者"))],
                next_url=None,
            )

        def user_novels(self, **kwargs):
            self.user_novels_calls += 1
            return SimpleNamespace(novels=[], next_url="loop")

        def parse_qs(self, next_url):
            if next_url == "loop":
                return {"user_id": 7, "page": self.user_novels_calls + 1}
            return None

    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    settings.sync.max_pages_per_run = 3
    api = EndlessAuthorNovelsApi()
    service = BookmarkNovelSyncService(api, _FollowingFakeDb(), _Storage(), settings)

    stats = service.sync_following_novels()

    assert api.user_novels_calls == 3
    assert stats["truncated"] is True
    assert stats["incomplete"] is True


class _ExistingArchiveDb(_FollowingFakeDb):
    """本地库里所有小说都已完整归档（跳过判定的直接依据）。"""

    def novel_archive_complete(self, novel_id, require_assets=False):
        return 1 <= novel_id < 200


def test_sync_following_novels_stops_author_scan_immediately_on_existing_streak(
    tmp_path: Path,
    caplog,
) -> None:
    """连续命中已存在达到阈值时：只打印一次停止日志，并立刻退出该用户的扫描。

    回归：修复前只置 stop_author_scan 标记却不 break 本页循环，剩余条目继续跑，
    每条都重复打印"Stopping user ... scan"（生产日志里同一用户从 48 打到 60）。
    """

    class _PagedAuthorApi:
        def __init__(self) -> None:
            self.user_novels_calls = 0

        def user_following(self, **kwargs):
            return SimpleNamespace(
                user_previews=[SimpleNamespace(user=SimpleNamespace(id=7, name="作者"))],
                next_url=None,
            )

        def user_novels(self, **kwargs):
            self.user_novels_calls += 1
            start = (self.user_novels_calls - 1) * 30 + 1
            return SimpleNamespace(
                novels=[SimpleNamespace(id=novel_id) for novel_id in range(start, start + 30)],
                next_url="loop",
            )

        def parse_qs(self, next_url):
            if next_url == "loop":
                return {"user_id": 7, "offset": self.user_novels_calls * 30}
            return None

    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    api = _PagedAuthorApi()
    service = BookmarkNovelSyncService(api, _ExistingArchiveDb(), _Storage(), settings)

    with caplog.at_level(logging.INFO, logger="pixiv_novel_sync.sync_engine"):
        stats = service.sync_following_novels()

    stop_logs = [r for r in caplog.records if "consecutive existing novels" in r.getMessage()]
    assert len(stop_logs) == 1  # 只打印一次
    assert api.user_novels_calls == 2  # 第二页刚触顶就退出，没有继续翻页
    assert stats["skipped"] == 31  # 第一页 30 本 + 第二页触发阈值的那 1 本


# ── 正文不可获取（作品被删除/设为私密）识别 ─────────────────────

_UNAVAILABLE_BODY = (
    '{"error":{"user_message":"尚无此页","message":"","reason":"","user_message_details":{}}}'
)
_PIXIVPY_MISLEADING_REASON = (
    "Extract novel content error: 'NoneType' object has no attribute 'groups'"
)


def test_sync_novel_reports_content_unavailable_with_clear_chinese_log(
    tmp_path: Path,
    caplog,
) -> None:
    """webview 返回 {"error": ...} 时：清晰中文日志 + 单独计入 content_unavailable。"""

    class _UnavailableApi(_Api):
        def webview_novel(self, novel_id: int):
            raise PixivError(_PIXIVPY_MISLEADING_REASON, body=_UNAVAILABLE_BODY)

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    service = BookmarkNovelSyncService(_UnavailableApi(), db, _Storage(), settings)

    try:
        with caplog.at_level(logging.WARNING, logger="pixiv_novel_sync.sync_engine"):
            counters = service._sync_novel(
                _Novel(), "public", True, True, True, source_type="bookmark_public"
            )
    finally:
        db.close()

    assert counters["content_unavailable"] == 1
    assert counters.get("failed", 0) == 0
    messages = [record.getMessage() for record in caplog.records]
    assert any("小说 100 正文不可获取" in msg and "尚无此页" in msg for msg in messages)
    assert any("可能已被删除或设为私密" in msg for msg in messages)
    # 不能再把 pixivpy 内部那句误导性的 AttributeError 文本抛给用户
    assert all("has no attribute" not in msg for msg in messages)


def test_sync_novel_keeps_failed_path_when_error_json_unparsable(tmp_path: Path) -> None:
    """fail-safe：解析不出 error JSON 的一律按原有失败路径处理（仍可重试）。"""

    class _HtmlErrorApi(_Api):
        def webview_novel(self, novel_id: int):
            raise PixivError("Extract novel content error: boom", body="<html>502</html>")

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    service = BookmarkNovelSyncService(_HtmlErrorApi(), db, _Storage(), settings)

    try:
        counters = service._sync_novel(
            _Novel(), "public", True, True, True, source_type="bookmark_public"
        )
    finally:
        db.close()

    assert counters["failed"] == 1
    assert "content_unavailable" not in counters


def test_sync_novel_propagates_account_rate_limit(tmp_path: Path) -> None:
    """限流的 error JSON 是临时失败，不能被归类为"正文不可获取"。"""

    class _RateLimitedApi(_Api):
        def webview_novel(self, novel_id: int):
            raise PixivError(
                "Extract novel content error: boom",
                body='{"error":{"user_message":"","message":"Rate Limit","reason":""}}',
            )

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    service = BookmarkNovelSyncService(_RateLimitedApi(), db, _Storage(), settings)

    try:
        with pytest.raises(sync_engine.SyncRateLimited):
            service._sync_novel(_Novel(), "public", True, True, True, source_type="bookmark_public")
        assert db.conn.execute("SELECT COUNT(*) FROM novel_fetch_attempts").fetchone()[0] == 0
    finally:
        db.close()


def test_sync_subscribed_series_counts_content_unavailable_separately(
    tmp_path: Path,
    monkeypatch,
    caplog,
) -> None:
    """系列章节正文不可获取时单独计数，不混进 failed。"""

    class _SeriesApi:
        def novel_series(self, series_id, **kwargs):
            return {
                "novel_series_detail": {
                    "title": "含失效章节的系列",
                    "caption": "",
                    "user": {"id": 1, "name": "作者", "account": "acc"},
                    "content_count": 1,
                },
                "novels": [{"id": 19940607}],
                "next_url": None,
            }

        def parse_qs(self, url):
            return None

        def novel_detail(self, novel_id: int):
            detail = _Novel()
            detail.id = novel_id
            return SimpleNamespace(novel=detail)

        def webview_novel(self, novel_id: int):
            raise PixivError(_PIXIVPY_MISLEADING_REASON, body=_UNAVAILABLE_BODY)

    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    _seed_subscribed_series(db, 1, start=1400)
    monkeypatch.setattr(db, "novel_archive_complete", lambda *a, **k: False)
    service = BookmarkNovelSyncService(_SeriesApi(), db, _Storage(), settings)

    try:
        with caplog.at_level(logging.WARNING, logger="pixiv_novel_sync.sync_engine"):
            stats = service.sync_subscribed_series()
    finally:
        db.close()

    assert stats["content_unavailable"] == 1
    assert stats.get("failed", 0) == 0
    assert any(
        "小说 19940607 正文不可获取" in record.getMessage() for record in caplog.records
    )


# ── 关注作者轮转（users_limit 不能永远只跑最前面几个） ──────────


class _RotationFakeDb(_FollowingFakeDb):
    """会持久化 watermark 的 DB 假件，用于跨轮次轮转断言。"""

    def __init__(self, watermark: dict | None = None) -> None:
        super().__init__()
        self.watermark = watermark

    def get_watermark(self, key):
        return self.watermark

    def update_watermark(self, key, value):
        self.watermark_updates.append(value)
        self.watermark = value


class _EightAuthorsApi:
    """8 个关注作者，返回顺序固定（模拟 Pixiv 按关注时间倒序的稳定顺序）。"""

    def __init__(self, author_ids: list[int] | None = None) -> None:
        self.author_ids = author_ids or list(range(1, 9))
        self.scanned_user_ids: list[int] = []
        self.following_calls = 0

    def user_following(self, **kwargs):
        self.following_calls += 1
        return SimpleNamespace(
            user_previews=[
                SimpleNamespace(user=SimpleNamespace(id=uid, name=f"作者{uid}"))
                for uid in self.author_ids
            ],
            next_url=None,
        )

    def user_novels(self, **kwargs):
        self.scanned_user_ids.append(int(kwargs["user_id"]))
        return SimpleNamespace(novels=[], next_url=None)

    def parse_qs(self, next_url):
        return None


def test_sync_following_novels_rotates_users_across_runs(tmp_path: Path) -> None:
    """users_limit 生效时必须轮转：第二轮换下一批作者，而不是永远跑最前面 3 个。

    回归：生产配置 users_limit=5 / 关注 53 人，每轮都只同步最前面 5 个作者，
    其余 48 个作者的新作永远抓不到（日志里连续 9 次 following_users_scanned=5）。
    """
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = _RotationFakeDb()
    api = _EightAuthorsApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    first = service.sync_following_novels(users_limit=3)
    assert api.scanned_user_ids == [1, 2, 3]
    assert first["following_users_scanned"] == 3
    assert first["users_total"] == 8
    assert first["users_remaining"] == 5
    assert first["incomplete"] is True

    api.scanned_user_ids.clear()
    service.sync_following_novels(users_limit=3)
    assert api.scanned_user_ids == [4, 5, 6]  # 自动轮转到下一批

    api.scanned_user_ids.clear()
    third = service.sync_following_novels(users_limit=3)
    assert api.scanned_user_ids[:2] == [7, 8]  # 剩下没同步过的优先
    assert api.scanned_user_ids[2] == 1  # 再回到最久未同步的作者
    assert third["users_remaining"] == 5


def test_sync_following_novels_prioritises_never_synced_users(tmp_path: Path) -> None:
    """从未同步过的作者优先于已同步过的（不论上次同步时间多早）。"""
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = _RotationFakeDb(
        {
            "last_sync_time": "2026-08-10T00:00:00+00:00",
            "user_max_ids": {"1": 100},
            "user_last_synced": {
                "1": "2026-08-01T00:00:00+00:00",
                "2": "2026-08-02T00:00:00+00:00",
                "3": "2020-01-01T00:00:00+00:00",  # 很久以前，但仍排在"从未同步"之后
            },
        }
    )
    api = _EightAuthorsApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    service.sync_following_novels(users_limit=3)

    assert api.scanned_user_ids == [4, 5, 6]


def test_following_rotation_deprioritises_authors_without_novels(tmp_path: Path) -> None:
    """已确认没有小说的作者要降频，不再每轮各占一个 users_limit 槽位。

    生产实测：298 个关注里 87 个状态是 no_novels（Pixiv 的关注不区分插画与小说，
    关注的是画师）。槽位是本任务唯一的稀缺资源，不降频就有三分之一的槽位在空转。
    """
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = _RotationFakeDb(
        {
            "last_sync_time": "2026-08-10T00:00:00+00:00",
            "user_max_ids": {},
            # 1、2 是画师且刚扫过 ⇒ 本轮应让位给 3、4、5
            "user_last_synced": {
                "1": _iso_days_ago(1),
                "2": _iso_days_ago(2),
                "3": _iso_days_ago(20),
                "4": _iso_days_ago(21),
                "5": _iso_days_ago(22),
            },
        }
    )
    db.authors_without_novels = {1, 2}
    api = _EightAuthorsApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    stats = service.sync_following_novels(users_limit=3)

    # 6/7/8 从未同步 ⇒ 最优先；1、2 被降频后连队尾都排在 3/4/5 之后
    assert api.scanned_user_ids == [6, 7, 8]
    assert stats["rotation_deprioritized"] == 2


def test_following_rotation_rechecks_empty_authors_after_window(tmp_path: Path) -> None:
    """降频不是永久跳过：超过复查窗口后必须重新回到正常排序。

    关注的画师随时可能开始写小说；永久排除等于把一个可恢复的判断变成单向门。
    """
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    stale = _iso_days_ago(sync_engine.NO_NOVELS_RECHECK_DAYS + 5)
    db = _RotationFakeDb(
        {
            "last_sync_time": "2026-08-10T00:00:00+00:00",
            "user_max_ids": {},
            "user_last_synced": {str(uid): _iso_days_ago(1) for uid in range(2, 9)}
            | {"1": stale},
        }
    )
    db.authors_without_novels = {1}
    api = _EightAuthorsApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    stats = service.sync_following_novels(users_limit=1)

    assert api.scanned_user_ids == [1]  # 窗口过期 ⇒ 又按"最久未同步"排到最前
    assert stats["rotation_deprioritized"] == 0


def test_following_rotation_reports_cycle_progress(tmp_path: Path) -> None:
    """轮转进度要用「还有几个从未同步」和「最久多少天」，不能用 users_remaining。

    users_remaining = 候选数 - users_limit，每轮恒定（生产上永远是 251），当进度看
    完全没有信息量；日志页那句「轮转中，剩 N 位作者」就是这么变成一个不动的数字的。
    """
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = _RotationFakeDb(
        {
            "last_sync_time": "2026-08-10T00:00:00+00:00",
            "user_max_ids": {},
            "user_last_synced": {"1": _iso_days_ago(9), "2": _iso_days_ago(3)},
        }
    )
    api = _EightAuthorsApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    first = service.sync_following_novels(users_limit=3)

    # 8 个候选，2 个有记录，本轮又扫了 3 个 ⇒ 还剩 3 个从未同步
    assert first["rotation_never_synced"] == 3
    assert first["users_remaining"] == 5  # 恒定值仍然保留，只是不再用来显示进度
    assert first["rotation_oldest_age_days"] == pytest.approx(9, abs=0.2)

    second = service.sync_following_novels(users_limit=3)
    assert second["rotation_never_synced"] == 0  # 单调递减到 0，这才是进度


def test_sync_following_novels_accepts_legacy_watermark_without_last_synced(tmp_path: Path) -> None:
    """旧格式 watermark（只有 user_max_ids）必须能正常加载，且不丢原有字段。"""
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = _RotationFakeDb(
        {
            "last_sync_time": "2026-08-10T00:00:00+00:00",
            "user_max_ids": {"1": 100, "2": 200},
        }
    )
    api = _EightAuthorsApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    stats = service.sync_following_novels(users_limit=3)

    assert api.scanned_user_ids == [1, 2, 3]  # 无 last_synced 记录 → 全部视为从未同步
    assert stats["users_total"] == 8
    assert db.watermark["user_max_ids"] == {"1": 100, "2": 200}  # 旧字段保留
    assert set(db.watermark["user_last_synced"]) == {"1", "2", "3"}  # 新字段补写


def test_sync_following_novels_without_users_limit_keeps_full_scan(tmp_path: Path) -> None:
    """users_limit=0（全部）时保持原行为：按关注列表顺序全量扫描，不标记未完成。"""
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = _RotationFakeDb()
    api = _EightAuthorsApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    stats = service.sync_following_novels()

    assert api.scanned_user_ids == [1, 2, 3, 4, 5, 6, 7, 8]
    assert stats["following_users_scanned"] == 8
    assert "incomplete" not in stats
    assert "users_remaining" not in stats
    # 即便不限量，也要记录每个作者的同步时间，供后续限量轮次轮转
    assert set(db.watermark["user_last_synced"]) == {str(uid) for uid in range(1, 9)}


# ── 关注列表候选集不能被 max_pages_per_run 砍掉 ────────────────────


class _PagedFollowingApi:
    """按每页 30 人分页返回关注列表（复刻 user_following 的真实分页）。"""

    PAGE_SIZE = 30

    def __init__(self, author_count: int) -> None:
        self.author_ids = list(range(1, author_count + 1))
        self.scanned_user_ids: list[int] = []
        self.following_calls = 0

    def user_following(self, **kwargs):
        offset = int(kwargs.get("offset") or 0)
        self.following_calls += 1
        page = self.author_ids[offset : offset + self.PAGE_SIZE]
        has_more = offset + self.PAGE_SIZE < len(self.author_ids)
        return SimpleNamespace(
            user_previews=[
                SimpleNamespace(user=SimpleNamespace(id=uid, name=f"作者{uid}")) for uid in page
            ],
            next_url=f"offset={offset + self.PAGE_SIZE}" if has_more else None,
        )

    def user_novels(self, **kwargs):
        self.scanned_user_ids.append(int(kwargs["user_id"]))
        return SimpleNamespace(novels=[], next_url=None)

    def parse_qs(self, next_url):
        if not next_url:
            return None
        return {"user_id": 1, "restrict": "public", "offset": int(str(next_url).split("=")[1])}


def test_following_candidate_set_ignores_max_pages_per_run(tmp_path: Path) -> None:
    """候选集枚举不能复用 max_pages_per_run。

    回归：生产 max_pages_per_run=2、user_following 每页 30 人 ⇒ 候选集封顶 60 人，
    关注数一旦超过 60，第 61 位之后永远排除在轮转之外（刚修好的 bug 换位置复发）。
    """
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    settings.sync.max_pages_per_run = 2  # 生产配置
    db = _RotationFakeDb()
    api = _PagedFollowingApi(author_count=70)
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    stats = service.sync_following_novels(users_limit=5)

    assert stats["users_total"] == 70  # 不是被砍到 60
    assert api.following_calls == 3  # 3 页全部取回
    assert "truncated" not in stats


def test_following_rotation_reaches_users_beyond_page_cap(tmp_path: Path) -> None:
    """第 61 位及之后的关注作者必须能轮到（最久未同步优先）。"""
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    settings.sync.max_pages_per_run = 2
    db = _RotationFakeDb(
        {
            "last_sync_time": "2026-08-18T00:00:00+00:00",
            "user_max_ids": {},
            # 前 60 位刚同步过，只剩 61~70 从未同步
            "user_last_synced": {str(uid): "2026-08-18T00:00:00+00:00" for uid in range(1, 61)},
        }
    )
    api = _PagedFollowingApi(author_count=70)
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    service.sync_following_novels(users_limit=5)

    assert api.scanned_user_ids == [61, 62, 63, 64, 65]


# ── 收藏翻页上限必须与作品/章节上限解耦 ──────────────────────────


class _PagedBookmarkApi:
    """收藏列表分页 fake：每页 1 条，共 ``page_count`` 页。"""

    def __init__(self, page_count: int) -> None:
        self.page_count = page_count
        self.pages_fetched = 0

    def user_bookmarks_novel(self, **kwargs):
        offset = int(kwargs.get("offset", 0) or 0)
        self.pages_fetched += 1
        page_index = offset
        if page_index >= self.page_count - 1:
            next_url = None
        else:
            next_url = f"https://app-api.pixiv.net/v1/user/bookmarks/novel?offset={page_index + 1}"
        return SimpleNamespace(novels=[SimpleNamespace(id=1000 + page_index)], next_url=next_url)

    def novel_detail(self, novel_id: int):
        return SimpleNamespace(novel=_Novel())

    def webview_novel(self, novel_id: int) -> dict:
        return {"text": "body"}

    def parse_qs(self, next_url):
        if not next_url:
            return None
        return {"user_id": 1, "restrict": "public", "offset": int(str(next_url).split("=")[1])}


def test_bookmark_pagination_uses_its_own_page_cap(tmp_path: Path) -> None:
    """收藏同步不能被 max_pages_per_run 砍掉。

    回归：生产 max_pages_per_run=2（本意是压住关注作者作品列表和系列章节的单轮体量）
    被收藏列表复用后，每轮只看最新约 60 条收藏就标 truncated/incomplete，
    历史收藏永远补不齐——而收藏恰恰是用户优先级最高的数据。
    """
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    settings.sync.bookmark_max_pages_per_run = 10
    db = Database(settings.storage.db_path)
    db.init_schema()
    api = _PagedBookmarkApi(page_count=6)
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync(1, ["public"])
    finally:
        db.close()

    assert api.pages_fetched == 6  # 6 页全部取回，没有停在第 2 页
    assert "truncated" not in stats


def test_bookmark_pagination_falls_back_to_shared_page_cap(tmp_path: Path) -> None:
    """未配置收藏专用上限时保持旧行为：跟随 max_pages_per_run。"""
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    settings.sync.bookmark_max_pages_per_run = None
    db = Database(settings.storage.db_path)
    db.init_schema()
    api = _PagedBookmarkApi(page_count=6)
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync(1, ["public"])
    finally:
        db.close()

    assert api.pages_fetched == 2
    assert stats["truncated"] is True
    assert stats["incomplete"] is True


def test_following_list_pagination_keeps_self_referencing_loop_guard(tmp_path: Path) -> None:
    """自引用 next_url 死循环兜底仍在，只是换成关注列表专用上限。"""

    class EndlessFollowingApi:
        def __init__(self) -> None:
            self.following_calls = 0

        def user_following(self, **kwargs):
            self.following_calls += 1
            return SimpleNamespace(user_previews=[], next_url="loop")

        def parse_qs(self, next_url):
            if next_url == "loop":
                return {"user_id": 1, "restrict": "public", "offset": self.following_calls * 30}
            return None

    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    settings.sync.max_pages_per_run = 2
    api = EndlessFollowingApi()
    service = BookmarkNovelSyncService(api, _RotationFakeDb(), _Storage(), settings)

    stats = service.sync_following_novels(users_limit=5)

    assert api.following_calls == 1
    assert stats["incomplete"] is True


def test_sync_following_list_stores_users_beyond_page_cap(tmp_path: Path) -> None:
    """关注用户任务同样不能被 max_pages_per_run 截断，否则第 61 人起永远进不了库。"""
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    settings.sync.max_pages_per_run = 2
    db = Database(settings.storage.db_path)
    db.init_schema()
    api = _PagedFollowingApi(author_count=70)
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_following_list()
    finally:
        db.close()

    assert stats["users"] == 70
    assert "truncated" not in stats


# ── 每作者同步配额：高产作者不能吃掉整轮预算 ──────────────────────


class _ProlificAuthorsApi:
    """每个作者都有 ``novels_per_author`` 篇作品，且全是新作（会真正落库）。"""

    def __init__(self, author_ids: list[int], novels_per_author: int) -> None:
        self.author_ids = author_ids
        self.novels_per_author = novels_per_author
        self.scanned_user_ids: list[int] = []
        self.synced_novel_ids: list[int] = []

    def user_following(self, **kwargs):
        return SimpleNamespace(
            user_previews=[
                SimpleNamespace(user=SimpleNamespace(id=uid, name=f"作者{uid}"))
                for uid in self.author_ids
            ],
            next_url=None,
        )

    def user_novels(self, **kwargs):
        user_id = int(kwargs["user_id"])
        self.scanned_user_ids.append(user_id)
        novels = []
        for index in range(self.novels_per_author):
            novel = _Novel()
            novel.id = user_id * 1000 + index
            novels.append(novel)
        return SimpleNamespace(novels=novels, next_url=None)

    def novel_detail(self, novel_id: int):
        self.synced_novel_ids.append(int(novel_id))
        novel = _Novel()
        novel.id = int(novel_id)
        return SimpleNamespace(novel=novel)

    def webview_novel(self, novel_id: int) -> dict:
        return {"text": f"正文 {novel_id}"}

    def parse_qs(self, next_url):
        return None


def test_author_quota_moves_to_next_author_instead_of_ending_run(tmp_path: Path) -> None:
    """单作者撞到配额后必须换下一个作者，而不是结束整轮。

    回归：max_items_per_run 只在切换作者之前检查，单个作者内部没有任何闸门。生产实测
    一个高产作者连跑 60 篇 52 分钟，跑完整轮预算就收工，日志里永远是
    "Following rotation: synced 1/256 users this run"——256 个作者轮一圈要 95 天。
    这里 max_items_per_run=3 故意小于单作者作品数，正好复刻那个场景：修复前只扫到
    第一个作者就结束整轮。
    """
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    settings.sync.following_max_novels_per_author = 2
    settings.sync.max_items_per_run = 3
    db = Database(settings.storage.db_path)
    db.init_schema()
    api = _ProlificAuthorsApi(author_ids=[11, 22, 33], novels_per_author=5)
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_following_novels(users_limit=3)
    finally:
        db.close()

    # 三个作者都被访问到，而不是第一个吃掉全部预算
    assert api.scanned_user_ids == [11, 22, 33]
    # 每个作者只同步了配额内的 2 篇
    assert stats["novels"] == 6
    assert stats["author_quota_hit"] == 3


def test_author_quota_none_keeps_unlimited_per_author(tmp_path: Path) -> None:
    """配额留空时保持旧行为：单作者不设上限。"""
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    settings.sync.following_max_novels_per_author = None
    settings.sync.max_items_per_run = None
    db = Database(settings.storage.db_path)
    db.init_schema()
    api = _ProlificAuthorsApi(author_ids=[11], novels_per_author=4)
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_following_novels(users_limit=1)
    finally:
        db.close()

    assert stats["novels"] == 4
    assert stats.get("author_quota_hit", 0) == 0


def test_author_with_fewer_novels_than_quota_is_not_marked_incomplete(tmp_path: Path) -> None:
    """作者作品数少于配额时不能误报撞配额，也不能把整轮标成未完成。"""
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    settings.sync.following_max_novels_per_author = 10
    db = Database(settings.storage.db_path)
    db.init_schema()
    api = _ProlificAuthorsApi(author_ids=[11, 22], novels_per_author=3)
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_following_novels(users_limit=2)
    finally:
        db.close()

    assert stats["novels"] == 6
    assert stats.get("author_quota_hit", 0) == 0
    assert "incomplete" not in stats


def test_run_hard_cap_derives_from_quota_not_max_items(tmp_path: Path) -> None:
    """整轮硬顶按 配额 × users_limit × 1.5 推导，不再直接用 max_items_per_run。"""
    settings = _settings(tmp_path)
    settings.sync.following_max_novels_per_author = 20
    settings.sync.max_items_per_run = 20

    assert sync_engine._resolve_following_author_quota(settings) == 20
    # 5 个作者 × 20 篇 × 1.5 = 150，远大于 max_items_per_run=20
    assert sync_engine._resolve_following_run_cap(settings, 5) == 150


def test_run_hard_cap_falls_back_to_max_items_without_quota(tmp_path: Path) -> None:
    """未配配额时回落 max_items_per_run，保证老配置行为不变。"""
    settings = _settings(tmp_path)
    settings.sync.following_max_novels_per_author = None
    settings.sync.max_items_per_run = 20

    assert sync_engine._resolve_following_run_cap(settings, 5) == 20


# ── 系列章节分页上限必须与作者作品分页上限解耦 ────────────────────


def test_series_max_pages_overrides_generic_cap(tmp_path: Path) -> None:
    """系列章节分页有独立上限，不再被 max_pages_per_run 锁死。

    回归：两者共用 max_pages_per_run=2 时长系列的章节列表被截断，生产实测每轮
    truncated_series=2、8 个订阅系列长期缺 76 章，高频重跑也补不齐。
    """
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    settings.sync.series_max_pages_per_run = 10

    assert sync_engine._resolve_series_max_pages(settings) == 10


def test_series_max_pages_falls_back_to_generic_cap(tmp_path: Path) -> None:
    """留空时回落 max_pages_per_run，保持老配置行为。"""
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    settings.sync.series_max_pages_per_run = None

    assert sync_engine._resolve_series_max_pages(settings) == 2


def test_series_max_pages_treats_non_positive_as_unlimited(tmp_path: Path) -> None:
    """0 / 负数表示不额外限制，交给调用方的 100 页兜底。"""
    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    settings.sync.series_max_pages_per_run = 0

    assert sync_engine._resolve_series_max_pages(settings) is None


def test_series_pagination_walks_past_generic_cap(tmp_path: Path, monkeypatch) -> None:
    """章节分页实际翻页数由 series_max_pages_per_run 决定，而非 max_pages_per_run。"""

    class _PagedSeriesApi:
        def __init__(self) -> None:
            self.calls = 0

        def novel_series(self, series_id, **kwargs):
            self.calls += 1
            return {
                "novel_series_detail": {
                    "title": "长系列",
                    "caption": "",
                    "user": {"id": 1, "name": "作者", "account": "acc"},
                    "content_count": 60,
                },
                "novels": [{"id": 1000 + self.calls}],
                "next_url": f"https://app-api.pixiv.net/v2/novel/series?last_order={self.calls}",
            }

        def parse_qs(self, url):
            return {"last_order": "10"}

    settings = _settings(tmp_path)
    settings.sync.max_pages_per_run = 2
    settings.sync.series_max_pages_per_run = 5
    db = Database(settings.storage.db_path)
    db.init_schema()
    _seed_subscribed_series(db, 1, start=11471205)
    monkeypatch.setattr(db, "novel_archive_complete", lambda *a, **k: True)
    api = _PagedSeriesApi()
    service = BookmarkNovelSyncService(api, db, _Storage(), settings)

    try:
        stats = service.sync_subscribed_series()
    finally:
        db.close()

    assert api.calls == 5  # 首页 + 4 次翻页，而不是停在 max_pages_per_run=2
    assert stats["series_pages_pending"] == 1
    assert stats["incomplete"] and stats["rotation_pending"]


def test_series_pagination_source_uses_dedicated_resolver() -> None:
    """章节分页必须调用 _resolve_series_max_pages，而不是直读 max_pages_per_run。"""
    from pixiv_novel_sync.sync import subscribed_series
    source = Path(subscribed_series.__file__).read_text(encoding="utf-8")

    assert "series_safety_limit = _resolve_series_max_pages(service.settings)" in source
    assert "series_safety_limit = service.settings.sync.max_pages_per_run" not in source


def test_every_incomplete_marker_declares_why() -> None:
    """每个 stats["incomplete"] = True 都要同时说明「为什么没跑完」。

    webapp.py:_task_log_status_for_stats 按三个标记决定日志颜色：``truncated`` /
    ``aborted_reason`` 记 partial（黄），``rotation_pending`` 记 succeeded（绿，
    因为轮转跑不完是设计如此）。只置 incomplete 而不说明原因的站点会落到"默认
    partial"，于是黄色重新变成常态——那正是这条断言要拦住的退化。

    源码断言而不是行为断言：这是个"新增代码时别忘了"的约束，只有 grep 才拦得住
    下一个补 incomplete 的人。
    """
    from pixiv_novel_sync.sync import following_rotation, subscribed_series
    source = '\n'.join(Path(module.__file__).read_text(encoding='utf-8')
                       for module in (sync_engine, following_rotation, subscribed_series)).splitlines()

    marker_lines = [i for i, line in enumerate(source) if 'stats["incomplete"] = True' in line]
    assert len(marker_lines) >= 10, "incomplete 站点数量骤降，断言该更新了"

    undeclared: list[int] = []
    for index in marker_lines:
        # 原因标记就写在同一段里：往前 8 行往后 4 行足够覆盖所有现存写法
        window = "\n".join(source[max(index - 8, 0) : index + 5])
        if not any(
            reason in window
            for reason in ('stats["truncated"]', "aborted_reason", 'stats["rotation_pending"]')
        ):
            undeclared.append(index + 1)

    assert not undeclared, (
        f"sync_engine.py 第 {undeclared} 行只置了 incomplete，没说明是截断、熔断还是轮转"
    )


def test_user_backup_incomplete_marker_declares_why() -> None:
    """jobs/services.py 的 incomplete 站点同样要说明原因。"""
    from pixiv_novel_sync.jobs import services

    source = Path(services.__file__).read_text(encoding="utf-8").splitlines()
    marker_lines = [i for i, line in enumerate(source) if 'stats["incomplete"] = True' in line]
    for index in marker_lines:
        window = "\n".join(source[max(index - 8, 0) : index + 5])
        if not any(
            reason in window
            for reason in ('stats["truncated"]', "aborted_reason", 'stats["rotation_pending"]')
        ):
            raise AssertionError(f"jobs/services.py 第 {index + 1} 行只置了 incomplete")


@pytest.mark.parametrize('users_limit', [0, 2])
def test_sync_following_novels_cancellation_saves_watermark(tmp_path: Path, users_limit: int) -> None:
    """T1-04：第 2 个作者处被取消，第 1 个作者的轮转时间戳必须已落水位。

    回归：旧代码 _save_watermark 只在正常收尾时调用，取消/异常直接丢掉整轮进度，
    下一轮又挑中同一批作者，队尾作者永远饿死。
    """
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = _RotationFakeDb()
    api = _EightAuthorsApi(author_ids=[1, 2])

    def progress_callback(event_type: str, data: dict) -> None:
        if event_type == "user_start" and data.get("author_id") == 2:
            raise InterruptedError("stop")

    service = BookmarkNovelSyncService(api, db, _Storage(), settings)
    with pytest.raises(InterruptedError):
        service.sync_following_novels(users_limit=users_limit, progress_callback=progress_callback)

    assert db.watermark_updates, "取消时水位必须落盘"
    last = db.watermark_updates[-1]
    assert "1" in last["user_last_synced"]
    assert "2" not in last["user_last_synced"]
    assert last['user_fail_streak'] == {}


def test_following_rotation_writes_one_checkpoint_per_run(tmp_path):
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = _RotationFakeDb()
    service = BookmarkNovelSyncService(_EightAuthorsApi([1, 2]), db, _Storage(), settings)
    service.sync_following_novels(users_limit=2)
    checkpoints = [entry for entry in db.watermark_updates if 'user_last_synced' in entry]
    assert len(checkpoints) == 1
    assert set(checkpoints[0]['user_last_synced']) == {'1', '2'}



# --------------------------------------------------------------------------
# 认证失败（access token 过期）的引擎侧语义，T-auth-01~04
#
# 生产事故（2026-11-20~23）：token 1 小时 TTL 过期后，长轮任务的尾部调用
# 全部失败，旧实现把它们堆成 failed / 触发 rate_limited 熔断——归因错误且
# 浪费一整轮预算。auth_failed 是确定性错误：立即中止本轮并显式记因。
# --------------------------------------------------------------------------


class _AuthFailApi:
    """novel_detail 返回 OAuth 错误体（token 过期的真实形态）。"""

    def novel_detail(self, novel_id: int) -> dict:
        return {
            "error": {
                "user_message": "",
                "message": (
                    "Error occurred at the OAuth process. Please check your "
                    "Access Token to fix this. Error Message: invalid_grant"
                ),
                "reason": "",
            }
        }

    def webview_novel(self, novel_id: int) -> dict:
        return {"text": ""}


def test_fetch_novel_invalid_grant_raises_auth_failed_code(tmp_path: Path) -> None:
    """fetch_novel：认证失败错误页必须带着 auth_failed 码抛出（而非 pixiv_error_page）。"""
    err = None
    try:
        sync_engine.fetch_novel(_AuthFailApi(), 100)
    except Exception as exc:
        err = exc
    assert isinstance(err, sync_engine.PixivFetchError)
    assert err.code == "auth_failed"


def test_sync_novel_auth_failed_raises_sync_auth_failed(tmp_path: Path) -> None:
    """_sync_novel：认证失败转抛 SyncAuthFailed，调用方据此中止（而非计 failed）。"""
    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    service = BookmarkNovelSyncService(_AuthFailApi(), db, _Storage(), settings)
    with pytest.raises(sync_engine.SyncAuthFailed):
        service._sync_novel(_Novel(), "public", True, True, True, source_type="bookmark_public")


class _AuthFailBookmarkApi(_AuthFailApi):
    """user_bookmarks_novel 正常返回两本，novel_detail 全部认证失败。"""

    def user_bookmarks_novel(self, **kwargs):
        return SimpleNamespace(
            novels=[SimpleNamespace(id=100), SimpleNamespace(id=101)], next_url=None
        )

    def parse_qs(self, next_url):
        return None


def test_bookmark_sync_aborts_with_auth_failed_reason(tmp_path: Path) -> None:
    """收藏同步：token 失效立即中止并记 auth_failed，不把错误页堆成 failed。"""
    settings = _settings(tmp_path)
    settings.sync.max_items_per_run = 10
    settings.sync.max_pages_per_run = 2
    settings.sync.bookmark_max_pages_per_run = None
    db = Database(settings.storage.db_path)
    db.init_schema()
    service = BookmarkNovelSyncService(_AuthFailBookmarkApi(), db, _Storage(), settings)
    stats = service.sync(user_id=1, restricts=["public"], write_raw_text=True)
    assert stats.get("aborted_reason") == "auth_failed"
    assert stats.get("incomplete") is True
    assert stats.get("failed", 0) == 0


# --------------------------------------------------------------------------
# 订阅系列轮转与小说失败退避，T-rot-01~02
#
# 生产事故（2026-11）：队列按 watchlist 固定顺序从头线性走，熔断后 193/216
# 个系列连续 3.5 天零访问；连败章节无失败记忆，每轮原样重试烧掉整轮预算。
# --------------------------------------------------------------------------


def test_order_subscribed_series_ignores_status_checks(tmp_path: Path) -> None:
    """已检查过的系列排到队尾：熔断后下一轮从断点续跑而非从队头重来。"""
    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    db.upsert_subscribed_series(1, "A", "", 1, None, 2)
    db.upsert_subscribed_series(2, "B", "", 1, None, 2)
    db.upsert_series_status(2, "normal")
    db.update_watermark("subscribed_series_visit", {}, key="1")
    service = BookmarkNovelSyncService(_Api(), db, _Storage(), settings)

    queue = [{"series_id": "1"}, {"series_id": "3"}, {"series_id": "2"}]
    ordered = service._order_subscribed_series_for_rotation(queue)
    assert [item["series_id"] for item in ordered] == ["2", "3", "1"]


def test_partial_follow_refresh_preserves_complete_snapshot(tmp_path: Path):
    from types import SimpleNamespace
    from pixiv_novel_sync.sync.following_snapshot import read_following_snapshot, save_following_snapshot

    settings = _settings(tmp_path)
    settings.pixiv.user_id = 99
    db = Database(settings.storage.db_path)
    try:
        db.init_schema()
        save_following_snapshot(db, 99, [SimpleNamespace(id=1, name="first")])
        api = SimpleNamespace(user_following=lambda **query: {"error": {"message": "failed"}})
        service = BookmarkNovelSyncService(api, db, _Storage(), settings)
        assert service.sync_following_list()["incomplete"]
        assert [user.id for user in read_following_snapshot(db, 99)] == [1]
        assert read_following_snapshot(db, 100) is None
        db.update_watermark("following_public:99", {"observed_at": "2020-01-01T00:00:00+00:00", "members": {"1": "first"}})
        assert read_following_snapshot(db, 99) is None
        save_following_snapshot(db, 99, [])
        assert read_following_snapshot(db, 99) == []
    finally:
        db.close()


@pytest.mark.parametrize("continuation", [{}, {"offset": 0}, {"offset": 30, "user_id": 100},
                                         {"offset": 30, "restrict": "private"}])
def test_invalid_public_list_continuation_cannot_replace_snapshot(tmp_path, continuation):
    from pixiv_novel_sync.sync.following_snapshot import read_following_snapshot, save_following_snapshot

    settings = _settings(tmp_path)
    settings.pixiv.user_id = 99
    requests = []

    def user_following(**query):
        requests.append(query)
        return SimpleNamespace(user_previews=[SimpleNamespace(id=2)], next_url="next" if len(requests) == 1 else None)

    api = SimpleNamespace(user_following=user_following, parse_qs=lambda url: continuation if url else None)
    db = Database(settings.storage.db_path)
    try:
        db.init_schema()
        save_following_snapshot(db, 99, [SimpleNamespace(id=1)])
        stats = BookmarkNovelSyncService(api, db, _Storage(), settings).sync_following_list()
        assert stats.get("aborted_reason") == "fetch_failed"
        assert requests == [{"user_id": 99, "restrict": "public"}]
        assert [user.id for user in read_following_snapshot(db, 99)] == [1]
    finally:
        db.close()


@pytest.mark.parametrize("entry", ["list", "novels"])
def test_cancelled_public_list_cannot_publish_snapshot(tmp_path, entry):
    from pixiv_novel_sync.sync.following_snapshot import read_following_snapshot

    settings = _settings(tmp_path)
    settings.pixiv.user_id = 99
    stopped = False

    def user_following(**query):
        nonlocal stopped
        stopped = True
        return SimpleNamespace(user_previews=[SimpleNamespace(id=1)], next_url=None)

    db = Database(settings.storage.db_path)
    try:
        db.init_schema()
        api = SimpleNamespace(user_following=user_following, parse_qs=lambda url: None)
        service = BookmarkNovelSyncService(api, db, _Storage(), settings, lambda: stopped)
        with pytest.raises(InterruptedError):
            if entry == "list":
                service.sync_following_list()
            else:
                service.sync_following_novels(users_limit=1)
        assert read_following_snapshot(db, 99) is None
    finally:
        db.close()


def test_following_novels_reuses_list_without_repeating_network_fetch(tmp_path):
    settings = _settings(tmp_path)
    settings.pixiv.user_id = 1
    db = Database(settings.storage.db_path)
    try:
        db.init_schema()
        api = _PagedFollowingApi(author_count=70)
        service = BookmarkNovelSyncService(api, db, _Storage(), settings)
        service.sync_following_list()
        calls_after_list = api.following_calls
        for iteration in range(3):
            result = service.sync_following_novels(users_limit=5)
            assert result["following_snapshot_used"] is True
        assert api.following_calls == calls_after_list == 3
        assert len(set(api.scanned_user_ids)) == 15
    finally:
        db.close()


def test_order_subscribed_series_falls_back_on_db_error(tmp_path: Path) -> None:
    """轮转时间戳读取失败时原样退回（fail-safe），不阻同步。"""
    settings = _settings(tmp_path)

    class _BrokenDb:
        @property
        def conn(self):
            raise RuntimeError("conn unavailable")

    service = BookmarkNovelSyncService(_Api(), _BrokenDb(), _Storage(), settings)
    queue = [{"series_id": "5"}, {"series_id": "6"}]
    assert service._order_subscribed_series_for_rotation(queue) == queue


def test_sync_novel_failure_records_cooldown(tmp_path: Path) -> None:
    """三连败进入冷却：_novel_in_fetch_cooldown 变真；成功后清零。"""
    settings = _settings(tmp_path)
    db = Database(settings.storage.db_path)
    db.init_schema()
    db.upsert_user(UserRecord(user_id=1, name="author", account="acc", raw_json="{}"))
    db.upsert_novel(
        NovelRecord(
            novel_id=100, user_id=1, series_id=None, title="t", caption="",
            visible=True, restrict="public", x_restrict=0, text_length=4,
            total_bookmarks=0, total_views=0, cover_url=None, tags_json="[]",
            create_date="2026-01-01T00:00:00+00:00", raw_json="{}", meta_hash="h",
        )
    )
    # 每次调用都报错页的 API
    class _FailApi:
        def novel_detail(self, novel_id: int) -> dict:
            return {"error": {"user_message": "", "message": "temporary detail failure", "reason": ""}}

        def webview_novel(self, novel_id: int) -> dict:
            return {"text": ""}

    service = BookmarkNovelSyncService(_FailApi(), db, _Storage(), settings)
    for _ in range(3):
        service._sync_novel(_Novel(), "public", False, True, True, "bookmark_public")
    assert db.novel_in_fetch_cooldown(100) is True
    row = db.conn.execute(
        "SELECT failures FROM novel_fetch_attempts WHERE novel_id = 100"
    ).fetchone()
    assert row[0] == 3
    db.clear_novel_fetch_failures(100)
    assert not db.novel_in_fetch_cooldown(100)
    db.close()
