from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from pixiv_novel_sync.jobs import quick_sync, services
from pixiv_novel_sync.oauth_helper import OAuthManager
from pixiv_novel_sync.sync.following_snapshot import read_following_snapshot, save_following_snapshot
from pixiv_novel_sync.sync.series_inventory import observed_order
from pixiv_novel_sync.sync_engine import BookmarkNovelSyncService
from test_following_updates import feed
from test_sync_engine_incremental import _seed_subscribed_series
from test_user_backup_incremental import AUTHOR_ID, _novel


def test_missing_feed_cursor_preserves_history_and_eventually_finds_all(feed):
    original = feed.api.novel_follow

    def partial(restrict, offset=0):
        result = original(restrict, offset)
        if restrict == 'public':
            del result['next_url']
        return result

    feed.api.novel_follow = partial
    assert feed.service.sync_following_updates()['aborted_reason'] == 'invalid_feed_cursor'
    assert feed.db.get_watermark('following_feed:999:public') is None
    feed.api.novel_follow = original
    for unused in range(12):
        feed.service.sync_following_updates()
    assert sorted(feed.api.detail_calls) == list(range(1, 13))


def test_residual_follow_list_and_manual_backup_are_not_complete(feed):
    members = [SimpleNamespace(id=identity, name=str(identity)) for identity in (7, 8)]
    save_following_snapshot(feed.db, 999, members)
    feed.api.user_following = lambda **params: SimpleNamespace(user_previews=members[:1])
    assert feed.service.sync_following_list()['incomplete']
    assert [user.id for user in read_following_snapshot(feed.db, 999)] == [7, 8]
    feed.api.user_novels = lambda **params: SimpleNamespace(novels=[_novel(77)])
    assert services.run_user_backup_task(feed.settings, 7, api=feed.api)['incomplete']
    assert not feed.db.get_watermark('user_backup_full_refresh')


def test_failed_membership_refresh_does_not_drop_unknown_pending_author(feed):
    feed.db.conn.execute("INSERT INTO following_feed_pending(owner_id,novel_id,author_id,scope) VALUES(999,81,8,'public')")
    feed.api.novel_follow = lambda restrict, offset=0: {'novels': [{'id': 81, 'user': {'id': 8}}] if restrict == 'public' else [], 'next_url': None}
    feed.service.sync_following_list = lambda *args: {'incomplete': True}
    result = feed.service.sync_following_updates()
    assert result['feed_pending'] == 1 and result['aborted_reason'] == 'following_snapshot_unavailable'
    assert not feed.api.detail_calls


@pytest.mark.parametrize('second', [{'error': True, 'body': {}}, {},
    {'error': False, 'body': {'page': {'total': 2, 'maxPage': 2, 'watchedSeriesIds': [900]}}}])
def test_broken_watchlist_does_not_create_or_clear_candidates(feed, monkeypatch, second):
    _seed_subscribed_series(feed.db, 2)
    feed.db.add_pending_deletion('series', 900, 'unfollowed_series', '', '', '')
    feed.settings.pixiv.web_cookie = 'fixture'
    first = {'error': False, 'body': {'page': {'watchedSeriesIds': [900], 'maxPage': 2, 'total': 2}}}
    pages = iter([first, second])
    monkeypatch.setattr('requests.get', lambda *args, **kwargs: SimpleNamespace(status_code=200, json=lambda: next(pages)))
    assert feed.service.detect_unfollowed_series()['aborted_reason'] == 'watchlist_unavailable'
    assert [row[0] for row in feed.db.conn.execute('SELECT item_id FROM pending_deletions')] == [900]


