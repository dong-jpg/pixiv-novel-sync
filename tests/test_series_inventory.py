"""Chapter identity and files, rather than a count, decide whether a series is complete."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from pixiv_novel_sync.storage_db import Database
from pixiv_novel_sync.sync_engine import BookmarkNovelSyncService
from tests.test_sync_engine_incremental import _settings, _Storage, _seed_subscribed_series
import test_following_updates
from test_user_backup_incremental import _novel

feed = test_following_updates.feed


def _series_setup(feed, ids):
    feed.settings.sync.delay_seconds_between_series = 0
    feed.settings.sync.delay_seconds_between_chapters = 0
    feed.settings.sync.archive_rescan_days = 7
    feed.settings.sync.download_assets = False
    _seed_subscribed_series(feed.db, len(ids))
    feed.api.novel_series = lambda series_id, **kwargs: {
        "novel_series_detail": {"title": "series", "content_count": len(ids[series_id])},
        "novels": [{"id": identity} for identity in ids[series_id]], "next_url": None,
    }


def test_series_rechecks_oldest_across_series_after_new_chapters(feed, monkeypatch):
    ids = {900: list(range(1, 12)), 901: list(range(12, 24))}
    _series_setup(feed, ids)
    for series_id, members in ids.items():
        for identity in members:
            feed.db.conn.execute("""INSERT INTO novels(novel_id,user_id,series_id,title,visible,restrict_value,
                x_restrict,text_length,total_bookmarks,total_views,tags_json,raw_json,meta_hash)
                VALUES(?,7,?,'old',1,'public',0,1,0,0,'[]','{}','hash')""", (identity, series_id))
            feed.db.conn.execute("""INSERT INTO novel_texts(novel_id,text_raw,has_content,text_hash,fetched_at)
                VALUES(?,'body',1,'hash',datetime('now',?))""", (identity, f"-{identity + 10} days"))
    ids[901].append(24)
    calls = []

    def fetch(novel, *args, **kwargs):
        calls.append(novel.id)
        feed.db.conn.execute("UPDATE novel_texts SET fetched_at=CURRENT_TIMESTAMP WHERE novel_id=?", (novel.id,))
        return {"novels": int(novel.id == 24)}

    monkeypatch.setattr(feed.service, "_sync_novel", fetch)
    result = feed.service.sync_subscribed_series()
    assert calls == [24] + list(range(23, 13, -1))
    assert result["body_rechecks"] == 10 and result["skipped"] == 13
    assert feed.db.conn.execute("SELECT count(*) FROM sources WHERE source_type='subscribed_series'").fetchone()[0] == 23
    calls.clear()
    result = feed.service.sync_subscribed_series()
    assert calls == [24] + list(range(13, 3, -1))
    assert result["oldest_body_check_days"] <= 14


def test_recheck_deleted_series_after_expiry_or_manual_request(feed):
    _series_setup(feed, {900: []})
    feed.db.upsert_series_status(900, "deleted")
    result = feed.service.sync_subscribed_series()
    assert result["deleted_deferred"] == 1 and not result.get("incomplete")
    assert not feed.db.get_watermark("subscribed_series_visit", "900")
    feed.service.sync_subscribed_series(force_recheck=True)
    assert feed.db.conn.execute("SELECT status FROM series").fetchone()[0] == "normal"
    feed.db.conn.execute("UPDATE series SET status='deleted', last_confirmed_at=datetime('now','-8 days')")
    feed.db.upsert_series_status(900, "unknown")
    result = feed.service.sync_subscribed_series()
    assert not result.get("deleted_deferred")
    assert feed.db.conn.execute("SELECT status FROM series").fetchone()[0] == "normal"


def test_series_membership_repaired_even_when_archive_hash_matches(feed):
    _series_setup(feed, {900: [51]})
    novel = _novel(51)
    novel.series = SimpleNamespace(id=900, title="series")
    feed.api.novel_detail = lambda identity: SimpleNamespace(novel=novel)
    feed.service._sync_novel(novel, None, False, True, True, "user_backup", "7")
    feed.db.conn.execute("UPDATE novels SET series_id=NULL WHERE novel_id=51")
    result = feed.service.sync_subscribed_series()
    assert result["series_membership_repairs"] == 1
    assert feed.db.conn.execute("SELECT series_id FROM novels WHERE novel_id=51").fetchone()[0] == 900
    assert feed.db.conn.execute("SELECT count(*) FROM sources WHERE novel_id=51").fetchone()[0] == 2
    assert not result.get("texts_updated")


def test_series_limit_counts_unchanged_details(feed):
    _series_setup(feed, {900: [], 901: [], 902: []})
    result = feed.service.sync_subscribed_series(limit=1)
    assert result["series_processed"] == 1 and result["series_remaining"] == 2
    assert result["rotation_pending"] and result["incomplete"]
    feed.service.sync_subscribed_series(limit=1)
    assert feed.db.conn.execute("SELECT count(*) FROM sync_watermarks WHERE sync_type='subscribed_series_visit'").fetchone()[0] == 2


@pytest.fixture
def paged_series(feed):
    _series_setup(feed, {900: [51, 52]})
    feed.settings.sync.series_inventory_reuse_days = 7
    feed.settings.sync.download_assets = True
    feed.members = [51, 52]
    feed.calls = []

    def listing(series_id, last_order=None):
        feed.calls.append(last_order)
        return {'novel_series_detail': {'id': series_id, 'title': 'series', 'content_count': len(feed.members)},
                'novels': [{'id': identity} for identity in (feed.members[1:] if last_order else feed.members[:1])],
                'next_url': None if last_order else 'https://app-api.pixiv.net/v2/novel/series?series_id=900&last_order=1'}

    def detail(identity):
        novel = _novel(identity)
        novel.series = SimpleNamespace(id=900, title='series')
        return SimpleNamespace(novel=novel)

    feed.api.novel_series = listing
    feed.api.novel_detail = detail
    first = feed.service.sync_subscribed_series()
    assert first['series_inventory_verified'] == 1 and first['series_page_requests'] == 2
    assert feed.calls == [None, '1']
    feed.calls.clear()
    return feed


def test_recent_series_reuses_only_continuation_and_does_not_renew_verification(paged_series):
    feed = paged_series
    feed.db.conn.execute("UPDATE series_inventory SET observed_at=datetime('now','-2 days')")
    old = feed.db.conn.execute('SELECT observed_at FROM series_inventory').fetchone()[0]
    result = feed.service.sync_subscribed_series()
    assert feed.calls == [None] and result['series_page_requests'] == 1
    assert result['series_inventory_reused'] == 1 and result['skipped'] == 2
    assert not result.get('series_inventory_verified')
    assert feed.db.conn.execute('SELECT observed_at FROM series_inventory').fetchone()[0] == old
    feed.calls.clear()
    assert feed.service.sync_subscribed_series()['series_inventory_reused'] == 1
    assert feed.calls == [None]


@pytest.mark.parametrize('invalid', [{'id': 901}, {'series_id': 901}, {'content_count': 3}])
def test_continuation_with_conflicting_series_metadata_preserves_inventory(paged_series, invalid):
    feed = paged_series
    feed.settings.sync.series_inventory_reuse_days = 0
    listing = feed.api.novel_series

    def inconsistent(series_id, last_order=None):
        page = listing(series_id, last_order)
        if last_order:
            page['novel_series_detail'].update(invalid)
            page['novels'] = [{'id': 84}]
        return page

    feed.api.novel_series = inconsistent
    result = feed.service.sync_subscribed_series()
    assert result.get('aborted_reason') == 'invalid_series_page'
    assert result['truncated_series'] == 1 and not result.get('series_inventory_verified')
    assert not feed.db.get_novel_detail(84)
    assert [row[0] for row in feed.db.conn.execute('SELECT value FROM series_inventory, json_each(novel_ids_json)')] == [51, 52]


@pytest.mark.parametrize('invalid', [{'id': 1}, {'content_count': True}, {'content_count': 1.5},
                                     {'content_count': -1}, {'content_count': 10001}, {'content_count': None}])
def test_invalid_series_detail_cannot_overwrite_stored_metadata_or_reset_failure_streak(feed, invalid):
    _series_setup(feed, {identity: [] for identity in range(900, 906)})
    feed.api.novel_series = lambda series_id, **kwargs: {
        'novel_series_detail': {'id': series_id, 'title': 'incorrect', 'content_count': 0, **invalid},
        'novels': [], 'next_url': None,
    }
    result = feed.service.sync_subscribed_series()
    assert result.get('aborted_reason') == 'series_detail_unavailable'
    assert result['series_detail_errors'] == 5 and result['series_remaining'] == 1
    assert not feed.db.conn.execute("SELECT 1 FROM series WHERE title='incorrect'").fetchone()


@pytest.mark.parametrize('case', ['manual', 'disabled', 'expired', 'new_head', 'new_count', 'missing_cover',
                                  'missing_body', 'pending', 'last_failure'])
def test_series_reuse_requires_consistent_recent_inventory_and_files(paged_series, case):
    feed = paged_series
    if case == 'disabled':
        feed.settings.sync.series_inventory_reuse_days = 0
    elif case == 'expired':
        feed.db.conn.execute("UPDATE series_inventory SET observed_at=datetime('now','-8 days')")
        feed.members[1] = 54
    elif case == 'new_head':
        feed.members[0] = 53
    elif case == 'new_count':
        feed.members.append(53)
    elif case == 'missing_cover':
        feed.service.storage.get_novel_cover_path(feed.db.get_novel_detail(52)).unlink()
    elif case == 'missing_body':
        feed.db.conn.execute('DELETE FROM novel_texts WHERE novel_id=52')
    elif case == 'pending':
        feed.db.update_watermark('series_pages_v1', {'previous_digest': 'stale'}, '900')
    elif case == 'last_failure':
        feed.db.update_watermark('subscribed_series_visit', {}, '900')
    result = feed.service.sync_subscribed_series(force_recheck=case == 'manual')
    assert feed.calls == [None, '1'] and not result.get('series_inventory_reused')
    assert result['series_inventory_verified'] == 1
    assert [row[0] for row in feed.db.conn.execute('SELECT value FROM series_inventory, json_each(novel_ids_json)')] == feed.members


def test_catalog_reuse_setting_is_opt_in_and_bounded(tmp_path):
    from pixiv_novel_sync.settings import load_settings

    env = tmp_path / 'empty.env'
    config = tmp_path / 'settings.yaml'
    for value, expected in [('bad', 0), (-1, 0), (3, 3), (30, 7)]:
        config.write_text(f'sync:\n  series_inventory_reuse_days: {value}\n', encoding='utf-8')
        assert load_settings(config, env).sync.series_inventory_reuse_days == expected


@pytest.mark.parametrize("case,expected,requests", [
    ("unchanged", [], 1),
    ("replacement", [503], 1),
    ("missing_asset", [502], 1),
    ("paged_replacement", [503], 2),
])
def test_equal_series_counts_still_check_chapter_identity_and_files(tmp_path, monkeypatch, case, expected, requests):
    settings = _settings(tmp_path)
    calls, synced = [], []

    class API:
        def novel_series(self, series_id, **kwargs):
            calls.append(kwargs)
            first = {"novel_series_detail": {"title": "Series", "content_count": 2},
                     "novels": [{"id": 501}, {"id": 502}], "next_url": None}
            if case == "replacement":
                first["novels"][1]["id"] = 503
            if case == "paged_replacement":
                if kwargs:
                    return {"novels": [{"id": 503}], "next_url": None}
                first.update(novels=[{"id": 501}], next_url="https://app-api.pixiv.net/v2/novel/series?last_order=1")
            return first

        def parse_qs(self, url):
            return {"last_order": "1"}

    with Database(settings.storage.db_path) as db:
        db.init_schema()
        _seed_subscribed_series(db, 1)
        service = BookmarkNovelSyncService(API(), db, _Storage(), settings)
        complete = {501} if case == "missing_asset" else {501, 502}
        monkeypatch.setattr(service, "_archive_complete_on_disk", lambda n, assets: n in complete)

        def sync(novel, *args, **kwargs):
            synced.append(novel.id)
            return {"novels": 1}

        monkeypatch.setattr(service, "_sync_novel", sync)
        stats = service.sync_subscribed_series()
    assert synced == expected
    assert len(calls) == requests
    assert stats["skipped"] == 2 - len(expected)
    assert stats["novels"] == len(expected)
    assert not stats.get("incomplete")


def test_invalid_series_continuation_is_incomplete(tmp_path, monkeypatch):
    settings = _settings(tmp_path)

    class API:
        def novel_series(self, series_id, **kwargs):
            if kwargs:
                return None
            return {"novel_series_detail": {"title": "Series", "content_count": 2},
                    "novels": [{"id": 501}], "next_url": "https://app-api.pixiv.net/v2/novel/series?last_order=1"}

        def parse_qs(self, url):
            return {"last_order": "1"}

    with Database(settings.storage.db_path) as db:
        db.init_schema()
        _seed_subscribed_series(db, 1)
        service = BookmarkNovelSyncService(API(), db, _Storage(), settings)
        monkeypatch.setattr(service, "_archive_complete_on_disk", lambda *args: True)
        stats = service.sync_subscribed_series()
    assert stats["incomplete"] and stats["truncated"]
    assert stats["truncated_series"] == 1


def test_remote_reorder_changes_reader_and_analysis_order_without_deleting_archive(tmp_path, monkeypatch):
    from work_analysis_runtime_helpers import make_runtime_environment
    from pixiv_novel_sync.sync.series_inventory import remember_order, observed_order
    from pixiv_novel_sync.work_analysis.manifest import capture_manifest
    from pixiv_novel_sync.storage.library_analysis import _source_identity, content_identity

    env = make_runtime_environment(tmp_path, monkeypatch, texts=['first synthetic chapter', 'second synthetic chapter'])
    try:
        assert remember_order(env.db, 10, [1,2], 2)
        assert remember_order(env.db, 10, [2,1], 2)
        assert observed_order(env.db.conn, 10) == [2,1]
        assert env.db.get_work_analysis(env.run_id)['status'] == 'invalidated'
        assert [n['novel_id'] for n in env.db.get_series_detail(10)['novels']] == [2,1]
        with env.db.read_transaction() as conn:
            manifest, _ = capture_manifest(conn, {'source_kind':'series','source_id':10})
            assert manifest['order_source'] == 'remote_order_suggestion'
            assert [n['novel_id'] for n in manifest['chapters']] == [2,1]
            assert _source_identity(conn, 'series', 10) == content_identity(manifest)
        assert not remember_order(env.db, 10, [1], 2)
        assert observed_order(env.db.conn, 10) == [2,1]
        assert env.db.conn.execute('SELECT count(*) FROM novels').fetchone()[0] == 2
    finally:
        env.close()
