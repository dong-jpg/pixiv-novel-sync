"""Remember complete observed chapter order without deleting private archive chapters."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from ..models import SourceRecord


KNOWN_DELETED_SERIES_RECHECK_DAYS = 7


def migrate_inventory(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS series_inventory (
        series_id INTEGER PRIMARY KEY REFERENCES series(series_id) ON DELETE CASCADE,
        novel_ids_json TEXT NOT NULL, observed_at TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1)"""
    )


def observed_order(conn, series_id):
    row = conn.execute(
        "SELECT novel_ids_json FROM series_inventory WHERE series_id=?", (series_id,)
    ).fetchone()
    return json.loads(row[0]) if row else []


def remember_order(db, series_id, ids, expected):
    if (
        not ids
        or len(ids) != expected
        or len(ids) != len(set(ids))
        or len(ids) > 10000
        or any(type(value) is not int or value <= 0 for value in ids)
    ):
        return False
    with db.transaction() as conn:
        old = observed_order(conn, series_id)
        if old != ids:
            from ..storage.work_analysis.schema import invalidate_sql

            runs = conn.execute(
                "SELECT run_id FROM work_analysis_runs WHERE source_kind='series' "
                "AND source_id=? AND deleted_at IS NULL AND invalidated_at IS NULL",
                (series_id,),
            ).fetchall()
            for run in runs:
                previous_ids = [
                    row[0]
                    for row in conn.execute(
                        "SELECT novel_id FROM work_analysis_sources WHERE run_id=? ORDER BY position",
                        (run[0],),
                    )
                ]
                if previous_ids != ids:
                    conn.execute(invalidate_sql("SELECT ?"), (run[0],))
        conn.execute(
            "INSERT INTO series_inventory(series_id,novel_ids_json,observed_at) VALUES(?,?,?) "
            "ON CONFLICT(series_id) DO UPDATE SET novel_ids_json=excluded.novel_ids_json,"
            "observed_at=excluded.observed_at,revision=series_inventory.revision+(series_inventory.novel_ids_json!=excluded.novel_ids_json)",
            (series_id, json.dumps(ids), datetime.now(timezone.utc).isoformat()),
        )
        if old != ids:
            conn.execute("UPDATE library_analysis_clock SET revision=revision+1 WHERE id=1")
            conn.execute(
                "INSERT INTO library_analysis_sources(source_kind,source_id,revision) "
                "SELECT 'series',?,revision FROM library_analysis_clock WHERE id=1 "
                "ON CONFLICT(source_kind,source_id) DO UPDATE SET revision=excluded.revision",
                (series_id,),
            )
    return True


def needs_refresh(db, novel_id, days):
    if days <= 0:
        return False
    row = db.conn.execute(
        "SELECT coalesce(a.checked_at,t.fetched_at) FROM novel_texts t "
        "LEFT JOIN archive_refreshes a USING(novel_id) WHERE t.novel_id=?",
        (novel_id,),
    ).fetchone()
    if not row:
        return False
    try:
        checked = datetime.fromisoformat(row[0].replace("Z", "+00:00"))
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
        return checked < datetime.now(timezone.utc) - timedelta(days=days)
    except (ValueError, TypeError, AttributeError):
        return True


def pending_series_retries(db):
    return {int(row[0]) for row in db.conn.execute(
        "SELECT key FROM sync_watermarks WHERE sync_type='series_content_retry' "
        "AND julianday(json_extract(value_json,'$.retry_at'))>julianday('now')")}


def recently_deleted_series(db, days):
    return {int(row[0]) for row in db.conn.execute(
        "SELECT series_id FROM series WHERE status IN ('deleted','suspended') "
        "AND julianday(coalesce(last_confirmed_at,last_checked_at)) >= julianday('now') - ?",
        (days,),
    )}


def chapter_facts(db, series_id, chapter_ids):
    if not chapter_ids:
        return {}
    rows = db.conn.execute(
        """SELECT n.novel_id, n.series_id,
                  julianday('now') - julianday(coalesce(a.checked_at, t.fetched_at)) AS age_days,
                  EXISTS (SELECT 1 FROM sources s WHERE s.novel_id=n.novel_id
                          AND s.source_type='subscribed_series' AND s.source_key=?) AS linked,
                  coalesce(julianday(r.updated_at) > julianday('now','-1 day') AND
                           json_extract(r.value_json,'$.series_id')=?, 0) AS deferred
           FROM json_each(?) ids JOIN novels n ON n.novel_id=ids.value
           LEFT JOIN novel_texts t ON t.novel_id=n.novel_id AND t.has_content=1
           LEFT JOIN archive_refreshes a ON a.novel_id=n.novel_id
           LEFT JOIN sync_watermarks r ON r.sync_type='series_membership_retry'
               AND r.key=CAST(n.novel_id AS TEXT)""",
        (str(series_id), series_id, json.dumps(chapter_ids)),
    )
    return {row["novel_id"]: row for row in rows}


def register_chapter_sources(db, series_id, facts):
    missing = [identity for identity, row in facts.items() if not row["linked"]]
    if missing:
        with db.transaction():
            for identity in missing:
                db.upsert_source(SourceRecord(identity, "subscribed_series", str(series_id)))
    return len(missing)


def defer_series_content(db, novel_id):
    db.update_watermark('series_content_retry', {
        'retry_at': (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
    }, str(novel_id))