def test_watchlist_has_independent_cancellable_page_delay(feed, monkeypatch):
    feed.settings.sync.delay_seconds_between_pages = 30
    feed.settings.pixiv.web_cookie = 'fixture'
    service = BookmarkNovelSyncService(feed.api, feed.db, feed.service.storage, feed.settings)
    pages = iter([900, 901])
    waits = []

    def page(*args, **kwargs):
        return SimpleNamespace(status_code=200, json=lambda: {'error': False, 'body': {'page': {
            'watchedSeriesIds': [next(pages)], 'maxPage': 2, 'total': 2,
        }}})

    def wait(seconds, stop_requested, interval):
        waits.append(seconds)
        assert not stop_requested()

    monkeypatch.setattr('requests.get', page)
    monkeypatch.setattr('pixiv_novel_sync.rate_limiter.cancellable_sleep', wait)
    assert service._fetch_remote_subscribed_series_ids() == {900, 901}
    assert len(waits) == 1 and 0 < waits[0] <= 3
    assert service.rate_limiter.default_delay == 30 and service.rate_limiter._last_request_time == 0


def test_valid_watchlist_clears_returned_series_candidate(feed, monkeypatch):
    from pixiv_novel_sync.sync.subscribed_series import _series_list

    _seed_subscribed_series(feed.db, 1)
    feed.db.add_pending_deletion("series", 900, "unfollowed_series", "系列", "作者", "")
    feed.settings.pixiv.web_cookie = "fixture"
    payload = {"error": False, "body": {"page": {"watchedSeriesIds": [900], "maxPage": 1, "total": 1}}}
    monkeypatch.setattr("requests.get", lambda *args, **kwargs: SimpleNamespace(
        status_code=200, json=lambda: payload,
    ))

    stats = {}
    observed = _series_list(feed.service, None, stats)

    assert [item["series_id"] for item in observed] == ["900"]
    assert stats["cleaned"] == 1
    assert feed.db.conn.execute("SELECT status FROM pending_deletions WHERE item_id=900").fetchone()[0] == "restored"


def test_unfollow_detection_requires_matching_series_detail_identity(feed):
    _seed_subscribed_series(feed.db, 1)
    feed.service._fetch_remote_subscribed_series_ids = lambda: {9999}
    feed.api.novel_series = lambda series_id, **kwargs: {"novel_series_detail": {"title": "missing id"}}

    stats = feed.service.detect_unfollowed_series()

    assert stats["incomplete"] and stats["aborted_reason"] == "detail_unavailable"
    assert feed.db.get_pending_deletion_count() == 0


@pytest.mark.parametrize('limit', [1, 2, 4])
def test_series_restarts_with_bounded_pages_and_rejects_short_terminal(feed, limit):
    series_id = _seed_subscribed_series(feed.db, 1)[0]
    feed.settings.sync.series_max_pages_per_run = limit
    feed.settings.sync.delay_seconds_between_series = feed.settings.sync.delay_seconds_between_chapters = 0
    calls = []

    def page(sid, last_order=None):
        index = int(last_order or 0)
        calls.append(index)
        return {'novel_series_detail': {'title': 'series', 'content_count': 4},
                'novels': [{'id': 20 + index}], 'next_url': None if index == 3 else
                f'https://app-api.pixiv.net/v2/novel/series?series_id={sid}&last_order={index + 1}'}

    feed.api.novel_series = page
    for unused in range(12):
        before = len(calls)
        result = feed.service.sync_subscribed_series()
        assert len(calls) - before <= limit
        if not result.get('incomplete'):
            break
    assert not result.get('incomplete') and observed_order(feed.db.conn, series_id) == [20, 21, 22, 23]
    feed.api.novel_series = lambda *args, **kwargs: dict(page(series_id), next_url=None)
    assert feed.service.sync_subscribed_series()['incomplete']
    assert observed_order(feed.db.conn, series_id) == [20, 21, 22, 23]


def test_series_interior_change_cannot_certify_old_prefix(feed):
    from pixiv_novel_sync.sync.series_pages import SeriesPages

    identities = [1, 2, 3, 4, 5, 6]

    def page(cursor=0):
        return {'novel_series_detail': {'content_count': 6}, 'novels': [{'id': identities[cursor]}],
                'next_url': f'https://app-api.pixiv.net/v2/novel/series?last_order={cursor+1}' if cursor < 5 else None}

    for turn in range(20):
        if turn == 1:
            identities[1] = 9
        pages = SeriesPages(feed.db, 900, 2)
        first, live = pages.first(page)
        pages.collect(first, live, 6, page, lambda: None)
        if pages.complete:
            assert pages.ids == identities
            break
    else:
        pytest.fail('稳定目录没有完成独立复核')


