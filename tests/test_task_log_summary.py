from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("summarize_task_logs", ROOT / "scripts" / "summarize_task_logs.py")
SUMMARY = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = SUMMARY
SPEC.loader.exec_module(SUMMARY)


@pytest.fixture
def logs(tmp_path):
    path = tmp_path / "synthetic.db"
    with sqlite3.connect(path) as connection:
        connection.execute("""CREATE TABLE task_logs (
            id INTEGER PRIMARY KEY, task_type TEXT, status TEXT, started_at TEXT, duration_seconds REAL,
            stats_json TEXT, is_auto_sync INTEGER)""")
        connection.executemany("INSERT INTO task_logs VALUES (?,?,?,?,?,?,?)", [
            (1,"bookmark", "succeeded", "2026-12-16 01:00:00", 10, '{"novels_created":3,"secret":"body"}', 1),
            (2,"bookmark", "partial", "2026-12-16 02:00:00", 20, '{"feed_history_pages":2,"failed":1}', 1),
            (3,"recommendation_run", "succeeded", "2026-12-16 03:00:00", 4, "{bad", 1),
            (4,"bookmark", "failed", "2026-12-16 04:00:00", 1, '{"novels_created":100}', 0),
            (5,"keyword_clean", "succeeded", "2026-12-16 05:00:00", 1, "[]", 1),
            (6,"recommendation_run", "succeeded", "2026-12-16 06:00:00", 0,
             '{"skipped_reason":"recommendation_backlog"}', 1),
            (7,"novel_status", "succeeded", "2026-12-16 07:00:00", 1, "{bad", 1),
        ])
    return path


def test_summary_covers_registered_tasks_and_uses_only_auto_runs(logs):
    summary = SUMMARY.summarize(logs, 14, now=datetime(2026, 12, 17, tzinfo=timezone.utc))
    assert summary["task_count"] == 11 and summary["window_days"] == 14
    jobs = {task["task"]: task for task in summary["tasks"]}
    bookmarks = jobs["bookmark"]
    assert bookmarks["runs"] == 2 and bookmarks["status_counts"]["partial"] == 1
    assert bookmarks["duration_seconds"] == {"total": 30.0, "average": 15.0, "last": 20.0}
    assert bookmarks["last_stats"] == {"feed_history_pages": 2, "failed": 1}
    assert jobs["recommendation_run"]["last_stats_parseable"] is True
    assert jobs["recommendation_run"]["last_stats"] == {"skipped_reason": "recommendation_backlog"}
    assert jobs["recommendation_run"]["runs_without_action"] == 1
    assert jobs["recommendation_run"]["runs_with_backlog"] == 1
    assert jobs["novel_status"]["last_stats_parseable"] is False
    assert jobs["novel_status"]["last_stats"] is None
    assert jobs["following_novels"]["runs"] == 0
    assert jobs["following_novels"]["last_started_at"] is None
    assert "secret" not in str(summary) and "keyword_clean" not in str(summary)


def test_summary_normalizes_task_keys_and_does_not_count_cached_substeps_as_skips(logs):
    with sqlite3.connect(logs) as connection:
        connection.executemany("INSERT INTO task_logs VALUES (?,?,?,?,?,?,?)", [
            (8, "bookmarks", "failed", "2026-12-16 02:00:00", 0, None, 1),
            (9, "following_list", "cancelled", "2026-12-16 02:00:00", 7, None, 1),
            (10, "preference_analyze", "succeeded", "2026-12-16 04:00:00", 2,
             '{"processed_this_run":7,"stats":{"keyword_clean_status":"cached"}}', 1),
            (11, "recommendation_run", "succeeded", "2026-12-16 08:00:00", 1,
             '{"stats":{"skipped_reason":"no_search_queries","saved":0},"saved":1}', 1),
        ])
    summary = SUMMARY.summarize(logs, 14, now=datetime(2026, 12, 17, tzinfo=timezone.utc))
    jobs = {task["task"]: task for task in summary["tasks"]}
    assert jobs["bookmark"]["runs"] == 3
    assert jobs["bookmark"]["status_counts"]["failed"] == 1
    assert jobs["bookmark"]["duration_seconds"]["last"] == 0
    assert jobs["following_users"]["status_counts"]["cancelled"] == 1
    assert jobs["preference_analyze"]["runs_without_action"] == 0
    assert jobs["preference_analyze"]["last_stats"] == {"processed_this_run": 7, "keyword_clean_status": "cached"}
    assert jobs["recommendation_run"]["runs_without_action"] == 2
    assert jobs["recommendation_run"]["invalid_stats"] == 1
    assert jobs["recommendation_run"]["last_stats"]["saved"] == 1


