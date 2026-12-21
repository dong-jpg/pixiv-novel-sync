from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import Any

from ..models import UserRecord
from ..rate_limiter import RateLimiter
from ..storage_files import FileStorage
from .archive_page import load_archive_page
from .pages import field
from .series_inventory import (
    KNOWN_DELETED_SERIES_RECHECK_DAYS,
    chapter_facts, defer_series_content, pending_series_retries,
    recently_deleted_series, register_chapter_sources,
)
from .series_pages import SeriesPages, series_chapter_count
from .utils import response_is_auth_failed, response_is_rate_limited

logger = logging.getLogger(__name__)
BODY_RECHECK_LIMIT = 10
MAX_CONSECUTIVE_DETAIL_FAILURES = 5


def _increment(stats, key, amount=1):
    stats[key] = stats.get(key, 0) + amount


def _failure_reason(response):
    if response_is_auth_failed(response):
        return "auth_failed"
    if response_is_rate_limited(response):
        return "rate_limited"
    return None


def _series_list(service, progress, stats):
    observed = service._read_watchlist(progress)
    if observed is not None:
        cleaned = service.db.cleanup_stale_pending({int(item["series_id"]) for item in observed}, "series")
        if cleaned:
            stats["cleaned"] = cleaned
        return observed
    if service.settings.pixiv.web_cookie:
        stats["watchlist_unavailable"] = True
    return [
        {"series_id": str(row[0]), "cover_url": row[1] or ""}
        for row in service.db.conn.execute(
            "SELECT series_id,cover_url FROM series WHERE is_subscribed=1 ORDER BY last_seen_at DESC"
        )
    ]


def _save_details(db, series_id, data, cover, *, fresh, expected):
    detail = field(data, "novel_series_detail")
    user = field(detail, "user")
    author = int(field(user, "id", 0) or 0)
    first = field(data, "novel_series_first_novel")
    head = field(data, "novels") or []
    if not first and not cover and isinstance(head, (list, tuple)) and head:
        first = head[0]
    if first:
        cover = field(first, "url") or field(field(first, "image_urls"), "large") or cover
    with db.transaction():
        db.upsert_subscribed_series(
            series_id=series_id, title=field(detail, "title") or "", description=field(detail, "caption") or "",
            user_id=author, cover_url=cover, total_novels=expected,
        )
        if fresh:
            db.upsert_series_status(series_id, "normal")
        if author:
            db.upsert_user(UserRecord(user_id=author, name=field(user, "name") or "unknown",
                                      account=field(user, "account"), raw_json="{}"))


