from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from bisect import bisect_right
from collections.abc import Callable
from typing import Any

from ..auth import PixivAuthManager
from ..settings import Settings
from ..storage_db import Database, prepare_schema
from ..storage_files import FileStorage
from ..sync.author_history import CURSOR_VERSION
from ..sync.following_snapshot import read_following_snapshot
from ..sync_engine import BookmarkNovelSyncService, SyncAccountError
from . import services as job_services
from .services import JobReporter, _catalog_inputs_changed, _rebuild_rescue_catalog

logger = logging.getLogger(__name__)

StopRequested = Callable[[], bool]
ClaimFinalization = Callable[[], bool]


def _save_self_profile(db: Database, auth_result: Any) -> None:
    """把本人账号资料（含会员状态）落库，供侧边栏展示。

    users 表只存被关注的作者，本人账号不在其中；只有 auth 响应里带 is_premium
    这类本人专属字段，所以每次登录成功都顺带刷新一次。失败不影响同步任务。
    """
    try:
        profile = auth_result.self_profile() if hasattr(auth_result, "self_profile") else None
        if profile:
            db.save_self_profile(profile)
    except Exception:  # pragma: no cover - 落库失败不能影响同步主流程
        logger.debug("保存本人账号资料失败", exc_info=True)


def _raise_if_stopped(stop_requested: StopRequested | None) -> None:
    if stop_requested is not None and stop_requested():
        raise InterruptedError("Task stopped by user")


def _build_cancel_progress_callback(stop_requested: StopRequested | None) -> Callable[[str, dict[str, Any]], None] | None:
    if stop_requested is None:
        return None

    def on_progress(event_type: str, data: dict[str, Any]) -> None:
        _raise_if_stopped(stop_requested)

    return on_progress


def run_bookmark_sync(
    settings: Settings,
    stop_requested: StopRequested | None = None,
    claim_finalization: ClaimFinalization | None = None,
) -> dict[str, int]:
    _raise_if_stopped(stop_requested)
    auth = PixivAuthManager(settings.pixiv)
    api, auth_result = auth.login(stop_requested=stop_requested)
    if auth_result.user_id is None:
        raise RuntimeError("Unable to determine PIXIV_USER_ID. Set PIXIV_USER_ID in .env.")

    db = Database(settings.storage.db_path)
    try:
        prepare_schema(db)
        _save_self_profile(db, auth_result)
        storage = FileStorage(settings)
        storage.ensure_dirs([settings.storage.public_dir, settings.storage.private_dir, settings.storage.db_path.parent])
        service = BookmarkNovelSyncService(api=api, db=db, storage=storage, settings=settings)
        # 引擎包装 API 重试时读的是 service.stop_requested，必须在这里接线，
        # 否则取消信号打不断 429/网络错误的退避重试。
        service.stop_requested = stop_requested
        bookmark_stats = service.sync(
            user_id=auth_result.user_id,
            restricts=settings.sync.bookmark_restricts,
            download_assets=settings.sync.download_assets,
            write_markdown=settings.sync.write_markdown,
            write_raw_text=settings.sync.write_raw_text,
            progress_callback=_build_cancel_progress_callback(stop_requested),
        )
        _raise_if_stopped(stop_requested)
        if claim_finalization is not None and not claim_finalization():
            raise InterruptedError("Task stopped by user")
        if _catalog_inputs_changed(bookmark_stats):
            bookmark_stats.update(_rebuild_rescue_catalog(db))
        logger.info("Bookmark sync finished: %s", json.dumps(bookmark_stats, ensure_ascii=False))
        return bookmark_stats
    finally:
        db.close()