def test_summary_retains_only_known_numeric_task_metrics(logs):
    expected = {
        "following_users": {"users": 8, "following_users_scanned": 8, "public_users": 7, "private_users": 1},
        "following_novels": {"aborted_reason": "invalid_feed_cursor", "feed_history_pages": 0},
        "preference_analyze": {"processed_this_run": 1, "analyzed_total": 6, "done": False,
                               "scope_changed": True, "remaining": 3},
        "subscribed_series": {"series_total": 16, "series_deleted": 1, "body_rechecks": 3,
                              "oldest_body_check_days": 12.5, "deferred_unavailable": 2},
        "user_backup": {"authors_ever_enumerated": 14, "skipped_archived": 7, "history_missing_bodies": 2},
        "bookmark": {"metadata_updated": 3, "assets_downloaded": 2, "incremental_stop": True,
                     "skipped": 12, "content_unavailable": 1},
        "user_status": {"total_users": 5, "checked_count": 5},
        "novel_status": {"total_novels": 9, "batch_size": 10},
        "series_status": {"total_series": 8, "series_status_remaining": 2},
    }
    with sqlite3.connect(logs) as connection:
        for task, metrics in expected.items():
            raw = json.dumps({**metrics, "user_id": 123, "users_remaining": "private", "failed": float("inf")})
            connection.execute("INSERT INTO task_logs VALUES (NULL, ?, 'succeeded', '2026-12-16 08:00:00', 2, ?, 1)",
                               (task, raw))
    summary = SUMMARY.summarize(logs, 1, now=datetime(2026, 12, 17, tzinfo=timezone.utc))
    jobs = {job["task"]: job for job in summary["tasks"]}
    for task, metrics in expected.items():
        assert jobs[task]["last_stats"] == metrics
        assert jobs[task]["runs_without_action"] == 0
        assert jobs[task]["runs_with_backlog"] == int(task in {"preference_analyze", "user_backup", "series_status"})


def test_summary_filters_detection_parts_separately_without_double_counting(logs):
    raw = json.dumps({
        "new_pending": 3, "cleaned_up": 5,
        "bookmark": {"total_checked": 7, "new_pending": 2, "cleaned": 1, "skipped_deleted": 3, "novel_id": 123},
        "series": {"total_checked": 4, "new_pending": 1, "cleaned": "private", "skipped_no_remote": 0,
                   "failed": float("nan"), "stats": {"saved": 32}, "backlog": 5},
    })
    with sqlite3.connect(logs) as connection:
        connection.execute("INSERT INTO task_logs VALUES (NULL, 'pending_deletion_detection', 'succeeded', "
                           "'2026-12-16 08:00:00', 2, ?, 1)", (raw,))
    summary = SUMMARY.summarize(logs, 1, now=datetime(2026, 12, 17, tzinfo=timezone.utc))
    job = next(task for task in summary["tasks"] if task["task"] == "pending_deletion_detection")
    assert job["last_stats"] == {
        "new_pending": 3, "cleaned_up": 5,
        "bookmark": {"total_checked": 7, "new_pending": 2, "cleaned": 1, "skipped_deleted": 3},
        "series": {"total_checked": 4, "new_pending": 1, "skipped_no_remote": 0},
    }
    assert job["runs_with_backlog"] == 0


