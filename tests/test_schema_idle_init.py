from __future__ import annotations

from pathlib import Path

from pixiv_novel_sync.models import SourceRecord
from pixiv_novel_sync.storage_db import Database


def _traced(db: Database) -> list[str]:
    seen: list[str] = []
    db.conn.set_trace_callback(seen.append)
    return seen


def test_repeat_init_skips_full_foreign_key_check(tmp_path: Path) -> None:
    db = Database(tmp_path / "fresh.db")
    db.init_schema()
    seen = _traced(db)
    db.init_schema()
    db.close()

    assert not any("foreign_key_check" in sql for sql in seen)


def test_legacy_cooldown_migrates_once_and_repeated_sources_are_read_only(tmp_path):
    db = Database(tmp_path / 'legacy.db')
    db.init_schema()
    try:
        db.conn.execute("DELETE FROM sync_watermarks WHERE sync_type='migration' AND key='fetch_attempts_v1'")
        db.conn.execute("""INSERT INTO novels(novel_id,user_id,title,visible,restrict_value,x_restrict,
            text_length,total_bookmarks,total_views,tags_json,raw_json,meta_hash,fetch_fail_count,fetch_fail_until)
            VALUES(10,1,'书',1,'public',0,1,0,0,'[]','{}','h',3,datetime('now','+1 day'))""")
        db.init_schema()
        assert db.novel_in_fetch_cooldown(10)
        db.clear_novel_fetch_failures(10)
        db.init_schema()
        assert not db.novel_in_fetch_cooldown(10)
        db.record_novel_fetch_failure(999, 1, fail_streak=1)
        assert db.novel_in_fetch_cooldown(999)
        source = SourceRecord(10, 'user_backup', '1')
        db.upsert_source(source)
        statements = _traced(db)
        db.upsert_source(source)
        assert len(statements) == 1 and statements[0].startswith('SELECT 1 FROM sources')
        assert db.conn.execute("SELECT CASEFOLD('Straße')").fetchone()[0] == 'strasse'
        db.record_novel_fetch_failure(10, 1, fail_streak=1)
        db.delete_novel(10)
        assert not db.novel_in_fetch_cooldown(10)
        assert db.novel_in_fetch_cooldown(999)
    finally:
        db.close()


def test_repeat_init_skips_source_url_and_membership_writes(tmp_path: Path) -> None:
    db = Database(tmp_path / "filled.db")
    db.init_schema()
    db.conn.execute(
        "INSERT INTO users (user_id, name, raw_json) VALUES (1, '作者', '{}')"
    )
    db.conn.execute(
        """
        INSERT INTO novels (
            novel_id, title, user_id, visible, restrict_value, x_restrict,
            text_length, total_bookmarks, total_views, tags_json, raw_json,
            meta_hash, source_url
        ) VALUES (10, '一篇', 1, 1, 'public', 0, 100, 0, 0, '[]', '{}', 'h', ?)
        """,
        ("https://www.pixiv.net/novel/show.php?id=10",),
    )
    db.conn.execute(
        """
        INSERT INTO series (series_id, title, user_id, source_url)
        VALUES (3, '系列', 1, ?)
        """,
        ("https://www.pixiv.net/novel/series/3",),
    )
    db._commit_if_needed()

    seen = _traced(db)
    db.init_schema()
    db.close()

    joined = "\n".join(seen)
    assert "UPDATE novels SET source_url" not in joined
    assert "UPDATE series SET source_url" not in joined
    assert "INSERT OR IGNORE INTO rescue_catalog_memberships" not in joined
    assert "UPDATE users SET status" not in joined