def run_scheduled_user_backup(
    settings: Settings,
    reporter: JobReporter | None = None,
    stop_requested: StopRequested | None = None,
    claim_finalization: ClaimFinalization | None = None,
    include_private: bool = False,
) -> dict[str, Any]:
    """Back up a rotating batch of followed users through the shared runner."""
    db = Database(settings.storage.db_path)
    try:
        prepare_schema(db)
        if stop_requested is not None and stop_requested():
            return {"stopped": True, "novels": 0, "failed_users": 0}
        owner = settings.pixiv.user_id
        api = None
        if not owner:
            api = job_services._login(settings, stop_requested=stop_requested)
            owner = settings.pixiv.user_id
        members = read_following_snapshot(db, owner)
        if members is None:
            if api is None:
                api = job_services._login(settings, stop_requested=stop_requested)
            service = BookmarkNovelSyncService(api, db, FileStorage(settings), settings, stop_requested)
            refreshed = service.sync_following_list(_build_cancel_progress_callback(stop_requested))
            members = read_following_snapshot(db, owner)
            if refreshed.get("incomplete") or members is None:
                return {"incomplete": True, "aborted_reason": refreshed.get('aborted_reason') or "following_snapshot_unavailable", "novels": 0}
        public_ids = {user.id for user in members}
        user_ids = sorted(public_ids)
        if include_private:
            private_members = read_following_snapshot(db, owner, "private")
            if private_members is None:
                if api is None:
                    api = job_services._login(settings, stop_requested=stop_requested)
                service = BookmarkNovelSyncService(api, db, FileStorage(settings), settings, stop_requested)
                refreshed = service.sync_following_list(_build_cancel_progress_callback(stop_requested), "private")
                private_members = read_following_snapshot(db, owner, "private")
                if refreshed.get("incomplete") or private_members is None:
                    return {"incomplete": True, "aborted_reason": refreshed.get('aborted_reason') or "following_snapshot_unavailable", "novels": 0}
            user_ids = sorted(set(user_ids) | {user.id for user in private_members})
        total_users = len(user_ids)
        watermark = db.get_watermark("user_backup_rotation_v2", str(owner)) or {}
        offset = bisect_right(user_ids, watermark.get("last_author", 0))
        users_limit = settings.sync.user_backup_users_per_run
        member_ids = set(user_ids)
        completed_ids = set()
        enumerated_ids = set()
        recently_enumerated = set()
        complete_archive_ids = set()
        gap_counts = {}
        gap_retries = {}
        if include_private:
            records = db.conn.execute(
                "SELECT key,json_extract(value_json,'$.completed_at'),json_extract(value_json,'$.last_enumerated_at'),"
                "json_extract(value_json,'$.last_archive_complete'),json_extract(value_json,'$.cursor_version'),"
                "json_array_length(value_json,'$.unavailable_ids'),json_extract(value_json,'$.content_retry_at') FROM sync_watermarks "
                "WHERE sync_type='user_backup_page' AND key LIKE ?", (f"{owner}:%",)
            )
            for key, completed_at, last_enumerated, archive_complete, version, gaps, retry_at in records:
                author_id = int(key.split(":")[1])
                if gaps and author_id in member_ids:
                    gap_counts[author_id] = gaps
                    if completed_at and version == CURSOR_VERSION and job_services._iso_age_days(completed_at) < 30:
                        if retry_at or job_services._iso_age_days(completed_at) >= 7:
                            gap_retries[author_id] = retry_at or ""
                if last_enumerated or completed_at:
                    enumerated_ids.add(author_id)
                    if version == CURSOR_VERSION and job_services._iso_age_days(last_enumerated or completed_at) < 30:
                        recently_enumerated.add(author_id)
                    if archive_complete and version == CURSOR_VERSION:
                        complete_archive_ids.add(author_id)
                if version == CURSOR_VERSION and completed_at and job_services._iso_age_days(completed_at) < 30:
                    completed_ids.add(author_id)
            member_ids -= completed_ids
            retry_now = datetime.now(timezone.utc).isoformat()
            member_ids.update(author for author, due in gap_retries.items() if due <= retry_now)
        pending = [author for author in watermark.get("pending", []) if author in member_ids]
        resume_author = pending[0] if pending and (users_limit > 1 or not watermark.get("resumed_first")) else None
        rotating = user_ids[offset:] + user_ids[:offset]
        batch = ([resume_author] if resume_author is not None else []) + [author for author in rotating if author != resume_author and author in member_ids]
        batch = batch[:users_limit]

        if reporter is not None and batch:
            reporter.add_log(
                "info",
                "=== 全量备份关注用户小说: "
                f"关注 {total_users} 人，本轮 {len(batch)} 人 ===",
            )

        totals = {"novels": 0, "skipped": 0, "skipped_archived": 0, "assets_downloaded": 0, "failed_users": 0}
        totals.update({name: 0 for name in ("novels_created", "metadata_updated", "texts_updated", "failed_assets", "assets_repaired", "unavailable_count", "body_rechecks")})
        full_refresh_users = 0
        stopped = False
        failed_users = 0
        failed_novels = 0
        truncated = False
        incomplete = False
        incomplete_reasons: set[str] = set()
        pages_read = resumed_users = 0
        if batch and api is None:
            api = job_services._login(settings, stop_requested=stop_requested)
        retry_service = None
        for index, user_id in enumerate(batch):
            if stop_requested is not None and stop_requested():
                stopped = True
                break
            if reporter is not None:
                reporter.update_progress(
                    phase="全量备份",
                    current=index + 1,
                    total=len(batch),
                )
            try:
                if user_id in gap_retries and user_id in completed_ids:
                    if retry_service is None:
                        retry_service = BookmarkNovelSyncService(api, db, FileStorage(settings), settings, stop_requested)
                    stats = _retry_history_content(retry_service, owner, user_id, user_id not in public_ids)
                else:
                    stats = job_services.run_user_backup_task(
                        settings, user_id, reporter=reporter, stop_requested=stop_requested,
                        rebuild_catalog=False, scheduled_owner=owner, api=api,
                        private_author=include_private and user_id not in public_ids,
                        body_recheck_budget=max(0, 10 - totals["body_rechecks"]) if include_private else 0,
                    )
            except InterruptedError:
                stopped = True
                break
            except SyncAccountError as exc:
                incomplete = True
                incomplete_reasons.add(exc.code)
                break
            except Exception as exc:
                failed_users += 1
                incomplete = True
                incomplete_reasons.add("user_backup_errors")
                logger.warning("用户 %s 备份失败，跳过并继续轮转: %s", user_id, exc)
                if reporter is not None:
                    reporter.add_log("warning", f"用户 {user_id} 备份失败，已跳过: {exc}")
                stats = {"incomplete": True, "aborted_reason": "user_backup_errors"}
            if stats.get("history_verified") and not stats.get("more_pages"):
                pending = [author for author in pending if author != user_id]
            elif stats.get("more_pages") or stats.get("incomplete"):
                pending = [author for author in pending if author != user_id] + [user_id]
            elif not stats.get("stopped") and user_id in pending:
                pending.remove(user_id)
            pages_read += int(stats.get("pages_read", 0))
            if "unavailable_count" in stats:
                gap_counts[user_id] = stats["unavailable_count"]
            resumed_users += int(bool(stats.get("resumed")))
            truncated = truncated or bool(stats.get("truncated"))
            if stats.get("aborted_reason") or stats.get("truncated") or (stats.get("incomplete") and not stats.get("more_pages")):
                incomplete = True
                incomplete_reasons.add(str(stats.get("aborted_reason") or "user_backup_incomplete"))
            failed_novels += int(stats.get("failed", 0) or 0)
            if stats.get("history_enumerated"):
                enumerated_ids.add(user_id)
                recently_enumerated.add(user_id)
            if stats.get("history_verified"):
                completed_ids.add(user_id)
                if stats.get("history_complete"):
                    complete_archive_ids.add(user_id)
                else:
                    complete_archive_ids.discard(user_id)
            if stats.get("full_refresh"):
                full_refresh_users += 1
            for key in totals:
                if key == "failed_users":
                    continue
                totals[key] += int(stats.get(key, 0) or 0)
            if stats.get("stopped"):
                stopped = True
                break
            if user_id != resume_author or len(user_ids) == 1:
                watermark["last_author"] = user_id
            watermark.update(pending=pending, resumed_first=resume_author is not None)
            db.update_watermark("user_backup_rotation_v2", watermark, str(owner))
            if stats.get("aborted_reason") == "rate_limited":
                break
        totals["failed_users"] = failed_users

        if not stopped and stop_requested is not None and stop_requested():
            stopped = True

        # full_refresh_users：本轮里走「全部重抓」的作者数，其余作者只补没归档完整的
        result: dict[str, Any] = {**totals, "full_refresh_users": full_refresh_users, "stopped": stopped}
        result.update(pages_read=pages_read, resumed_users=resumed_users, authors_with_more_pages=len(pending), users_total=total_users)
        if include_private:
            result["history_missing_bodies"] = sum(gap_counts.values())
            if result["history_missing_bodies"]:
                result.update(incomplete=True, rotation_pending=True)
            result["authors_enumerated_30d"] = len(recently_enumerated.intersection(user_ids))
            result["authors_verified_30d"] = len(completed_ids.intersection(user_ids))
            result["authors_ever_enumerated"] = len(enumerated_ids.intersection(user_ids))
            result["authors_complete_at_last_scan"] = len(complete_archive_ids.intersection(user_ids))
        if pending and not incomplete:
            result.update(incomplete=True, rotation_pending=True)
        if failed_novels:
            result["failed"] = failed_novels
        if incomplete:
            result.update(incomplete=True, aborted_reason=",".join(sorted(incomplete_reasons)))
        if truncated:
            result["truncated"] = True
        if not stopped:
            if claim_finalization is not None and not claim_finalization():
                result["stopped"] = True
            else:
                if _catalog_inputs_changed(result):
                    result.update(_rebuild_rescue_catalog(db, reporter))

        if reporter is not None:
            if result["stopped"]:
                level, suffix = "info", "已停止"
            elif incomplete or failed_novels or truncated:
                level, suffix = "warning", "部分完成"
            elif result.get("rotation_pending"):
                level, suffix = "info", "完成（轮转待继续）"
            else:
                level, suffix = "success", "完成"
            coverage = ""
            if include_private:
                coverage = (
                    f", 近30天目录核验 {result['authors_verified_30d']}/{total_users} 位作者"
                    f", 最近核验正文齐全 {result['authors_complete_at_last_scan']}/{total_users} 位作者"
                )
            if result.get("history_missing_bodies"):
                coverage += f", 正文待补 {result['history_missing_bodies']} 篇"
            reporter.add_log(
                level,
                f"本轮作者备份{suffix}: 同步 {totals['novels']} 本, "
                f"跳过 {totals['skipped']} 本, 资源 {totals['assets_downloaded']} 个{coverage}",
            )
        return result
    finally:
        db.close()