class _ChapterSync:
    def __init__(self, service, progress, stats):
        self.service = service
        self.progress = progress
        self.stats = stats
        self.options = service.settings.sync
        self.deferred = pending_series_retries(service.db)
        self.limiter = RateLimiter(default_delay=self.options.delay_seconds_between_chapters)
        self.rechecks = {}
        self.changed_series = set()

    def _fetch(self, series_id, novel_id):
        self.service._check_cancel(self.progress)
        if self.progress:
            self.progress("phase", {"phase": f"同步系列 {series_id} 的章节 {novel_id}"})
        self.limiter.wait(stop_requested=lambda: self.service._check_cancel(self.progress))
        counters = self.service._sync_novel(
            SimpleNamespace(id=novel_id), None, self.options.download_assets,
            self.options.write_markdown, self.options.write_raw_text,
            source_type="subscribed_series", source_key=str(series_id),
        )
        if counters.get("novels"):
            self.changed_series.add(series_id)
        for key in ("novels", "novels_created", "metadata_updated", "texts_updated", "assets_downloaded",
                    "failed_assets", "assets_repaired", "failed", "content_unavailable"):
            if counters.get(key):
                _increment(self.stats, key, counters[key])
        if counters.get("failed"):
            self.stats["incomplete"] = True
            self.stats.setdefault("aborted_reason", "novel_sync_errors")
        if counters.get("content_unavailable"):
            defer_series_content(self.service.db, novel_id)
            self.deferred.add(novel_id)
        return counters

    def _archived(self, archive, novel_id):
        if archive is None:
            return self.service._archive_complete_on_disk(novel_id, self.options.download_assets)
        return self.service._page_item_complete(
            archive[0].get(novel_id), archive[1].get(novel_id, ()), self.options.download_assets,
            self.options.write_markdown, self.options.write_raw_text,
        )

    def sync(self, series_id, chapter_ids, complete, *, reuse=False):
        db = self.service.db
        facts = chapter_facts(db, series_id, chapter_ids)
        archive = load_archive_page(db, facts) if facts and isinstance(self.service.storage, FileStorage) else None
        if reuse:
            for novel_id in chapter_ids:
                self.service._check_cancel(self.progress)
                row = facts.get(novel_id)
                if (not row or row['series_id'] != series_id or novel_id in self.deferred
                        or not self._archived(archive, novel_id)):
                    return False
        if complete and register_chapter_sources(db, series_id, facts):
            self.stats["catalog_changed"] = True
        days = getattr(self.options, "archive_rescan_days", 7)
        for novel_id in chapter_ids:
            self.service._check_cancel(self.progress)
            row = facts.get(novel_id)
            mismatch = complete and row is not None and row["series_id"] != series_id
            if novel_id in self.deferred:
                _increment(self.stats, "deferred_unavailable")
                continue
            archived = reuse or self._archived(archive if row is not None else None, novel_id)
            if archived and not mismatch:
                _increment(self.stats, "skipped")
                if days > 0 and row is not None and (row["age_days"] is None or row["age_days"] >= days):
                    self.rechecks[novel_id] = (row["age_days"] if row["age_days"] is not None else float("inf"), series_id)
                continue
            if mismatch and archived and row["deferred"]:
                _increment(self.stats, "series_membership_pending")
                continue
            if self.service._novel_in_fetch_cooldown(novel_id):
                _increment(self.stats, "failed_cooldown")
                self.stats["incomplete"] = True
                self.stats.setdefault("aborted_reason", "novel_fetch_cooldown")
                continue
            counters = self._fetch(series_id, novel_id)
            if mismatch and not counters.get("failed") and not counters.get("content_unavailable"):
                current = db.conn.execute("SELECT series_id FROM novels WHERE novel_id=?", (novel_id,)).fetchone()
                if current and current[0] == series_id:
                    _increment(self.stats, "series_membership_repairs")
                    self.stats["catalog_changed"] = True
                    db.conn.execute("DELETE FROM sync_watermarks WHERE sync_type='series_membership_retry' AND key=?",
                                    (str(novel_id),))
                else:
                    _increment(self.stats, "series_membership_pending")
                    db.update_watermark("series_membership_retry", {"series_id": series_id}, str(novel_id))
        return True

    def recheck(self):
        from ..sync_engine import SyncAccountError

        ordered = sorted(self.rechecks, key=lambda identity: (-self.rechecks[identity][0], identity))
        for identity in ordered:
            if self.stats.get("body_rechecks", 0) >= BODY_RECHECK_LIMIT:
                break
            if identity in self.deferred or self.service._novel_in_fetch_cooldown(identity):
                continue
            _increment(self.stats, "body_rechecks")
            self.stats["skipped"] -= 1
            try:
                self._fetch(self.rechecks[identity][1], identity)
            except (InterruptedError, SyncAccountError):
                raise
            except Exception as error:
                _increment(self.stats, "failed")
                logger.warning("旧章节复查失败: %s", error)


def _read_chapters(service, pages, data, fresh, expected, request, progress, stats):
    try:
        identifiers = pages.collect(data, fresh, expected, request, lambda: service._check_cancel(progress))
    except InterruptedError:
        raise
    except Exception as error:
        pages.reason = _failure_reason(error) or "series_page_unavailable"
        identifiers = []
    if pages.reason:
        _increment(stats, "truncated_series")
        stats.update(incomplete=True, truncated=True)
        stats.setdefault("aborted_reason", pages.reason)
    elif not pages.complete:
        _increment(stats, "series_pages_pending")
        stats.update(incomplete=True, rotation_pending=True)
    return identifiers