def test_bookmark_cooldown_does_not_take_budget(feed):
    feed.settings.sync.max_items_per_run = 1
    feed.api.user_bookmarks_novel = lambda **kw: SimpleNamespace(novels=[_novel(20), _novel(19)], next_url=None)
    for unused in range(3):
        feed.db.record_novel_fetch_failure(20, 3, 3)
    result = feed.service.sync(999, ['public'])
    assert result['failed_cooldown'] == 1 and feed.api.detail_calls == [19]


def test_content_gap_survives_quiet_round_and_retries_only_body(feed, monkeypatch):
    original = BookmarkNovelSyncService._sync_novel
    monkeypatch.setattr(services, '_login', lambda *args, **kwargs: feed.api)
    feed.api.user_novels = lambda **kw: SimpleNamespace(novels=[_novel(80)], next_url=None)
    monkeypatch.setattr(BookmarkNovelSyncService, '_sync_novel', lambda *args, **kw: {'content_unavailable': 1})
    assert quick_sync.run_scheduled_user_backup(feed.settings, include_private=True)['history_missing_bodies'] == 1
    quiet = quick_sync.run_scheduled_user_backup(feed.settings, include_private=True)
    assert quiet['history_missing_bodies'] == 1 and quiet['pages_read'] == 0
    key = f'999:{AUTHOR_ID}'
    state = feed.db.get_watermark('user_backup_page', key)
    feed.db.update_watermark('user_backup_page', dict(state, content_retry_at=None), key)
    monkeypatch.setattr(BookmarkNovelSyncService, '_sync_novel', lambda *args, **kw: pytest.fail('缺失重试时间时仍应冷却七天'))
    quiet = quick_sync.run_scheduled_user_backup(feed.settings, include_private=True)
    assert quiet['history_missing_bodies'] == 1 and quiet['pages_read'] == 0
    feed.db.update_watermark('user_backup_page', dict(state, content_retry_at='2000-01-01'), key)
    monkeypatch.setattr(BookmarkNovelSyncService, '_sync_novel', original)
    feed.settings.sync.download_assets = False
    feed.api.user_novels = lambda **kw: pytest.fail('不应重新枚举目录')
    done = quick_sync.run_scheduled_user_backup(feed.settings, include_private=True)
    assert done['history_missing_bodies'] == 0 and done['authors_complete_at_last_scan'] == 1


def test_concurrent_env_writers_preserve_both_updates(tmp_path, monkeypatch):
    path = tmp_path / '.env'
    path.touch()
    monkeypatch.setenv('ENV_PATH', str(path))
    for key in ('PIXIV_WEB_COOKIE', 'PIXIV_REFRESH_TOKEN'):
        monkeypatch.delenv(key, raising=False)
    start = Barrier(2)

    def run(action):
        start.wait(timeout=10)
        action()

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(run, action) for action in (
            lambda: OAuthManager(path).save_to_env('new-token'),
            lambda: BookmarkNovelSyncService._save_web_cookie_to_env(None, 'new-cookie'))]
        for future in futures:
            future.result(timeout=15)
    assert set(path.read_text().splitlines()) == {'PIXIV_REFRESH_TOKEN=new-token', 'PIXIV_WEB_COOKIE=new-cookie'}


def test_series_skip_has_no_per_chapter_sleep_and_real_requests_are_spaced(feed, monkeypatch):
    from pixiv_novel_sync.rate_limiter import RateLimiter

    _seed_subscribed_series(feed.db, 2)
    feed.settings.sync.series_max_pages_per_run = 2
    feed.settings.sync.delay_seconds_between_series = 10
    feed.settings.sync.delay_seconds_between_chapters = 15
    feed.settings.sync.delay_seconds_between_skips = 2
    counts = []
    monkeypatch.setattr(RateLimiter, 'wait', lambda self, delay=None, **kwargs: counts.append(delay))
    feed.api.novel_series = lambda *args, **kwargs: {'novel_series_detail': {'title': 'ok', 'content_count': 3},
        'novels': [{'id': identity} for identity in (101, 102, 103)], 'next_url': None}
    monkeypatch.setattr(feed.service, '_archive_complete_on_disk', lambda *args: True)
    monkeypatch.setattr('pixiv_novel_sync.rate_limiter.time.sleep', lambda *args: pytest.fail('本地跳过不应等待'))
    result = feed.service.sync_subscribed_series()
    assert result['skipped'] == 6 and counts == [10, 10]


