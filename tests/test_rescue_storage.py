from __future__ import annotations

from pathlib import Path

import pytest

from pixiv_novel_sync.models import NovelTextRecord, SourceRecord
from pixiv_novel_sync.storage_db import Database
from rescue_catalog_test_helpers import get_rescue_catalog_item, list_rescue_catalog_sources


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / "rescue.db")
    database.init_schema()
    yield database
    database.close()


def _seed_novel(
    db: Database,
    novel_id: int = 1,
    *,
    status: str = "unknown",
    text: str | None = "正文",
    series_id: int | None = None,
    title: str = "小说",
) -> None:
    db.conn.execute(
        "INSERT OR IGNORE INTO users (user_id, name, raw_json) VALUES (2, '作者', '{}')"
    )
    db.conn.execute(
        """
        INSERT INTO novels (
            novel_id, user_id, series_id, title, visible, restrict_value, x_restrict,
            text_length, total_bookmarks, total_views, tags_json, raw_json,
            meta_hash, status
        ) VALUES (?, 2, ?, ?, 1, 'public', 0, ?, 0, 0, '["标签"]', '{}', ?, ?)
        """,
        (
            novel_id,
            series_id,
            title,
            len(text or ""),
            f"h-{novel_id}",
            status,
        ),
    )
    if text is not None:
        db.upsert_novel_text(
            NovelTextRecord(
                novel_id=novel_id,
                text_raw=text,
                text_markdown=None,
                text_hash=f"t-{novel_id}",
            )
        )
    db.conn.commit()


def test_refresh_matches_full_rebuild_for_the_same_novel(db: Database) -> None:
    _seed_novel(db, novel_id=81, status="deleted", title="系列里的一篇")
    db.upsert_source(SourceRecord(81, "bookmark_public", "1"))
    db.rebuild_rescue_catalog()
    full = get_rescue_catalog_item(db, "novel", 81)
    db.conn.execute("UPDATE novels SET title = '改过的标题' WHERE novel_id = 81")
    db.conn.commit()
    db.refresh_rescue_item("novel", 81)
    refreshed = get_rescue_catalog_item(db, "novel", 81)
    db.rebuild_rescue_catalog()
    rebuilt = get_rescue_catalog_item(db, "novel", 81)
    assert refreshed is not None and rebuilt is not None
    assert refreshed["title"] == rebuilt["title"] == "改过的标题"
    assert {key: refreshed[key] for key in refreshed if key != "refreshed_at"} == {
        key: rebuilt[key] for key in rebuilt if key != "refreshed_at"
    }
    assert full is not None and full["title"] != refreshed["title"]


def test_bad_catalog_timestamp_is_stale_and_pending_removal_is_flagged(db: Database) -> None:
    from types import SimpleNamespace

    from pixiv_novel_sync.rescue_web import _catalog_stale

    settings = SimpleNamespace(
        sync=SimpleNamespace(
            auto_sync_novel_status_interval_hours=24,
            auto_sync_series_status_interval_hours=24,
        )
    )
    assert _catalog_stale("not-a-timestamp", settings) is True

    _seed_novel(db, novel_id=82, status="deleted")
    db.conn.execute(
        """
        INSERT INTO pending_deletions (item_type, item_id, title, reason, status)
        VALUES ('novel', 82, '待删', 'missing', 'pending')
        """
    )
    db.conn.commit()
    payload = db.evaluate_rescue_novel(82)
    assert payload is not None
    assert payload["pending_removal"] is True


def test_novel_text_maintains_has_content(db: Database) -> None:
    _seed_novel(db, novel_id=90, text="正文")
    assert db.conn.execute(
        "SELECT has_content FROM novel_texts WHERE novel_id = 90"
    ).fetchone()[0] == 1

    _seed_novel(db, novel_id=91, text="  \n")
    assert db.conn.execute(
        "SELECT has_content FROM novel_texts WHERE novel_id = 91"
    ).fetchone()[0] == 0

    db.upsert_novel_text(
        NovelTextRecord(
            novel_id=90,
            text_raw=" \t\n",
            text_markdown=None,
            text_hash="t-90-empty",
        )
    )
    assert db.conn.execute(
        "SELECT has_content FROM novel_texts WHERE novel_id = 90"
    ).fetchone()[0] == 0


def test_novel_text_migration_backfills_and_preserves_foreign_key(db: Database) -> None:
    _seed_novel(db, novel_id=92, text="历史正文")
    _seed_novel(db, novel_id=93, text="   ")

    db.conn.executescript(
        """
        ALTER TABLE novel_texts RENAME TO novel_texts_current;
        CREATE TABLE novel_texts (
            novel_id INTEGER PRIMARY KEY,
            text_raw TEXT NOT NULL,
            text_markdown TEXT,
            text_hash TEXT NOT NULL,
            fetched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO novel_texts (novel_id, text_raw, text_markdown, text_hash, fetched_at)
        SELECT novel_id, text_raw, text_markdown, text_hash, fetched_at
        FROM novel_texts_current;
        DROP TABLE novel_texts_current;
        """
    )
    db.conn.commit()

    db.init_schema()

    rows = db.conn.execute(
        """
        SELECT novel_id, has_content
        FROM novel_texts
        WHERE novel_id IN (92, 93)
        ORDER BY novel_id
        """
    ).fetchall()
    assert [(row[0], row[1]) for row in rows] == [(92, 1), (93, 0)]
    assert any(
        row[2] == "novels" and row[3] == "novel_id"
        for row in db.conn.execute("PRAGMA foreign_key_list(novel_texts)").fetchall()
    )


def _seed_series(
    db: Database,
    series_id: int = 9,
    *,
    status: str = "unknown",
    total_novels: int = 0,
    title: str = "系列",
) -> None:
    db.conn.execute(
        "INSERT OR IGNORE INTO users (user_id, name, raw_json) VALUES (2, '作者', '{}')"
    )
    db.conn.execute(
        "INSERT INTO series (series_id, title, user_id, total_novels, status) VALUES (?, ?, 2, ?, ?)",
        (series_id, title, total_novels, status),
    )
    db.conn.commit()


def test_rescue_cover_prefers_current_url_then_latest_download(db: Database) -> None:
    _seed_series(db)
    _seed_novel(db, series_id=9)
    for version in ("first", "second", "third"):
        db.record_asset(1, "cover", version, f"{version}.jpg", "hash")
    db.conn.execute("UPDATE assets SET downloaded_at='2026-01-02' WHERE novel_id=1")
    db.conn.execute("UPDATE assets SET downloaded_at='2026-01-01' WHERE remote_url='second'")
    for current, expected in (("second", "second.jpg"), (None, "third.jpg"), ("missing", "third.jpg")):
        db.conn.execute("UPDATE novels SET cover_url=? WHERE novel_id=1", (current,))
        assert db.get_rescue_cover_asset(1)["local_path"] == expected
        assert db.get_rescue_series_cover_asset(9)["local_path"] == expected
    db.conn.execute("UPDATE assets SET downloaded_at='2026-01-03' WHERE remote_url='first'")
    assert db.get_rescue_cover_asset(1)["local_path"] == "first.jpg"
    assert db.get_rescue_series_cover_asset(9)["local_path"] == "first.jpg"


def test_rescue_series_cover_prefers_current_non_excluded_chapter(db: Database) -> None:
    _seed_series(db)
    for novel_id in (1, 2, 3):
        _seed_novel(db, novel_id=novel_id, series_id=9)
        db.record_asset(novel_id, "cover", "saved", f"{novel_id}.jpg", "hash")
    db.conn.execute("UPDATE novels SET cover_url='saved' WHERE novel_id IN (2,3)")
    db.conn.commit()
    assert db.get_rescue_series_cover_asset(9)["local_path"] == "2.jpg"
    db.set_rescue_override("novel", 2, "exclude")
    assert db.get_rescue_series_cover_asset(9)["local_path"] == "3.jpg"
    db.set_rescue_override("novel", 3, "exclude")
    assert db.get_rescue_series_cover_asset(9)["local_path"] == "1.jpg"


def test_rescue_chapter_page_and_series_use_one_snapshot(db: Database, monkeypatch):
    _seed_series(db, 20, status='deleted', total_novels=2)
    for identity in (10, 11):
        _seed_novel(db, identity, series_id=20)
    original = db.get_rescue_series

    def exclude_after_series_lookup(*args, **kwargs):
        series = original(*args, **kwargs)
        with Database(db.path) as writer:
            writer.set_rescue_override('novel', 10, 'exclude')
        return series

    with monkeypatch.context() as patch:
        patch.setattr(db, 'get_rescue_series', exclude_after_series_lookup)
        directory = db.list_rescue_series_chapters(20)
    assert directory['complete_count'] == directory['total'] == 2
    assert db.list_rescue_series_chapters(20)['total'] == 1