def _run_series(service, series_list, progress, limit, force_recheck, stats):
    from ..sync_engine import SyncAccountError, _classify_series_response, _resolve_series_max_pages

    db = service.db
    series_safety_limit = _resolve_series_max_pages(service.settings) or 100
    delay = service.settings.sync.delay_seconds_between_series
    limiter = RateLimiter(default_delay=delay)
    deferred = set() if force_recheck else recently_deleted_series(db, KNOWN_DELETED_SERIES_RECHECK_DAYS)
    chapters = _ChapterSync(service, progress, stats)
    reuse_days = getattr(service.settings.sync, 'series_inventory_reuse_days', 0)
    failures = 0
    queue = service._order_subscribed_series_for_rotation(series_list)
    stats.update(series_total=len(queue), series_processed=0, skipped=0)
    for item in queue:
        service._check_cancel(progress)
        series_id = int(item["series_id"])
        if series_id in deferred:
            _increment(stats, "deleted_deferred")
            _increment(stats, "series_processed")
            continue
        if limit > 0 and stats["series_processed"] - stats.get("deleted_deferred", 0) >= limit:
            stats.update(incomplete=True, rotation_pending=True)
            break
        _increment(stats, "series_processed")
        if progress:
            progress("phase", {"phase": f"同步系列 {stats['series_processed']}/{len(queue)}"})
        pages = SeriesPages(db, series_id, series_safety_limit)
        recent = pages.recent_inventory(reuse_days) if not force_recheck else None
        db.update_watermark("subscribed_series_visit", {}, key=str(series_id))
        before = db.rescue_series_signature(series_id)

        def request(cursor=None):
            service._check_cancel(progress)
            interval = delay if cursor is None else service.settings.sync.delay_seconds_between_pages
            limiter.wait(interval, stop_requested=lambda: service._check_cancel(progress))
            params = {} if cursor is None else {"last_order": str(cursor)}
            _increment(stats, 'series_page_requests')
            return service.api.novel_series(series_id, **params)

        try:
            data, fresh = pages.first(request)
            verdict = _failure_reason(data) or _classify_series_response(data)
            if verdict == 'ok':
                expected = series_chapter_count(field(data, 'novel_series_detail'), series_id)
        except InterruptedError:
            raise
        except Exception as error:
            verdict = _failure_reason(error) or "unknown"
            logger.warning("系列详情请求失败: %s", error)
        if verdict in ("rate_limited", "auth_failed"):
            stats.update(incomplete=True, aborted_reason=verdict)
            break
        if verdict == "missing":
            failures = 0
            _increment(stats, "series_deleted")
            db.upsert_series_status(series_id, "deleted")
            if db.rescue_series_signature(series_id) != before:
                stats["catalog_changed"] = True
            continue
        if verdict != "ok":
            failures += 1
            _increment(stats, "series_detail_errors")
            _increment(stats, "failed")
            if failures >= MAX_CONSECUTIVE_DETAIL_FAILURES:
                stats.update(incomplete=True, aborted_reason="series_detail_unavailable")
                break
            continue
        failures = 0
        try:
            _save_details(db, series_id, data, item.get("cover_url", ""), fresh=fresh, expected=expected)
            if db.rescue_series_signature(series_id) != before:
                stats["catalog_changed"] = True
            if (pages.unchanged_head(data, expected, recent)
                    and chapters.sync(series_id, recent[0], True, reuse=True)):
                db.update_watermark('subscribed_series_visit', {'first_cursor': pages.first_cursor}, str(series_id))
                _increment(stats, 'series_inventory_reused')
                continue
            chapter_ids = _read_chapters(service, pages, data, fresh, expected, request, progress, stats)
            if pages.reason in ("auth_failed", "rate_limited"):
                stats["aborted_reason"] = pages.reason
                break
            failures_before = stats.get("failed", 0)
            chapters.sync(series_id, chapter_ids, pages.complete)
            if pages.complete and failures_before == stats.get("failed", 0):
                service._check_cancel(progress)
                pages.publish()
                _increment(stats, 'series_inventory_verified')
                if reuse_days and pages.first_cursor:
                    db.update_watermark('subscribed_series_visit', {'first_cursor': pages.first_cursor}, str(series_id))
        except InterruptedError:
            raise
        except SyncAccountError as error:
            stats.update(incomplete=True, aborted_reason=error.code)
            break
        except Exception as error:
            _increment(stats, "failed")
            logger.warning("系列处理失败: %s", error)
    if stats.get("aborted_reason") not in ("auth_failed", "rate_limited", "series_detail_unavailable"):
        try:
            chapters.recheck()
        except SyncAccountError as error:
            stats.update(incomplete=True, aborted_reason=error.code)
    stats["series_remaining"] = len(queue) - stats["series_processed"]
    stats["series_synced"] = len(chapters.changed_series)


def sync_subscribed_series(service, progress_callback: Any = None, limit: int = 0, *, force_recheck=False) -> dict[str, Any]:
    stats = {"series_synced": 0, "novels": 0, "assets_downloaded": 0}
    if progress_callback:
        progress_callback("phase", {"phase": "获取订阅系列"})
    series_list = _series_list(service, progress_callback, stats)
    if service.db.repair_blank_series_titles():
        stats["catalog_changed"] = True
    if series_list:
        _run_series(service, series_list, progress_callback, limit, force_recheck, stats)
        age = service.db.conn.execute(
            """SELECT CAST(max(julianday('now')-julianday(coalesce(a.checked_at,t.fetched_at))) AS INTEGER)
               FROM json_each(?) watched JOIN series_inventory inventory ON inventory.series_id=watched.value
               JOIN json_each(inventory.novel_ids_json) entry
               JOIN series s ON s.series_id=inventory.series_id
               JOIN novels n ON n.novel_id=entry.value AND n.series_id=s.series_id
               JOIN novel_texts t ON t.novel_id=n.novel_id
               LEFT JOIN archive_refreshes a ON a.novel_id=n.novel_id
               WHERE s.is_subscribed=1 AND s.status='normal' AND t.has_content=1""",
            (json.dumps([int(item["series_id"]) for item in series_list]),),
        ).fetchone()[0]
        if age is not None:
            stats["oldest_body_check_days"] = max(0, age)
    if stats.get("watchlist_unavailable"):
        stats["incomplete"] = True
        stats.setdefault("aborted_reason", "watchlist_unavailable")
    logger.info("订阅系列同步结束: %s", stats)
    return stats