def test_summary_counts_backlog_and_pending_rotation_independently_once_per_auto_run(logs):
    with sqlite3.connect(logs) as connection:
        connection.executemany("INSERT INTO task_logs VALUES (NULL, 'following_novels', ?, '2026-12-16 08:00:00', "
                               "2, ?, ?)", [
            ("succeeded", '{"rotation_pending":true,"feed_pending":1}', 0),
            ("succeeded", '{"rotation_pending":false,"feed_pending":0,"feed_backlog":false}', 1),
            ("partial", '{"feed_pending":3,"feed_backlog":true}', 1),
            ("succeeded", '{"rotation_pending":"private","feed_pending":-1}', 1),
            ("succeeded", '{"rotation_pending":true}', 1),
            ("succeeded", '{"stats":{"feed_backlog":true,"incomplete":true,"rotation_pending":true}}', 1),
        ])
    summary = SUMMARY.summarize(logs, 1, now=datetime(2026, 12, 17, tzinfo=timezone.utc))
    job = next(task for task in summary["tasks"] if task["task"] == "following_novels")
    assert job["runs"] == 5 and job["status_counts"]["succeeded"] == 4
    assert job["runs_with_backlog"] == 2
    assert job["runs_with_rotation_pending"] == 2
    assert job["runs_without_action"] == 0
    assert job["last_stats"] == {"feed_backlog": True, "incomplete": True, "rotation_pending": True}


def test_summary_excludes_future_and_old_records_and_never_echoes_unknown_labels(logs):
    with sqlite3.connect(logs) as connection:
        connection.executemany("INSERT INTO task_logs VALUES (?,?,?,?,?,?,?)", [
            (8, "user_backup", "succeeded", "2026-12-15 23:59:59", 2, None, 1),
            (9, "user_backup", "skipped", "2026-12-16 00:00:00", -1, None, 1),
            (10, "user_backup", "private-status", "2026-12-17 00:00:00", "private-duration",
             '{"aborted_reason":"private-message","backlog":NaN,"skipped_reason":[],"user_id":123}', 1),
            (11, "user_backup", "running", "2026-12-17 00:00:01", None, None, 1),
        ])
    before = logs.read_bytes()
    summary = SUMMARY.summarize(logs, 1, now=datetime(2026, 12, 17, 8, tzinfo=timezone(timedelta(hours=8))))
    job = next(task for task in summary["tasks"] if task["task"] == "user_backup")
    assert job["runs"] == 2 and job["runs_without_action"] == 1
    assert job["status_counts"]["other"] == 1 and job["duration_samples"] == 0
    assert job["last_stats"] == {"aborted_reason": "other"}
    assert "private-" not in json.dumps(summary, allow_nan=False)
    assert logs.read_bytes() == before


def test_summary_opens_database_read_only_and_query_only(logs):
    connection = SUMMARY._database(logs)
    try:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM task_logs")
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE forbidden(value)")
    finally:
        connection.close()


@pytest.mark.parametrize("days", [0, -1, 91, True, 1.5, "2"])
def test_summary_rejects_invalid_window(logs, days):
    with pytest.raises(ValueError, match="天数"):
        SUMMARY.summarize(logs, days)


def test_summary_fails_without_existing_database_and_cli_discloses_no_path(tmp_path, capsys, monkeypatch):
    with pytest.raises(FileNotFoundError):
        SUMMARY.summarize(tmp_path / "missing.db", 14)
    (tmp_path / "invalid.db").write_text("plain synthetic fixture", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["summarize_task_logs", str(tmp_path / "invalid.db")])
    with pytest.raises(SystemExit) as exit_code:
        SUMMARY.main()
    assert exit_code.value.code == 2
    assert str(tmp_path) not in capsys.readouterr().err