def _retry_history_content(service, owner, author_id, private_author):
    from datetime import timedelta
    from ..rate_limiter import cancellable_sleep

    key = f"{owner}:{author_id}"
    state = service.db.get_watermark("user_backup_page", key)
    missing = list(dict.fromkeys(state["unavailable_ids"]))
    options = service.settings.sync
    stats = {"novels": 0, "pages_read": 0, "history_verified": True}
    batch = missing[:max(1, min(10, options.max_items_per_run or 10))]
    remaining = missing[len(batch):]
    for index, identity in enumerate(batch):
        service._check_cancel()
        if not service._archive_complete_on_disk(identity, options.download_assets):
            counts = service._sync_novel(SimpleNamespace(id=identity), "private" if private_author else None,
                                         options.download_assets, options.write_markdown, options.write_raw_text,
                                         "user_backup", str(author_id))
            for name, value in counts.items():
                if type(value) is int:
                    stats[name] = stats.get(name, 0) + value
            if counts.get("failed") or counts.get("content_unavailable"):
                remaining.append(identity)
            if not counts.get("failed_cooldown") and index + 1 < len(batch):
                cancellable_sleep(options.delay_seconds_between_items, service.stop_requested)
    service._check_cancel()
    state.update(unavailable_ids=remaining, last_archive_complete=not remaining,
                 content_retry_at=(datetime.now(timezone.utc) + timedelta(days=7)).isoformat() if remaining else None)
    service.db.update_watermark("user_backup_page", state, key)
    stats.update(history_complete=not remaining, unavailable_count=len(remaining))
    if remaining:
        stats.update(incomplete=True, aborted_reason="history_content_unavailable")
    return stats