def test_catalog_rebuild_updates_only_changed_memberships(db: Database):
    _seed_series(db, 20)
    _seed_series(db, 30)
    for identity in (10, 11, 12):
        _seed_novel(db, identity, series_id=20)
    db.rebuild_rescue_catalog()
    db.conn.execute('UPDATE novels SET series_id=30 WHERE novel_id=10')
    db.conn.execute('UPDATE novels SET series_id=NULL WHERE novel_id=11')
    db.rebuild_rescue_catalog()
    assert [tuple(row) for row in db.conn.execute(
        'SELECT novel_id, series_id FROM rescue_catalog_memberships ORDER BY novel_id'
    )] == [(10, 30), (12, 20)]
    before = db.conn.total_changes
    db._replace_catalog_memberships()
    assert db.conn.total_changes == before


def test_rebuild_catalog_classifies_items_and_sources(db: Database) -> None:
    _seed_series(db, 200, status="deleted", total_novels=2)
    _seed_novel(db, 201, series_id=200, status="normal", text="章节一")
    _seed_novel(db, 202, series_id=200, status="normal", text="章节二")
    _seed_novel(db, 203, series_id=None, status="deleted", text="独立篇")
    db.upsert_source(SourceRecord(201, "following_user_scan", "2"))
    db.upsert_source(SourceRecord(202, "subscribed_series", "200"))
    db.upsert_source(SourceRecord(203, "bookmark_public", "1"))

    result = db.rebuild_rescue_catalog()

    assert result["items"] == 2
    rows = db.conn.execute(
        "SELECT item_type, item_id, content_kind FROM rescue_catalog ORDER BY item_id"
    ).fetchall()
    assert [(row[0], row[1], row[2]) for row in rows] == [
        ("series", 200, "series"),
        ("novel", 203, "standalone"),
    ]
    sources = list_rescue_catalog_sources(db, "series", 200)
    assert {item["source_kind"] for item in sources} == {
        "following_user", "subscribed_series"
    }