def test_snapshot_batch_preserves_file_checks_and_reduces_point_queries(feed):
    identities = list(range(101, 131))
    feed.settings.sync.max_items_per_run = None
    feed.api.user_bookmarks_novel = lambda **kw: SimpleNamespace(novels=[_novel(identity) for identity in identities], next_url=None)
    feed.service.sync(999, ['public'])
    reads = []
    feed.db.conn.set_trace_callback(lambda statement: reads.append(statement) if statement.startswith('SELECT') else None)
    assert feed.service.sync(999, ['public'])['skipped'] == 30
    feed.db.conn.set_trace_callback(None)
    assert len(reads) < 25
    assert not any(statement.startswith('SELECT 1 FROM sources WHERE') for statement in reads)
    feed.db.conn.execute("DELETE FROM sources WHERE novel_id=101 AND source_key='999'")
    assert feed.service.sync(999, ['public'])['skipped'] == 30
    assert feed.db.conn.execute("SELECT 1 FROM sources WHERE novel_id=101 AND source_key='999'").fetchone()
    row = feed.db.get_novel_detail(101)
    feed.service.storage.get_novel_cover_path(row).unlink()
    assert feed.service.sync(999, ['public'])['assets_downloaded'] == 1


def test_cross_volume_copy_does_not_hold_sqlite_writer_lock(feed, monkeypatch):
    import errno
    from pixiv_novel_sync.sync import archive_files
    from pixiv_novel_sync.storage_db import Database

    feed.service._sync_novel(_novel(31), 'public', True, True, True, 'bookmark_public', '999')
    original = archive_files._copy_verified
    other = Database(feed.settings.storage.db_path)

    def rename(*args):
        raise OSError(errno.EXDEV, 'cross device')

    def copy(source, target):
        assert not feed.db.conn.in_transaction
        with other.transaction():
            other.update_watermark('concurrent-write', {'ok': True})
        original(source, target)

    monkeypatch.setattr(Path, 'rename', rename)
    monkeypatch.setattr(archive_files, '_copy_verified', copy)
    try:
        feed.service._ensure_bookmark_scope(31, 'private', 999)
        assert feed.db.get_watermark('concurrent-write')['ok']
        assert feed.db.get_watermark('bookmark_scope_move', '31') is None
    finally:
        other.close()


def test_series_import_follows_reading_order_and_retains_archive_extras(tmp_path, monkeypatch):
    from work_analysis_runtime_helpers import make_runtime_environment
    from pixiv_novel_sync.sync.series_inventory import remember_order

    env = make_runtime_environment(tmp_path, monkeypatch, texts=['alpha', 'beta', 'gamma'])
    try:
        remember_order(env.db, 10, [2, 1], 2)
        assert [row['novel_id'] for row in env.db.list_series_novel_texts(10)] == [2, 1, 3]
    finally:
        env.close()


def test_cross_volume_cleanup_preserves_changed_original(tmp_path):
    from pixiv_novel_sync.sync.archive_files import _finish_transfer

    original, copied = tmp_path / 'old', tmp_path / 'new'
    original.mkdir()
    copied.mkdir()
    (original / 'text.txt').write_text('changed')
    (copied / 'text.txt').write_text('earlier')
    with pytest.raises(ValueError, match='清理前归档内容已改变'):
        _finish_transfer(original, copied, [(Path('.'), ['text.txt'])], lambda: None)
    assert (original / 'text.txt').read_text() == 'changed'
    assert (copied / 'text.txt').read_text() == 'earlier'
