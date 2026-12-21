#!/usr/bin/env python3
"""Summarize scheduled-task outcomes from one existing SQLite book database."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
from typing import Any

from pixiv_novel_sync.jobs.registry import SCHEDULER_TASK_TYPE_ALIASES, TASKS


STATUSES = ("succeeded", "partial", "failed", "cancelled", "skipped", "running", "other")
METRIC_KEYS = (
    "novels_created", "novels_updated", "novels", "series_synced", "series_processed",
    "deleted_deferred", "series_page_requests", "series_inventory_verified",
    "series_inventory_reused", "feed_pages", "feed_history_pages", "feed_pending",
    "feed_backlog", "feed_anchor_resets", "history_enumerated", "history_verified",
    "history_complete", "history_missing_bodies", "users_total", "authors_verified_30d",
    "authors_complete_at_last_scan", "pages_read", "expired_items", "backlog", "searched",
    "saved", "network_requests", "series_cache_hits", "budget_exhausted", "failed",
    "failed_users", "failed_assets", "truncated", "suspicious_missing_streak",
    "unconfirmed_missing", "keyword_clean_ms", "keyword_clean_count", "checked_count",
    "total_checked", "new_pending", "cleaned", "authors_enumerated_30d", "resumed_users",
    "authors_with_more_pages", "series_detail_errors", "series_status_remaining",
    "deleted_recheck_deferred", "confirmed_missing", "series_remaining", "texts_updated",
    "processed_this_run", "remaining", "search_ms", "series_ms", "score_ms", "publish_ms",
    "users", "following_users_scanned", "public_users", "private_users", "users_remaining",
    "total_users", "total_novels", "total_series", "batch_size", "following_snapshot_used", "feed_resumed",
    "analyzed_total", "done", "scope_changed", "metadata_updated", "assets_downloaded", "assets_repaired",
    "authors_ever_enumerated", "skipped_archived", "full_refresh_users", "unavailable_count", "body_rechecks",
    "series_total", "series_deleted", "oldest_body_check_days", "deferred_unavailable", "truncated_series",
    "series_pages_pending", "series_membership_pending", "series_membership_repairs", "failed_cooldown",
    "incremental_stop", "incomplete", "rotation_pending", "skipped", "auto_confirmed", "cleaned_up",
    "content_unavailable",
)
DETECTION_KEYS = (
    "total_checked", "new_pending", "cleaned", "skipped_deleted", "skipped_bookmarked", "skipped_known_deleted",
    "skipped_no_remote", "failed", "incomplete", "truncated",
)
BACKLOG_KEYS = (
    "backlog", "feed_backlog", "feed_pending", "users_remaining", "remaining", "series_remaining",
    "series_status_remaining", "series_pages_pending", "series_membership_pending", "authors_with_more_pages",
    "history_missing_bodies",
)
LABELS = {
    "skipped_reason": {"recommendation_backlog", "no_search_queries"},
    "keyword_clean_status": {"no_input", "unchanged", "cached", "disabled", "backoff", "succeeded", "failed"},
    "aborted_reason": {
        "auth_failed", "rate_limited", "search_errors", "suspicious_missing_streak", "fetch_failed",
        "following_snapshot_unavailable", "series_detail_unavailable", "series_page_unavailable",
        "invalid_series_page", "watchlist_unavailable", "novel_sync_errors", "novel_fetch_cooldown",
        "history_content_unavailable", "user_backup_errors", "user_backup_incomplete", "upstream_error_page",
        "novel_backup_errors", "detail_unavailable", "budget_exhausted", "archive_scope_error",
        "invalid_bookmark_page", "remote_watchlist_empty", "following_feed_unavailable",
        "invalid_feed_page", "invalid_feed_cursor",
    },
}


def _database(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def _metrics(value: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    result = {}
    for key in keys:
        metric = value.get(key)
        if isinstance(metric, int) or (isinstance(metric, float) and math.isfinite(metric)):
            result[key] = metric
    return result


def _stats(raw: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(raw) if raw else None
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    nested = value.get("stats")
    if isinstance(nested, dict):
        value = {**nested, **value}
    result = _metrics(value, METRIC_KEYS)
    for part in ("bookmark", "series"):
        section = value.get(part)
        if isinstance(section, dict):
            counters = _metrics(section, DETECTION_KEYS)
            if counters:
                result[part] = counters
    for key, allowed in LABELS.items():
        label = value.get(key)
        if isinstance(label, str) and label:
            result[key] = label if label in allowed else "other"
    return result


def summarize(path: Path, days: int, now: datetime | None = None) -> dict[str, Any]:
    if type(days) is not int or not 1 <= days <= 90:
        raise ValueError("天数必须在 1 到 90 之间")
    end = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    cutoff = (end - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    until = end.strftime("%Y-%m-%d %H:%M:%S")
    jobs = {
        task.key: {
            "task": task.key, "name": task.label, "runs": 0,
            "status_counts": dict.fromkeys(STATUSES, 0), "runs_without_action": 0,
            "runs_with_backlog": 0, "runs_with_rotation_pending": 0,
            "duration_seconds": {"total": 0.0, "average": None, "last": None},
            "duration_samples": 0, "last_started_at": None, "last_stats": None,
            "last_stats_parseable": None, "invalid_stats": 0,
        }
        for task in TASKS if task.scheduler_name
    }
    with closing(_database(path)) as database:
        for row in database.execute(
            "SELECT task_type,status,datetime(started_at) AS start_utc,duration_seconds,stats_json FROM task_logs "
            "WHERE is_auto_sync=1 AND started_at>=? AND datetime(started_at) BETWEEN ? AND ? "
            "ORDER BY started_at,id",
            (cutoff, cutoff, until),
        ):
            key = SCHEDULER_TASK_TYPE_ALIASES.get(row["task_type"], row["task_type"])
            if key not in jobs:
                continue
            job = jobs[key]
            stats = _stats(row["stats_json"])
            status = row["status"] if row["status"] in STATUSES else "other"
            job["runs"] += 1
            job["status_counts"][status] += 1
            job["last_started_at"] = row["start_utc"]
            job["last_stats"] = stats
            job["last_stats_parseable"] = stats is not None
            if stats is None and row["stats_json"] is not None:
                job["invalid_stats"] += 1
            if status == "skipped" or (status == "succeeded" and (stats or {}).get("skipped_reason") in LABELS["skipped_reason"]):
                job["runs_without_action"] += 1
            if stats:
                if stats.get("skipped_reason") == "recommendation_backlog" or any(
                    stats.get(metric, 0) > 0 for metric in BACKLOG_KEYS
                ):
                    job["runs_with_backlog"] += 1
                if stats.get("rotation_pending", 0) > 0:
                    job["runs_with_rotation_pending"] += 1
            duration = row["duration_seconds"]
            elapsed = job["duration_seconds"]
            elapsed["last"] = None
            if isinstance(duration, (int, float)) and math.isfinite(duration) and duration >= 0:
                elapsed["total"] += duration
                elapsed["last"] = round(duration, 2)
                job["duration_samples"] += 1
    for job in jobs.values():
        elapsed = job["duration_seconds"]
        if job["duration_samples"]:
            elapsed["average"] = round(elapsed["total"] / job["duration_samples"], 2)
        elapsed["total"] = round(elapsed["total"], 2)
    return {"window_days": days, "since": cutoff, "until": until, "timezone": "UTC",
            "task_count": len(jobs), "tasks": list(jobs.values())}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path, help="已有书库数据库路径，只读打开")
    parser.add_argument("--days", type=int, default=14, help="统计近几天，默认 14，范围 1–90")
    args = parser.parse_args()
    try:
        summary = summarize(args.database, args.days)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(2, f"统计已停止。请确认书库存在、可读且结构受支持（{type(error).__name__}）。\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