def test_catalog_refresh_failure_keeps_previous_snapshot(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_novel(db, 210, status="deleted", text="旧正文")
    db.rebuild_rescue_catalog()
    before = db.get_rescue_catalog_meta()

    monkeypatch.setattr(
        db,
        "_catalog_novel_rows",
        lambda _ids, *, candidates_only=False: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError, match="boom"):
        db.rebuild_rescue_catalog()

    assert db.get_rescue_catalog_meta() == before
    item = get_rescue_catalog_item(db, "novel", 210)
    assert item is not None
    assert item["rescue_state"] == "success"


def test_catalog_refresh_failure_after_replace_keeps_previous_snapshot(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_novel(db, 211, status="deleted", text="old body", title="old title")
    db.upsert_source(SourceRecord(211, "bookmark_public", "1"))
    db.rebuild_rescue_catalog()
    before_item = get_rescue_catalog_item(db, "novel", 211)
    before_sources = list_rescue_catalog_sources(db, "novel", 211)
    before_meta = db.get_rescue_catalog_meta()

    db.conn.execute("UPDATE novels SET title = 'new title' WHERE novel_id = 211")
    db.conn.commit()
    original_insert = db._insert_catalog_rows

    def fail_after_insert(rows, refreshed_at):
        original_insert(rows, refreshed_at)
        raise RuntimeError("boom after catalog insert")

    monkeypatch.setattr(db, "_insert_catalog_rows", fail_after_insert)
    with pytest.raises(RuntimeError, match="boom after catalog insert"):
        db.rebuild_rescue_catalog()

    assert get_rescue_catalog_item(db, "novel", 211) == before_item
    assert list_rescue_catalog_sources(db, "novel", 211) == before_sources
    assert db.get_rescue_catalog_meta() == before_meta


def test_refresh_failure_after_scope_delete_keeps_previous_snapshot(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_series(db, 2012, status="normal", total_novels=1)
    _seed_series(db, 2013, status="normal", total_novels=1)
    _seed_novel(
        db,
        212,
        series_id=2012,
        status="deleted",
        text="old body",
        title="old title",
    )
    db.upsert_source(SourceRecord(212, "bookmark_public", "1"))
    db.rebuild_rescue_catalog()
    before_item = get_rescue_catalog_item(db, "novel", 212)
    before_sources = list_rescue_catalog_sources(db, "novel", 212)
    before_meta = db.get_rescue_catalog_meta()
    before_memberships = [
        tuple(row)
        for row in db.conn.execute(
            "SELECT novel_id, series_id FROM rescue_catalog_memberships"
        ).fetchall()
    ]

    db.conn.execute(
        "UPDATE novels SET title = 'new title', series_id = 2013 WHERE novel_id = 212"
    )
    db.conn.execute("DELETE FROM sources WHERE novel_id = 212")
    db.conn.execute(
        "INSERT INTO sources (novel_id, source_type, source_key) "
        "VALUES (212, 'user_backup', '2')"
    )
    db.conn.commit()
    original_refresh_memberships = db._refresh_catalog_memberships

    def fail_after_membership_refresh(series_ids, novel_ids):
        original_refresh_memberships(series_ids, novel_ids)
        raise RuntimeError("boom after membership refresh")

    monkeypatch.setattr(
        db,
        "_refresh_catalog_memberships",
        fail_after_membership_refresh,
    )
    with pytest.raises(RuntimeError, match="boom after membership refresh"):
        db.refresh_rescue_item("novel", 212)

    assert get_rescue_catalog_item(db, "novel", 212) == before_item
    assert list_rescue_catalog_sources(db, "novel", 212) == before_sources
    assert db.get_rescue_catalog_meta() == before_meta
    assert [
        tuple(row)
        for row in db.conn.execute(
            "SELECT novel_id, series_id FROM rescue_catalog_memberships"
        ).fetchall()
    ] == before_memberships


@pytest.mark.parametrize("mutation", ["detach", "delete"])
def test_refresh_novel_rebuilds_suppressed_old_parent(
    db: Database,
    mutation: str,
) -> None:
    _seed_series(db, 214, status="deleted", total_novels=2)
    _seed_novel(db, 215, series_id=214, status="normal", text="chapter one")
    _seed_novel(db, 216, series_id=214, status="normal", text="chapter two")
    db.rebuild_rescue_catalog()
    assert get_rescue_catalog_item(db, "novel", 215) is None
    parent = get_rescue_catalog_item(db, "series", 214)
    assert (parent["local_count"], parent["complete_count"]) == (2, 2)

    if mutation == "detach":
        db.conn.execute("UPDATE novels SET series_id = NULL WHERE novel_id = 215")
    else:
        db.conn.execute("DELETE FROM novels WHERE novel_id = 215")
    db.conn.commit()

    result = db.refresh_rescue_item("novel", 215)

    assert result["items"] == 1
    parent = get_rescue_catalog_item(db, "series", 214)
    assert parent is not None
    assert parent["rescue_state"] == "partial"
    assert (parent["local_count"], parent["complete_count"]) == (1, 1)
    assert get_rescue_catalog_item(db, "novel", 216) is None
    assert db.conn.execute(
        "SELECT 1 FROM rescue_catalog_memberships WHERE novel_id = 215"
    ).fetchone() is None


def test_refresh_rescue_item_preserves_full_refresh_meta_and_unrelated_rows(
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_novel(db, 217, status="deleted", text="target", title="old target")
    _seed_novel(db, 218, status="deleted", text="unrelated", title="sentinel")
    db.upsert_source(SourceRecord(217, "bookmark_public", "1"))
    db.upsert_source(SourceRecord(218, "user_backup", "2"))
    db.rebuild_rescue_catalog()
    before_meta = db.get_rescue_catalog_meta()
    before_unrelated = get_rescue_catalog_item(db, "novel", 218)
    before_unrelated_sources = list_rescue_catalog_sources(db, "novel", 218)
    db.conn.execute("UPDATE novels SET title = 'new target' WHERE novel_id = 217")
    db.conn.commit()
    monkeypatch.setattr(db, "_catalog_timestamp", lambda: "2099-01-01 00:00:00")

    db.refresh_rescue_item("novel", 217)

    target = get_rescue_catalog_item(db, "novel", 217)
    assert target["title"] == "new target"
    assert target["refreshed_at"] == "2099-01-01 00:00:00"
    assert db.get_rescue_catalog_meta() == before_meta
    assert get_rescue_catalog_item(db, "novel", 218) == before_unrelated
    assert list_rescue_catalog_sources(db, "novel", 218) == before_unrelated_sources


def test_refresh_rescue_item_does_not_initialize_catalog_meta(db: Database) -> None:
    _seed_novel(db, 219, status="deleted", text="body")
    assert db.get_rescue_catalog_meta() is None

    result = db.refresh_rescue_item("novel", 219)

    assert result["items"] == 1
    assert get_rescue_catalog_item(db, "novel", 219) is not None
    assert db.get_rescue_catalog_meta() is None


def test_refresh_novel_reclassifies_parent_and_all_chapters(db: Database) -> None:
    _seed_series(db, 220, status="normal", total_novels=2)
    _seed_novel(db, 221, series_id=220, status="normal", text="章节一")
    _seed_novel(db, 222, series_id=220, status="normal", text="章节二")
    _seed_novel(db, 223, status="deleted", text="无关独立篇")
    db.rebuild_rescue_catalog()

    db.conn.execute("UPDATE series SET status = 'deleted' WHERE series_id = 220")
    db.conn.commit()
    entered = db.refresh_rescue_item("novel", 221)

    assert entered["items"] == 1
    assert get_rescue_catalog_item(db, "series", 220)["content_kind"] == "series"
    assert get_rescue_catalog_item(db, "novel", 221) is None
    assert get_rescue_catalog_item(db, "novel", 222) is None
    assert get_rescue_catalog_item(db, "novel", 223) is not None

    db.conn.execute("UPDATE series SET status = 'normal' WHERE series_id = 220")
    db.conn.commit()
    exited = db.refresh_rescue_item("novel", 221)

    assert exited["items"] == 0
    assert get_rescue_catalog_item(db, "series", 220) is None
    assert get_rescue_catalog_item(db, "novel", 221) is None
    assert get_rescue_catalog_item(db, "novel", 222) is None
    assert get_rescue_catalog_item(db, "novel", 223) is not None


def _seed_reparented_series_catalog(db: Database) -> None:
    _seed_series(db, 270, status="normal", total_novels=2, title="series A")
    _seed_novel(
        db,
        271,
        series_id=270,
        status="deleted",
        text="moved chapter",
    )
    _seed_novel(db, 272, series_id=270, status="normal", text="chapter A")
    _seed_series(db, 280, status="deleted", total_novels=2, title="series B")
    _seed_novel(db, 281, series_id=280, status="normal", text="chapter B")
    db.upsert_source(SourceRecord(271, "bookmark_public", "1"))
    db.upsert_source(SourceRecord(281, "following_user_scan", "2"))
    db.rebuild_rescue_catalog()
    assert get_rescue_catalog_item(db, "novel", 271) is not None
    assert get_rescue_catalog_item(db, "series", 280)["rescue_state"] == "partial"

    db.conn.execute("UPDATE novels SET series_id = 280 WHERE novel_id = 271")
    db.conn.commit()


def _assert_reparented_series_catalog(db: Database) -> None:
    assert get_rescue_catalog_item(db, "series", 270) is None
    target = get_rescue_catalog_item(db, "series", 280)
    assert target is not None
    assert target["rescue_state"] == "success"
    assert (target["local_count"], target["complete_count"]) == (2, 2)
    assert get_rescue_catalog_item(db, "novel", 271) is None
    assert [
        source["source_kind"]
        for source in list_rescue_catalog_sources(db, "series", 280)
    ] == ["bookmark", "following_user"]
    assert db.conn.execute(
        "SELECT series_id FROM rescue_catalog_memberships WHERE novel_id = 271"
    ).fetchone()[0] == 280


def test_refresh_old_series_closes_over_reparented_novel_scope(db: Database) -> None:
    _seed_reparented_series_catalog(db)

    result = db.refresh_rescue_item("series", 270)

    assert result["items"] == 1
    assert result["sources"] == 2
    _assert_reparented_series_catalog(db)


def test_refresh_reparented_novel_closes_over_both_series(db: Database) -> None:
    _seed_reparented_series_catalog(db)

    result = db.refresh_rescue_item("novel", 271)

    assert result["items"] == 1
    assert result["sources"] == 2
    _assert_reparented_series_catalog(db)


def test_refresh_series_rebuilds_series_and_chapter_rows(db: Database) -> None:
    _seed_series(db, 230, status="normal", total_novels=2)
    _seed_novel(db, 231, series_id=230, status="deleted", text="可恢复章节")
    _seed_novel(db, 232, series_id=230, status="normal", text="普通章节")
    db.rebuild_rescue_catalog()
    assert get_rescue_catalog_item(db, "novel", 231)["content_kind"] == "series_chapter"

    db.conn.execute("UPDATE series SET status = 'deleted' WHERE series_id = 230")
    db.conn.commit()
    entered = db.refresh_rescue_item("series", 230)

    assert entered["items"] == 1
    assert get_rescue_catalog_item(db, "series", 230) is not None
    assert get_rescue_catalog_item(db, "novel", 231) is None
    assert get_rescue_catalog_item(db, "novel", 232) is None

    db.conn.execute("UPDATE series SET status = 'normal' WHERE series_id = 230")
    db.conn.commit()
    exited = db.refresh_rescue_item("series", 230)

    assert exited["items"] == 1
    assert get_rescue_catalog_item(db, "series", 230) is None
    assert get_rescue_catalog_item(db, "novel", 231)["content_kind"] == "series_chapter"
    assert get_rescue_catalog_item(db, "novel", 232) is None


def test_refresh_standalone_novel_updates_only_target_and_sources(db: Database) -> None:
    _seed_novel(db, 240, status="deleted", text="目标正文", title="旧标题")
    _seed_novel(db, 241, status="deleted", text="无关正文")
    db.upsert_source(SourceRecord(240, "bookmark_public", "1"))
    db.upsert_source(SourceRecord(241, "bookmark_public", "1"))
    db.rebuild_rescue_catalog()
    db.conn.execute(
        "UPDATE rescue_catalog SET title = '局部刷新哨兵' "
        "WHERE item_type = 'novel' AND item_id = 241"
    )
    db.conn.execute("UPDATE novels SET title = '新标题' WHERE novel_id = 240")
    db.conn.execute("DELETE FROM sources WHERE novel_id = 240")
    db.conn.execute(
        "INSERT INTO sources (novel_id, source_type, source_key) "
        "VALUES (240, 'user_backup', '2')"
    )
    db.conn.commit()

    result = db.refresh_rescue_item("novel", 240)

    assert result["items"] == 1
    assert result["sources"] == 1
    target = get_rescue_catalog_item(db, "novel", 240)
    assert target["title"] == "新标题"
    assert target["content_kind"] == "standalone"
    assert [
        source["source_kind"]
        for source in list_rescue_catalog_sources(db, "novel", 240)
    ] == ["user_backup"]
    assert get_rescue_catalog_item(db, "novel", 241)["title"] == "局部刷新哨兵"


def test_refresh_missing_novel_cleans_catalog_and_sources(db: Database) -> None:
    _seed_novel(db, 250, status="deleted", text="将被删除")
    db.upsert_source(SourceRecord(250, "bookmark_public", "1"))
    db.rebuild_rescue_catalog()
    assert get_rescue_catalog_item(db, "novel", 250) is not None
    assert list_rescue_catalog_sources(db, "novel", 250)

    db.conn.execute("DELETE FROM novels WHERE novel_id = 250")
    db.conn.commit()
    result = db.refresh_rescue_item("novel", 250)

    assert result["items"] == 0
    assert result["sources"] == 0
    assert get_rescue_catalog_item(db, "novel", 250) is None
    assert list_rescue_catalog_sources(db, "novel", 250) == []


def test_refresh_missing_series_cleans_catalog_and_sources(db: Database) -> None:
    _seed_series(db, 260, status="deleted", total_novels=1)
    _seed_novel(db, 261, series_id=260, status="deleted", text="章节")
    db.upsert_source(SourceRecord(261, "following_user_scan", "2"))
    db.rebuild_rescue_catalog()
    assert get_rescue_catalog_item(db, "series", 260) is not None
    assert list_rescue_catalog_sources(db, "series", 260)

    db.conn.execute("DELETE FROM series WHERE series_id = 260")
    db.conn.commit()
    result = db.refresh_rescue_item("series", 260)

    # T2-52：系列行没了，但系列里的小说仍有来源记录——增量刷新与全量重建
    # 一致，保留这篇小说（旧行为直接丢弃，与 rebuild 结果不一致）。
    assert get_rescue_catalog_item(db, "series", 260) is None
    assert list_rescue_catalog_sources(db, "series", 260) == []
    assert get_rescue_catalog_item(db, "novel", 261) is not None
    assert result["items"] == 1
    db.rebuild_rescue_catalog()
    assert get_rescue_catalog_item(db, "novel", 261) is not None
    assert db.conn.execute(
        "SELECT COUNT(*) FROM rescue_catalog WHERE series_id = 260 AND item_type = 'series'"
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM rescue_catalog_memberships WHERE series_id = 260"
    ).fetchone()[0] == 0
    orphan = db.conn.execute(
        """
        SELECT n.series_id, nt.text_raw
        FROM novels n
        JOIN novel_texts nt ON nt.novel_id = n.novel_id
        WHERE n.novel_id = 261
        """
    ).fetchone()
    assert tuple(orphan) == (260, "章节")


def test_rebuild_catalog_excludes_items_pending_user_removal(db: Database) -> None:
    """已进「待确认删除」的条目不许同时出现在拯救目录。

    取消收藏/追更只会写 pending_deletions，既不清 sources 的 bookmark_ 行，也不把
    series.is_subscribed 置 0（两者都要等用户点「确认移除」）。于是一个被本人取消、
    又恰好被 Pixiv 下架的作品会同时挂在两个列表上，拯救页还给它标着「我的收藏」——
    用户读到的就是「我取消的东西被算成拯救」。两个子系统的判据本就不同
    （本人取消 vs Pixiv 下架），pending 存在时以「等你决定」为准。
    """
    _seed_novel(db, 800, status="deleted", text="取消收藏后又被删")
    db.upsert_source(SourceRecord(800, "bookmark_public", "1"))
    db.add_pending_deletion("novel", 800, "unbookmarked", "取消收藏后又被删", "作者", "")

    _seed_series(db, 810, status="deleted", total_novels=1)
    _seed_novel(db, 811, series_id=810, status="deleted", text="章节")
    db.conn.execute("UPDATE series SET is_subscribed = 1 WHERE series_id = 810")
    db.add_pending_deletion("series", 810, "unfollowed_series", "系列", "作者", "")

    # 对照：同样被删但没有 pending 记录，照旧算拯救
    _seed_novel(db, 820, status="deleted", text="真被删的")
    db.upsert_source(SourceRecord(820, "following_user_scan", "2"))

    db.rebuild_rescue_catalog()

    ids = {
        (row[0], row[1])
        for row in db.conn.execute(
            "SELECT item_type, item_id FROM rescue_catalog"
        ).fetchall()
    }
    assert ("novel", 800) not in ids
    assert ("series", 810) not in ids
    assert ("novel", 820) in ids


def _catalog_ids(db: Database) -> set[tuple[str, int]]:
    return {
        (row[0], row[1])
        for row in db.conn.execute("SELECT item_type, item_id FROM rescue_catalog").fetchall()
    }


def test_chapters_of_a_series_pending_removal_stay_out_of_the_catalog(db: Database) -> None:
    """回归（审查 2026-10-28 D1）：本人取消追更后系列进了 pending，系列条目被排除，
    但它被 Pixiv 删掉的章节仍以「系列单章」带着「我的追更」来源进拯救目录。
    章节自己有收藏来源（本人单独收藏过）时保留；人工 include 覆盖优先。"""
    _seed_series(db, 830, status="deleted", total_novels=3)
    for novel_id in (831, 832, 833):
        _seed_novel(db, novel_id, series_id=830, status="deleted", text="章节")
        db.upsert_source(SourceRecord(novel_id, "subscribed_series", "830"))
    db.upsert_source(SourceRecord(833, "bookmark_public", "1"))
    db.conn.execute("UPDATE series SET is_subscribed = 1 WHERE series_id = 830")
    db.add_pending_deletion("series", 830, "unfollowed_series", "系列", "作者", "")

    db.rebuild_rescue_catalog()
    rebuilt = _catalog_ids(db)
    assert ("series", 830) not in rebuilt
    assert ("novel", 831) not in rebuilt
    assert ("novel", 832) not in rebuilt
    assert ("novel", 833) in rebuilt  # 单独收藏过的那一章照旧

    # 增量刷新走同一条查询
    db.refresh_rescue_item("novel", 831)
    db.refresh_rescue_item("series", 830)
    assert _catalog_ids(db) == rebuilt

    db.set_rescue_override("novel", 832, "include")
    db.refresh_rescue_item("novel", 832)
    assert ("novel", 832) in _catalog_ids(db)


def test_series_read_api_counts_whitespace_only_chapters_like_the_catalog(db: Database) -> None:
    """回归（审查 2026-10-28 D3）：读接口用 SQL TRIM（只剥空格）、目录用 has_content
    （Python strip），只含换行或全角空格的章节在目录里是 partial、在读接口里却是 success。"""
    _seed_series(db, 840, status="deleted", total_novels=2)
    _seed_novel(db, 841, series_id=840, status="normal", text="正文")
    _seed_novel(db, 842, series_id=840, status="normal", text="\n\n　\n")
    db.rebuild_rescue_catalog()

    catalog_item = get_rescue_catalog_item(db, "series", 840)
    read_item = db.get_rescue_series(840)

    assert catalog_item is not None and read_item is not None
    assert read_item["complete_count"] == catalog_item["complete_count"] == 1
    assert read_item["rescue_state"] == catalog_item["rescue_state"] == "partial"


def test_rescue_lookup_and_evaluation_never_read_novel_bodies(db: Database) -> None:
    """回归（审查 2026-10-28 D2）：lookup 与评估只需要「有没有正文」，却逐篇把 text_raw
    读出来再丢掉，系列评估还用 TRIM(text_raw) 读整个系列的正文；合成库上 40 个 ID
    3.9 s、读盘 187 MB。按 ID 取正文的 get_rescue_novel 仍要读。"""
    import sqlite3

    _seed_series(db, 850, status="deleted", total_novels=2)
    _seed_novel(db, 851, series_id=850, status="deleted", text="章节一")
    _seed_novel(db, 852, series_id=850, status="deleted", text="章节二")
    _seed_novel(db, 853, status="deleted", text="独立篇")

    reads: set[tuple[str, str]] = set()

    def authorize(action, table, column, _database, _trigger):
        if action == sqlite3.SQLITE_READ and table:
            reads.add((table, column or ""))
        return sqlite3.SQLITE_OK

    db.conn.set_authorizer(authorize)
    try:
        batch = db.get_rescue_items_batch([851, 853], [850])
        evaluated = db.evaluate_rescue_novel(851)
        series = db.get_rescue_series(850)
    finally:
        db.conn.set_authorizer(None)

    assert set(batch) == {"novel:851", "novel:853", "series:850"}
    assert evaluated is not None and evaluated["rescue_state"] == "success"
    assert series is not None and series["complete_count"] == 2
    assert ("novel_texts", "text_raw") not in reads

    reads.clear()
    db.conn.set_authorizer(authorize)
    try:
        full = db.get_rescue_novel(853)
    finally:
        db.conn.set_authorizer(None)
    assert full is not None and full["text_raw"] == "独立篇"
    assert ("novel_texts", "text_raw") in reads


def test_source_url_is_derived_from_the_primary_key_and_survives_upsert(db: Database) -> None:
    """source_url 由 novel_id / series_id 唯一确定，所以它不该能被写歪。

    存在的理由：判断「Pixiv 原站还在不在」需要一个不依赖 status 推断的入口——
    status 是本地熔断/限流的产物，而原站地址是客观事实。集中拼接也顺手消掉了
    show.php / novel/series 字面量散落在 4 个文件里各拼各的问题。
    """
    from pixiv_novel_sync.models import NovelRecord

    _seed_novel(db, 900, status="deleted", text="正文")
    db.upsert_novel(
        NovelRecord(
            novel_id=900, user_id=2, series_id=None, title="小说", caption=None,
            visible=True, restrict="public", x_restrict=0, text_length=2,
            total_bookmarks=0, total_views=0, cover_url=None, tags_json="[]",
            create_date=None, raw_json="{}", meta_hash="h-900",
        )
    )
    db.upsert_subscribed_series(910, "系列", "", 2, None, 1)

    assert db.conn.execute(
        "SELECT source_url FROM novels WHERE novel_id = 900"
    ).fetchone()[0] == "https://www.pixiv.net/novel/show.php?id=900"
    assert db.conn.execute(
        "SELECT source_url FROM series WHERE series_id = 910"
    ).fetchone()[0] == "https://www.pixiv.net/novel/series/910"

    # 详情接口把地址带出来，前端不必再自己拼一遍
    detail = db.get_novel_detail(900)
    assert detail is not None
    assert detail["source_url"] == "https://www.pixiv.net/novel/show.php?id=900"


def test_list_rescues_marks_whether_the_user_still_holds_the_item(db: Database) -> None:
    """拯救目录要区分「你曾收藏/追更过」与「仅扫描备份」。

    生产实测 365 条拯救成功里 bookmark 来源为 0，全部来自 following_user_scan /
    user_backup。不标出来的话，用户没法判断哪些是自己真正在乎的丢失内容。
    """
    _seed_novel(db, 830, status="deleted", text="我收藏过的")
    db.upsert_source(SourceRecord(830, "bookmark_public", "1"))

    _seed_novel(db, 840, status="deleted", text="只是扫到的")
    db.upsert_source(SourceRecord(840, "following_user_scan", "2"))

    _seed_novel(db, 850, status="deleted", text="仅备份的")
    db.upsert_source(SourceRecord(850, "user_backup", "3"))

    _seed_series(db, 860, status="deleted", total_novels=1)
    _seed_novel(db, 861, series_id=860, status="deleted", text="章节")
    db.conn.execute("UPDATE series SET is_subscribed = 1 WHERE series_id = 860")
    db.conn.commit()

    db.rebuild_rescue_catalog()
    items = {
        (item["item_type"], item["item_id"]): item
        for item in db.list_rescues(page=1, page_size=50)["items"]
    }

    assert items[("novel", 830)]["personal_relation"] is True
    assert items[("series", 860)]["personal_relation"] is True
    assert items[("novel", 840)]["personal_relation"] is False
    assert items[("novel", 850)]["personal_relation"] is False


def test_deleting_a_bookmark_refreshes_its_rescue_catalog_entry(db: Database) -> None:
    """回归（审查 2026-10-28 W4）：删收藏只删 sources，不刷新目录，拯救页继续显示
    「我的收藏」（personal_relation=True），而实时的 personal_hold 已是 False。"""
    _seed_novel(db, 875, status="deleted", text="删收藏的那本")
    db.upsert_source(SourceRecord(875, "bookmark_public", "1"))
    db.upsert_source(SourceRecord(875, "following_user_scan", "2"))
    db.rebuild_rescue_catalog()

    def listed():
        return {
            (item["item_type"], item["item_id"]): item
            for item in db.list_rescues(page=1, page_size=50)["items"]
        }[("novel", 875)]

    assert listed()["personal_relation"] is True

    db.delete_bookmark(875)

    item = listed()
    assert item["personal_relation"] is False
    assert item["personal_hold"] is False
    assert {row["source_type"] for row in list_rescue_catalog_sources(db, "novel", 875)} == {"following_user_scan"}


def test_personal_hold_distinguishes_cancelled_from_still_held(db: Database) -> None:
    """「拯救成功」的口径：本人还收藏/追更、但 Pixiv 已打不开才算。

    用户自己取消收藏/追更只写 pending_deletions 等「确认移除」，这段窗口里条目
    若同时被 Pixiv 下架，personal_relation（来源快照）仍会是 True——因为它看的是
    sources 表的历史来源行。personal_hold 以「本地来源行/订阅标记 + 无 pending」
    为准，pending 一出现就视为本人已放手，不再是拯救。
    """
    _seed_novel(db, 870, status="deleted", text="还在收藏，被 Pixiv 删了")
    db.upsert_source(SourceRecord(870, "bookmark_public", "1"))

    _seed_novel(db, 871, status="deleted", text="取消收藏后又被删")
    db.upsert_source(SourceRecord(871, "bookmark_public", "1"))
    db.add_pending_deletion("novel", 871, "unbookmarked", "取消收藏后又被删", "作者", "")

    _seed_series(db, 880, status="deleted", total_novels=1)
    _seed_novel(db, 881, series_id=880, status="deleted", text="章节")
    db.conn.execute("UPDATE series SET is_subscribed = 1 WHERE series_id = 880")
    db.conn.execute("UPDATE series SET is_subscribed = 1 WHERE series_id = 882")

    _seed_series(db, 882, status="deleted", total_novels=1)
    _seed_novel(db, 883, series_id=882, status="deleted", text="章节")
    db.add_pending_deletion("series", 882, "unfollowed_series", "取消追更", "作者", "")
    db.conn.commit()

    # 871/882 带 pending，目录本就不收；personal_hold 在读接口上也要如实为 False
    assert db.get_rescue_novel(871) is None or (
        db.get_rescue_novel(871) or {}
    ).get("personal_hold") is False
    novel870 = db.get_rescue_novel(870)
    assert novel870 is not None and novel870["personal_hold"] is True
    series880 = db.get_rescue_series(880)
    assert series880 is not None and series880["personal_hold"] is True
    series882 = db.get_rescue_series(882)
    assert series882 is None or series882.get("personal_hold") is False

    # 列表批查与单条查询口径一致
    db.rebuild_rescue_catalog()
    items = {
        (item["item_type"], item["item_id"]): item
        for item in db.list_rescues(page=1, page_size=50)["items"]
    }
    assert items[("novel", 870)]["personal_hold"] is True
    assert items[("series", 880)]["personal_hold"] is True
    assert ("novel", 871) not in items
    assert ("series", 882) not in items


def test_rebuild_catalog_classifies_complete_and_partial_series(db: Database) -> None:
    _seed_series(db, 300, status="deleted", total_novels=2)
    _seed_novel(db, 301, series_id=300, text="一")
    _seed_novel(db, 302, series_id=300, text="二")

    _seed_series(db, 310, status="deleted", total_novels=2)
    _seed_novel(db, 311, series_id=310, text="一")
    _seed_novel(db, 312, series_id=310, text="")

    _seed_series(db, 320, status="deleted", total_novels=0)
    _seed_novel(db, 321, series_id=320, text="一")

    _seed_series(db, 330, status="deleted", total_novels=1)
    _seed_novel(db, 331, series_id=330, text="")

    _seed_series(db, 340, status="normal", total_novels=1)
    _seed_novel(db, 341, series_id=340, text="一")
    db.set_rescue_override("series", 340, "include")

    _seed_series(db, 350, status="deleted", total_novels=1)
    _seed_novel(db, 351, series_id=350, text="一")
    db.set_rescue_override("series", 350, "exclude")

    db.rebuild_rescue_catalog()

    rows = db.conn.execute(
        "SELECT item_id, rescue_state FROM rescue_catalog "
        "WHERE item_type = 'series' ORDER BY item_id"
    ).fetchall()
    assert [(row[0], row[1]) for row in rows] == [
        (300, "success"),
        (310, "partial"),
        (320, "partial"),
        (340, "success"),
    ]


def test_rebuild_catalog_uses_parent_series_instead_of_duplicate_chapters(
    db: Database,
) -> None:
    _seed_series(db, 400, status="deleted", total_novels=2)
    _seed_novel(db, 401, series_id=400, status="deleted", text="一")
    _seed_novel(db, 402, series_id=400, status="restricted", text="二")

    db.rebuild_rescue_catalog()

    rows = db.conn.execute(
        "SELECT item_type, item_id FROM rescue_catalog ORDER BY item_type, item_id"
    ).fetchall()
    assert [(row[0], row[1]) for row in rows] == [("series", 400)]


def test_rebuild_catalog_classifies_novel_eligibility(db: Database) -> None:
    _seed_novel(db, 500, status="deleted", text="独立删除")
    _seed_novel(db, 501, status="restricted", text="独立限制")

    _seed_series(db, 510, status="normal", total_novels=1)
    _seed_novel(db, 511, series_id=510, status="deleted", text="系列单章")

    _seed_novel(db, 520, status="normal", text="人工纳入")
    db.set_rescue_override("novel", 520, "include")

    _seed_novel(db, 530, status="normal", text="普通小说")
    _seed_novel(db, 540, status="deleted", text="")
    _seed_novel(db, 550, status="deleted", text="人工排除")
    db.set_rescue_override("novel", 550, "exclude")

    db.rebuild_rescue_catalog()

    rows = db.conn.execute(
        "SELECT item_id, content_kind, rescue_state FROM rescue_catalog "
        "WHERE item_type = 'novel' ORDER BY item_id"
    ).fetchall()
    assert [(row[0], row[1], row[2]) for row in rows] == [
        (500, "standalone", "success"),
        (501, "standalone", "success"),
        (511, "series_chapter", "success"),
        (520, "standalone", "success"),
    ]


def test_rebuild_catalog_normalizes_all_sources_and_author_names(db: Database) -> None:
    db.conn.executemany(
        "INSERT INTO users (user_id, name, raw_json) VALUES (?, ?, '{}')",
        [(7, "关注作者"), (8, "备份作者")],
    )
    _seed_series(db, 600, status="deleted", total_novels=2)
    _seed_novel(db, 601, series_id=600, text="一")
    _seed_novel(db, 602, series_id=600, text="二")
    db.conn.execute("UPDATE series SET is_subscribed = 1 WHERE series_id = 600")

    for novel_id, source_type, source_key in [
        (601, "bookmark_public", "1"),
        (602, "bookmark_private", "2"),
        (601, "subscribed_series", "600"),
        (601, "following_user_scan", "7"),
        (602, "following_user_scan", "7"),
        (601, "user_backup", "8"),
        (602, "user_backup", "8"),
        (601, "mystery_feed", "mystery"),
        (602, "mystery_feed", "mystery"),
    ]:
        db.upsert_source(SourceRecord(novel_id, source_type, source_key))

    db.rebuild_rescue_catalog()

    sources = list_rescue_catalog_sources(db, "series", 600)
    assert [source["source_kind"] for source in sources] == [
        "bookmark",
        "subscribed_series",
        "following_user",
        "user_backup",
        "other",
    ]
    assert len(sources) == 5
    following = next(source for source in sources if source["source_kind"] == "following_user")
    assert following["source_key"] == "7"
    assert following["source_user_id"] == 7
    assert following["source_user_name"] == "关注作者"
    backup = next(source for source in sources if source["source_kind"] == "user_backup")
    assert backup["source_key"] == "8"
    assert backup["source_user_id"] == 8
    assert backup["source_user_name"] == "备份作者"


def test_rebuild_catalog_adds_subscribed_series_without_chapter_source(
    db: Database,
) -> None:
    _seed_series(db, 610, status="deleted", total_novels=1)
    _seed_novel(db, 611, series_id=610, text="正文")
    db.conn.execute("UPDATE series SET is_subscribed = 1 WHERE series_id = 610")
    db.conn.commit()

    db.rebuild_rescue_catalog()

    assert [
        source["source_kind"]
        for source in list_rescue_catalog_sources(db, "series", 610)
    ] == ["subscribed_series"]


def test_rebuild_catalog_updates_meta_and_avoids_text_raw(db: Database) -> None:
    _seed_novel(db, 700, status="deleted", text="正文")
    statements: list[str] = []
    db.conn.set_trace_callback(statements.append)
    try:
        result = db.rebuild_rescue_catalog()
    finally:
        db.conn.set_trace_callback(None)

    meta = db.get_rescue_catalog_meta()
    assert meta is not None
    assert meta["item_count"] == result["items"] == 1
    assert meta["duration_ms"] == result["duration_ms"]
    assert any("has_content" in statement for statement in statements)
    assert all("text_raw" not in statement.lower() for statement in statements)


def test_rescue_schema_and_override_crud(db: Database) -> None:
    tables = {
        str(row[0])
        for row in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {
        "rescue_overrides",
        "rescue_api_token",
        "rescue_catalog",
        "rescue_catalog_sources",
        "rescue_catalog_meta",
        "rescue_catalog_memberships",
    } <= tables
    indexes = {
        str(row[0])
        for row in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }
    assert {
        "idx_rescue_catalog_kind_state",
        "idx_rescue_catalog_checked",
        "idx_rescue_catalog_updated",
        "idx_rescue_catalog_sources_kind",
        "idx_rescue_catalog_memberships_series",
    } <= indexes
    assert db.conn.execute(
        "PRAGMA foreign_key_list(rescue_catalog_memberships)"
    ).fetchall() == []

    _seed_novel(db)
    assert db.get_rescue_override("novel", 1) is None
    saved = db.set_rescue_override("novel", 1, "include", "页面已失效")
    assert saved["action"] == "include"
    assert db.get_rescue_override("novel", 1)["note"] == "页面已失效"
    assert db.delete_rescue_override("novel", 1) is True
    assert db.get_rescue_override("novel", 1) is None


def test_rescue_membership_migration_backfills_existing_links_without_body_scan(
    db: Database,
) -> None:
    _seed_series(db, 800, status="deleted", total_novels=1)
    _seed_novel(db, 801, series_id=800, status="normal", text="kept body")
    db.conn.execute("DROP TABLE rescue_catalog_memberships")
    db.conn.commit()
    statements: list[str] = []
    db.conn.set_trace_callback(statements.append)
    try:
        db._migrate_rescue_tables()
    finally:
        db.conn.set_trace_callback(None)

    rows = db.conn.execute(
        "SELECT novel_id, series_id FROM rescue_catalog_memberships"
    ).fetchall()
    assert [tuple(row) for row in rows] == [(801, 800)]
    assert db.conn.execute(
        "SELECT text_raw FROM novel_texts WHERE novel_id = 801"
    ).fetchone()[0] == "kept body"
    assert all("novel_texts" not in statement.lower() for statement in statements)
    assert all("text_raw" not in statement.lower() for statement in statements)


@pytest.mark.parametrize(
    ("item_type", "action", "message"),
    [
        ("user", "include", "item_type"),
        ("novel", "restore", "action"),
    ],
)
def test_rescue_override_rejects_invalid_values(
    db: Database,
    item_type: str,
    action: str,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        db.set_rescue_override(item_type, 1, action)


def test_delete_novel_cleans_rescue_override(db: Database) -> None:
    _seed_novel(db)
    db.upsert_source(SourceRecord(1, "bookmark_public", "1"))
    db.set_rescue_override("novel", 1, "include")
    db.rebuild_rescue_catalog()

    db.delete_novel(1)

    assert db.get_rescue_override("novel", 1) is None
    assert get_rescue_catalog_item(db, "novel", 1) is None
    assert list_rescue_catalog_sources(db, "novel", 1) == []


def test_delete_novel_rebuilds_suppressed_parent_and_sources(db: Database) -> None:
    _seed_series(db, 20, status="deleted", total_novels=2)
    _seed_novel(db, novel_id=21, series_id=20, status="normal", text="one")
    _seed_novel(db, novel_id=22, series_id=20, status="normal", text="two")
    db.upsert_source(SourceRecord(21, "bookmark_public", "1"))
    db.upsert_source(SourceRecord(22, "following_user_scan", "2"))
    db.rebuild_rescue_catalog()
    before_meta = db.get_rescue_catalog_meta()
    assert {
        source["source_kind"]
        for source in list_rescue_catalog_sources(db, "series", 20)
    } == {"bookmark", "following_user"}

    db.delete_novel(21)

    parent = get_rescue_catalog_item(db, "series", 20)
    assert parent is not None
    assert parent["rescue_state"] == "partial"
    assert (parent["local_count"], parent["complete_count"]) == (1, 1)
    assert [
        source["source_kind"]
        for source in list_rescue_catalog_sources(db, "series", 20)
    ] == ["following_user"]
    assert db.get_rescue_catalog_meta() == before_meta
    assert db.conn.execute(
        "SELECT 1 FROM rescue_catalog_memberships WHERE novel_id = 21"
    ).fetchone() is None


def test_delete_series_cleans_rescue_override(db: Database) -> None:
    _seed_series(db)
    _seed_novel(db, novel_id=10, series_id=9, status="deleted", text="章节")
    db.upsert_source(SourceRecord(10, "bookmark_public", "1"))
    db.set_rescue_override("series", 9, "exclude")
    db.rebuild_rescue_catalog()

    chapter_ids = db.delete_series(9)

    assert chapter_ids == [10]
    assert db.get_rescue_override("series", 9) is None
    assert get_rescue_catalog_item(db, "series", 9) is None
    assert list_rescue_catalog_sources(db, "series", 9) == []
    assert db.conn.execute(
        "SELECT COUNT(*) FROM rescue_catalog WHERE series_id = 9"
    ).fetchone()[0] == 0
    assert db.conn.execute(
        "SELECT COUNT(*) FROM rescue_catalog_memberships WHERE series_id = 9"
    ).fetchone()[0] == 0
    chapter = db.conn.execute(
        """
        SELECT n.series_id, nt.text_raw
        FROM novels n
        JOIN novel_texts nt ON nt.novel_id = n.novel_id
        WHERE n.novel_id = 10
        """
    ).fetchone()
    assert tuple(chapter) == (None, "章节")

    db.refresh_rescue_item("novel", 10)

    restored = get_rescue_catalog_item(db, "novel", 10)
    assert restored is not None
    assert restored["content_kind"] == "standalone"
    assert [
        source["source_kind"]
        for source in list_rescue_catalog_sources(db, "novel", 10)
    ] == ["bookmark"]


def test_delete_series_preserves_historical_membership_until_chapter_refresh(
    db: Database,
) -> None:
    _seed_series(db, 30, status="normal", total_novels=1, title="series A")
    _seed_series(db, 40, status="deleted", total_novels=1, title="series B")
    _seed_novel(db, 31, series_id=40, status="deleted", text="kept body")
    db.upsert_source(SourceRecord(31, "bookmark_public", "1"))
    db.rebuild_rescue_catalog()
    assert get_rescue_catalog_item(db, "series", 40) is not None
    assert get_rescue_catalog_item(db, "novel", 31) is None
    assert db.conn.execute(
        "SELECT series_id FROM rescue_catalog_memberships WHERE novel_id = 31"
    ).fetchone()[0] == 40
    db.conn.execute("UPDATE novels SET series_id = 30 WHERE novel_id = 31")
    db.conn.commit()

    chapter_ids = db.delete_series(30)

    assert chapter_ids == [31]
    assert db.conn.execute(
        "SELECT series_id FROM rescue_catalog_memberships WHERE novel_id = 31"
    ).fetchone()[0] == 40
    chapter = db.conn.execute(
        """
        SELECT n.series_id, nt.text_raw
        FROM novels n
        JOIN novel_texts nt ON nt.novel_id = n.novel_id
        WHERE n.novel_id = 31
        """
    ).fetchone()
    assert tuple(chapter) == (None, "kept body")

    for novel_id in chapter_ids:
        db.refresh_rescue_item("novel", novel_id)

    assert get_rescue_catalog_item(db, "series", 40) is None
    restored = get_rescue_catalog_item(db, "novel", 31)
    assert restored is not None
    assert restored["content_kind"] == "standalone"
    assert [
        source["source_kind"]
        for source in list_rescue_catalog_sources(db, "novel", 31)
    ] == ["bookmark"]
    assert db.conn.execute(
        "SELECT 1 FROM rescue_catalog_memberships WHERE novel_id = 31"
    ).fetchone() is None


def _seed_multi_chapter_series(db: Database) -> list[int]:
    _seed_series(db, 90, status="deleted", total_novels=3, title="多章系列")
    for novel_id in (91, 92, 93):
        _seed_novel(db, novel_id, series_id=90, status="deleted", text=f"body {novel_id}")
        db.upsert_source(SourceRecord(novel_id, "bookmark_public", str(novel_id)))
    db.rebuild_rescue_catalog()
    return db.delete_series(90)


def _catalog_snapshot(db: Database) -> tuple:
    ids = sorted(_catalog_ids(db))
    sources = {
        key: [s["source_kind"] for s in list_rescue_catalog_sources(db, *key)]
        for key in ids
    }
    memberships = [
        tuple(row)
        for row in db.conn.execute(
            "SELECT novel_id, series_id FROM rescue_catalog_memberships ORDER BY novel_id, series_id"
        ).fetchall()
    ]
    return ids, sources, memberships


def test_refresh_rescue_scope_matches_per_chapter_refresh_and_expands_once(
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    per_chapter_ids = _seed_multi_chapter_series(db)
    assert sorted(per_chapter_ids) == [91, 92, 93]
    for novel_id in per_chapter_ids:
        db.refresh_rescue_item("novel", novel_id)
    expected = _catalog_snapshot(db)

    batch_db = Database(tmp_path / "batch.db")
    batch_db.init_schema()
    try:
        batch_ids = _seed_multi_chapter_series(batch_db)
        calls: list[int] = []
        original_expand = Database._expand_catalog_scope

        def counting_expand(self, series_ids, novel_ids):
            calls.append(1)
            return original_expand(self, series_ids, novel_ids)

        monkeypatch.setattr(Database, "_expand_catalog_scope", counting_expand)
        batch_db.refresh_rescue_scope(novel_ids=batch_ids)

        assert len(calls) == 1
        assert _catalog_snapshot(batch_db) == expected
    finally:
        batch_db.close()


def test_delete_series_returns_historical_membership_without_unbinding_current_series(
    db: Database,
) -> None:
    _seed_series(db, 30, status="normal", total_novels=1, title="当前系列")
    _seed_series(db, 40, status="deleted", total_novels=1, title="历史系列")
    _seed_novel(db, 31, series_id=40, status="deleted", text="历史正文")
    db.rebuild_rescue_catalog()
    db.conn.execute("UPDATE novels SET series_id = 30 WHERE novel_id = 31")
    db.conn.commit()

    chapter_ids = db.delete_series(40)

    assert chapter_ids == [31]
    assert db.conn.execute(
        "SELECT series_id FROM novels WHERE novel_id = 31"
    ).fetchone()[0] == 30


def test_delete_user_cleans_owned_novel_rescue_overrides(db: Database) -> None:
    _seed_novel(db, novel_id=14)
    db.set_rescue_override("novel", 14, "include")

    db.delete_user(2)

    assert db.get_rescue_override("novel", 14) is None


@pytest.mark.parametrize("status", ["deleted", "restricted"])
def test_unavailable_novel_with_body_is_rescue_success(
    db: Database,
    status: str,
) -> None:
    _seed_novel(db, 10, status=status, text="救援正文")

    item = db.get_rescue_novel(10)

    assert item is not None
    assert item["rescue_state"] == "success"
    assert item["eligibility_reason"] == "novel_unavailable"
    assert item["text_raw"] == "救援正文"
    assert item["tags"] == ["标签"]


@pytest.mark.parametrize("text", [None, "", "   \n"])
def test_unavailable_novel_without_body_is_hidden(
    db: Database,
    text: str | None,
) -> None:
    _seed_novel(db, 11, status="deleted", text=text)

    assert db.get_rescue_novel(11) is None


def test_novel_override_changes_availability_but_not_completeness(db: Database) -> None:
    _seed_novel(db, 12, status="normal", text="正文")
    assert db.get_rescue_novel(12) is None

    db.set_rescue_override("novel", 12, "include")
    assert db.get_rescue_novel(12)["rescue_state"] == "success"

    db.set_rescue_override("novel", 12, "exclude")
    assert db.get_rescue_novel(12) is None

    _seed_novel(db, 13, status="normal", text="")
    db.set_rescue_override("novel", 13, "include")
    assert db.get_rescue_novel(13) is None


def test_series_strict_success_requires_all_expected_bodies(db: Database) -> None:
    _seed_series(db, 20, status="deleted", total_novels=3)
    _seed_novel(db, 21, series_id=20, text="一")
    _seed_novel(db, 22, series_id=20, text="二")
    _seed_novel(db, 23, series_id=20, text="三")

    item = db.get_rescue_series(20)

    assert item is not None
    assert item["rescue_state"] == "success"
    assert item["expected_count"] == 3
    assert item["local_count"] == 3
    assert item["complete_count"] == 3


def test_catalog_history_does_not_replace_an_expected_chapter_or_take_latest(db: Database) -> None:
    from pixiv_novel_sync.sync.series_inventory import remember_order

    _seed_series(db, 20, status="deleted", total_novels=2)
    _seed_novel(db, 9, series_id=20, text="过去章节")
    _seed_novel(db, 10, series_id=20, text="当前章节")
    assert remember_order(db, 20, [10, 11], 2)
    db.rebuild_rescue_catalog()
    assert get_rescue_catalog_item(db, "series", 20)["rescue_state"] == "partial"
    assert db.get_rescue_series(20)["rescue_state"] == "partial"
    assert db.get_rescue_series_cards([20])[20]["latest_novel_id"] == 10
    chapters = db.list_rescue_series_chapters(20)["items"]
    assert [(chapter["novel_id"], chapter["historical"]) for chapter in chapters] == [(10, False), (9, True)]
    _seed_novel(db, 11, series_id=20, text="最新章节")
    db.refresh_rescue_item("novel", 11)
    assert get_rescue_catalog_item(db, "series", 20)["rescue_state"] == "success"
    assert db.get_rescue_series_cards([20])[20]["latest_novel_id"] == 11


@pytest.mark.parametrize("archived", [False, True])
def test_excluded_chapter_is_not_inherited_or_linked(db: Database, archived: bool) -> None:
    _seed_series(db, 20, status="normal" if archived else "deleted", total_novels=3)
    for chapter in (10, 11, 12):
        _seed_novel(db, chapter, series_id=20, status="normal")
    db.set_rescue_override("novel", 11, "exclude")
    assert db.get_rescue_novel(11, archived=archived) is None
    assert "novel:11" not in db.get_rescue_items_batch([11], [20])
    directory = db.list_rescue_series_chapters(20, archived=archived)
    assert directory["rescue_state"] == "partial" and directory["total"] == 2
    assert [record["novel_id"] for record in directory["items"]] == [10, 12]
    nav = db.get_rescue_novel_extras(10, 20, archived=archived)["series_nav"]
    assert nav["next"]["novel_id"] == 12 and nav["chapter_total"] == 2
    assert db.get_rescue_series_cards([20])[20]["chapter_count"] == 2


def test_new_bookmark_reclassifies_unlisted_chapter_of_pending_parent(db: Database) -> None:
    _seed_series(db, 20, status="deleted", total_novels=1)
    _seed_novel(db, 10, series_id=20, status="deleted")
    db.add_pending_deletion("series", 20, "unfollowed_series", "系列", "作者", "")
    db.rebuild_rescue_catalog()
    assert not _catalog_ids(db)
    db.upsert_source(SourceRecord(10, "bookmark_public", "1"))
    assert _catalog_ids(db) == {("novel", 10)}


def test_refresh_combines_source_queries_even_with_many_requested_ids(db: Database) -> None:
    import sqlite3

    for identity in range(1, 51):
        _seed_novel(db, identity, status="deleted")
        db.upsert_source(SourceRecord(identity, "bookmark_public", "1"))
    statements = []
    connection = db.conn
    if hasattr(connection, 'setlimit'):
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32)
    connection.set_trace_callback(statements.append)
    try:
        result = db.refresh_rescue_scope(novel_ids=list(range(1, 51)))
    finally:
        connection.set_trace_callback(None)
    assert result['sources'] == result['items'] == 50
    assert len([query for query in statements if 'JOIN sources s ON s.novel_id' in query]) == 1


def test_series_is_partial_when_total_unknown_or_any_local_body_missing(
    db: Database,
) -> None:
    _seed_series(db, 30, status="deleted", total_novels=0)
    _seed_novel(db, 31, series_id=30, text="一")
    assert db.get_rescue_series(30)["rescue_state"] == "partial"

    _seed_series(db, 40, status="deleted", total_novels=2)
    _seed_novel(db, 41, series_id=40, text="一")
    _seed_novel(db, 42, series_id=40, text="")
    item = db.get_rescue_series(40)
    assert item["rescue_state"] == "partial"
    assert item["local_count"] == 2
    assert item["complete_count"] == 1


def test_parent_series_allows_normal_chapter_and_exclude_blocks_it(db: Database) -> None:
    _seed_series(db, 50, status="deleted", total_novels=1)
    _seed_novel(db, 51, series_id=50, status="normal", text="章节")

    item = db.get_rescue_novel(51)
    assert item is not None
    assert item["eligibility_reason"] == "parent_series_unavailable"

    db.set_rescue_override("series", 50, "exclude")
    assert db.get_rescue_novel(51) is None


def test_rescue_list_deduplicates_series_chapters_and_filters(db: Database) -> None:
    _seed_series(db, 60, status="deleted", total_novels=1, title="目标系列")
    _seed_novel(db, 61, series_id=60, status="deleted", text="系列章节")
    _seed_novel(db, 62, status="restricted", text="单篇", title="目标单篇")
    db.rebuild_rescue_catalog()

    payload = db.list_rescues(page=1, page_size=10)
    identities = {(item["item_type"], item["item_id"]) for item in payload["items"]}
    assert identities == {("series", 60), ("novel", 62)}

    novels = db.list_rescues(
        page=1,
        page_size=10,
        item_type="novel",
        search="目标单篇",
    )
    assert [(item["item_type"], item["item_id"]) for item in novels["items"]] == [
        ("novel", 62)
    ]


def test_rescue_series_chapters_are_paginated_without_bodies(db: Database) -> None:
    _seed_series(db, 70, status="deleted", total_novels=2)
    _seed_novel(db, 71, series_id=70, text="第一章")
    _seed_novel(db, 72, series_id=70, text="第二章")

    payload = db.list_rescue_series_chapters(70, page=2, page_size=1)

    assert payload is not None
    assert payload["total"] == 2
    assert payload["items"][0]["novel_id"] == 72
    assert "text_raw" not in payload["items"][0]


def test_rescue_token_record_is_singleton(db: Database) -> None:
    assert db.get_rescue_token_record() is None

    first = db.save_rescue_token_record("hash-1", "rsq_one")
    second = db.save_rescue_token_record("hash-2", "rsq_two")

    assert first["token_hash"] == "hash-1"
    assert second["token_hash"] == "hash-2"
    assert db.conn.execute("SELECT COUNT(*) FROM rescue_api_token").fetchone()[0] == 1


def test_rescue_items_batch_matches_single_item_semantics(db: Database) -> None:
    """批量 lookup 与单条 get_rescue_novel/get_rescue_series 语义一致。"""
    _seed_series(db, 80, status="deleted", total_novels=1)
    _seed_novel(db, 81, series_id=80, text="章节正文", status="deleted")
    _seed_novel(db, 82, text="独立正文", status="deleted")
    _seed_novel(db, 83, text="正常小说", status="normal")  # 无救援状态
    db.conn.commit()

    single_novel = db.get_rescue_novel(81)
    single_standalone = db.get_rescue_novel(82)
    single_series = db.get_rescue_series(80)

    batch = db.get_rescue_items_batch([81, 82, 83, 999], [80, 998])

    # 有救援状态的都在；无状态（正常小说）/不存在的 ID 不在
    assert set(batch.keys()) == {"novel:81", "novel:82", "series:80"}
    # 字段与单条版一致（挑关键字段）
    assert batch["novel:81"]["rescue_state"] == single_novel["rescue_state"]
    assert batch["novel:81"]["personal_hold"] == single_novel["personal_hold"]
    assert batch["novel:82"]["rescue_state"] == single_standalone["rescue_state"]
    assert batch["series:80"]["rescue_state"] == single_series["rescue_state"]
    assert batch["series:80"]["personal_hold"] == single_series["personal_hold"]


def test_mixed_lookup_keeps_chapter_inheriting_requested_parent(db: Database) -> None:
    _seed_series(db, 80, status="deleted", total_novels=1)
    _seed_novel(db, 81, series_id=80, text="章节正文", status="normal")
    db.upsert_source(SourceRecord(81, "bookmark_public", "1"))
    db.conn.execute(
        "INSERT INTO pending_deletions(item_type, item_id, reason, status) "
        "VALUES ('novel', 81, 'removed_bookmark', 'pending')"
    )
    db.conn.commit()

    single = db.get_rescue_novel(81)
    batch = db.get_rescue_items_batch([81], [80])

    assert set(batch) == {"novel:81", "series:80"}
    assert batch["novel:81"] == {**single, "text_raw": ""}
    assert batch["novel:81"]["eligibility_reason"] == "parent_series_unavailable"
    assert batch["novel:81"]["pending_removal"] is True
    assert batch["novel:81"]["personal_hold"] is False


@pytest.mark.parametrize("size", [1, 20, 40])
def test_lookup_query_count_is_bounded_and_never_reads_bodies(db: Database, size: int) -> None:
    for index in range(size):
        _seed_series(db, 100 + index, status="deleted", total_novels=1)
        _seed_novel(db, 1000 + index, series_id=100 + index, status="normal")
    db.conn.execute(
        "INSERT INTO assets(novel_id, asset_type, remote_url, local_path, file_hash) "
        "VALUES (1000, 'cover', 'https://example.invalid/cover', 'cover.jpg', 'cover')"
    )
    db.conn.commit()
    statements: list[str] = []
    reads: list[tuple[str, str]] = []

    def record_read(action, table, column, _database, _trigger):
        import sqlite3
        if action == sqlite3.SQLITE_READ:
            reads.append((table, column))
        return sqlite3.SQLITE_OK

    db.conn.set_trace_callback(statements.append)
    db.conn.set_authorizer(record_read)
    try:
        items = db.get_rescue_items_batch(list(range(1000, 1000 + size)), [])
    finally:
        db.conn.set_trace_callback(None)
        db.conn.set_authorizer(None)

    assert len(items) == size
    assert items["novel:1000"]["has_cover"] is True
    assert all(not item["text_raw"] for item in items.values())
    assert ("novel_texts", "text_raw") not in reads
    assert len([sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]) <= 3
