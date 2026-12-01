from __future__ import annotations

import logging
import types
from typing import Any

from ..models import UserRecord
from ..rate_limiter import RateLimiter

logger = logging.getLogger(__name__)


def sync_subscribed_series(service, progress_callback: Any = None, limit: int = 0) -> dict[str, int]:
    """获取用户订阅的系列列表（从 watchlist 页面）"""
    from ..sync_engine import SyncAccountError, _classify_series_response, _resolve_series_max_pages

    stats = {"series_synced": 0, "novels": 0, "assets_downloaded": 0}
    refresh_remaining = 10

    logger.info("Fetching subscribed series list (limit=%d)", limit)
    if progress_callback:
        progress_callback("phase", {"phase": "获取订阅系列"})

    series_list = []
    # 配了 Cookie 却没能完整读到追更清单（Cookie 失效且刷新失败、非 200、翻页失败）。
    # 这时会静默回落到数据库里的旧订阅、或只同步读到的那几页，新追更这一轮进不来，
    # 必须体现在 stats 里，不能记成绿色的「成功」。
    watchlist_unavailable = False

    observed = service._read_watchlist(progress_callback)
    if observed is not None:
        series_list = observed
    watchlist_unavailable = bool(service.settings.pixiv.web_cookie and observed is None)

    # 方式1.5: 从 Web API 获取的 series_list 中，调用 App API 获取系列详情
    repaired = service.db.repair_blank_series_titles()
    if repaired:
        stats["catalog_changed"] = True
        logger.info("Repaired %d blank series titles before subscribed series sync", repaired)
    if observed is None:
        logger.info("Falling back to subscribed series from DB")
        try:
            rows = service.db.conn.execute(
                """
                SELECT series_id, title, description, user_id, cover_url, total_novels
                FROM series
                WHERE is_subscribed = 1
                ORDER BY last_seen_at DESC
                """
            ).fetchall()
            for row in rows:
                series_list.append({
                    "series_id": str(row[0]),
                    "cover_url": row[4] or "",
                })
            logger.info("Loaded %d subscribed series from DB fallback", len(series_list))
        except InterruptedError:
            raise
        except Exception as e:
            logger.warning("Failed to load subscribed series from DB: %s", str(e))

    if series_list:
        logger.info("Fetching details for %d series via App API", len(series_list))
        series_delay = service.settings.sync.delay_seconds_between_series
        from .series_pages import SeriesPages
        series_safety_limit = _resolve_series_max_pages(service.settings) or 100
        series_limiter = RateLimiter(default_delay=series_delay)
        from .series_inventory import defer_series_content, pending_series_retries
        deferred_content = pending_series_retries(service.db)
        _first_logged = False
        synced_series_count = 0  # 实际有新内容的系列数（跳过的不算）
        # 使用 while 循环以支持顺延：当 limit > 0 时，全部跳过的系列不计入 limit
        series_queue = service._order_subscribed_series_for_rotation(list(series_list))
        queue_idx = 0
        consecutive_fetch_failures = 0
        max_consecutive_fetch_failures = 5
        # 本轮"未跑完"的两类原因，最终必须体现在返回的 stats 里：
        # aborted_reason —— 连续失败被迫中止（疑似风控/限流），剩余系列根本没跑；
        # truncated_series —— 某些系列的章节分页被 max_pages_per_run 截断。
        aborted_reason: str | None = None
        truncated_series = 0
        # Pixiv 明确回复「系列已删除/不存在」的数量。这类响应是确定性结论而不是
        # 失败：生产实测 watchlist 里长期躺着 24 个已删系列，其中队尾有连续 5 个以上，
        # 一旦计入 consecutive_fetch_failures 就会每轮都把整轮误判成 rate_limited
        # 中止（processed 213/214），既冤枉了风控也让最后的真系列永远同步不到。
        dead_series = 0
        while queue_idx < len(series_queue):
            if limit > 0 and synced_series_count >= limit:
                break
            # 系列循环开头显式探询取消：即使 chapter_delay/series_delay 为 0
            # 导致后续无可打断的 sleep，也能在此处响应停止信号。
            if progress_callback:
                progress_callback("_cancel_check", {})
            item = series_queue[queue_idx]
            queue_idx += 1
            series_idx = queue_idx
            sid = item.get("series_id")
            cover_from_web = item.get("cover_url", "")

            if progress_callback:
                progress_callback("phase", {"phase": f"同步系列 {series_idx} (已同步 {synced_series_count}{f'/{limit}' if limit > 0 else ''}) (ID: {sid})"})
            service.db.update_watermark("subscribed_series_visit", {}, key=str(sid))
            before_signature = service.db.rescue_series_signature(int(sid))
            pages = SeriesPages(service.db, int(sid), series_safety_limit)

            def request_series(cursor=None):
                service._check_cancel(progress_callback)
                delay = series_delay if cursor is None else service.settings.sync.delay_seconds_between_pages
                series_limiter.wait(delay, stop_requested=lambda: service._check_cancel(progress_callback))
                params = {} if cursor is None else {"last_order": str(cursor)}
                return service.api.novel_series(int(sid), **params)

            try:
                series_data, fetched_head = pages.first(request_series)
            except InterruptedError:
                raise
            except Exception as e:
                consecutive_fetch_failures += 1
                stats["series_detail_errors"] = stats.get("series_detail_errors", 0) + 1
                logger.warning("Failed to fetch series %s: %s", sid, e)
                if progress_callback:
                    progress_callback("phase", {"phase": f"系列 {sid}: 获取失败，已连续失败 {consecutive_fetch_failures} 次"})
                if consecutive_fetch_failures >= max_consecutive_fetch_failures:
                    aborted_reason = "series_detail_unavailable"
                    break
                continue
            try:
                if series_data and not _first_logged:
                    _first_logged = True
                    logger.info("novel_series response keys: %s", list(series_data.keys()) if isinstance(series_data, dict) else "N/A")
                    _detail = series_data.get("novel_series_detail") if isinstance(series_data, dict) else None
                    if _detail and isinstance(_detail, dict):
                        logger.info("novel_series_detail keys: %s", list(_detail.keys()))
                if series_data:
                    # novel_series 返回 dict，用 .get() 取值
                    detail = series_data.get("novel_series_detail") if isinstance(series_data, dict) else None
                    if not detail:
                        detail = getattr(series_data, "novel_series_detail", None)
                    if detail:
                        consecutive_fetch_failures = 0
                        # detail 可能是 dict 或对象
                        if isinstance(detail, dict):
                            title = detail.get("title", "")
                            desc = detail.get("caption", "")
                            user = detail.get("user")
                            total = detail.get("content_count", 0)
                        else:
                            title = getattr(detail, "title", "")
                            desc = getattr(detail, "caption", "")
                            user = getattr(detail, "user", None)
                            total = getattr(detail, "content_count", 0)

                        # 封面图: 从 first_novel 或 novels[0] 获取
                        cover = cover_from_web
                        if isinstance(series_data, dict):
                            first_novel = series_data.get("novel_series_first_novel")
                            if first_novel and isinstance(first_novel, dict):
                                cover = first_novel.get("url", "") or first_novel.get("image_urls", {}).get("large", "") or cover
                            if not cover:
                                novels_list = series_data.get("novels", [])
                                if novels_list and isinstance(novels_list[0], dict):
                                    cover = novels_list[0].get("url", "") or novels_list[0].get("image_urls", {}).get("large", "") or cover

                        if isinstance(user, dict):
                            user_id = int(user.get("id", 0))
                            user_name = user.get("name", "unknown")
                            user_account = user.get("account")
                        elif user:
                            user_id = int(user.id)
                            user_name = getattr(user, "name", "unknown")
                            user_account = getattr(user, "account", None)
                        else:
                            user_id = 0
                            user_name = "unknown"
                            user_account = None

                        service.db.upsert_subscribed_series(
                            series_id=int(sid), title=title, description=desc,
                            user_id=user_id, cover_url=cover, total_novels=total or 0,
                        )
                        if user_id:
                            service.db.upsert_user(UserRecord(
                                user_id=user_id, name=user_name,
                                account=user_account, raw_json="{}",
                            ))
                        logger.info("Synced series: %s (ID: %s, chapters: %s)", title, sid, total)
                        if service.db.rescue_series_signature(int(sid)) != before_signature:
                            stats["catalog_changed"] = True

                        remote_total = int(total or 0)
                        download_assets = service.settings.sync.download_assets
                        from .series_inventory import needs_refresh
                        rescan_days = getattr(service.settings.sync, "archive_rescan_days", 7)
                        chapter_delay = service.settings.sync.delay_seconds_between_chapters
                        write_markdown = service.settings.sync.write_markdown
                        write_raw_text = service.settings.sync.write_raw_text
                        if isinstance(series_data, dict):
                            try:
                                chapter_ids = pages.collect(
                                    series_data, fetched_head, remote_total, request_series,
                                    lambda: service._check_cancel(progress_callback),
                                )
                            except InterruptedError:
                                raise
                            except Exception:
                                chapter_ids = []
                                pages.reason = "series_page_unavailable"
                            if not pages.complete:
                                truncated_series += 1
                            if pages.reason:
                                stats.setdefault("aborted_reason", pages.reason)
                                if pages.reason in ("auth_failed", "rate_limited"):
                                    aborted_reason = pages.reason
                                    break
                            all_novel_items = [{"id": identity} for identity in chapter_ids]
                            chapter_count = skipped_count = 0
                            failures_before = stats.get("failed", 0)
                            chapter_limiter = RateLimiter(default_delay=chapter_delay)

                            for idx, novel_item in enumerate(all_novel_items):
                                # 章节循环开头显式探询取消：即便 chapter_delay/skip_delay
                                # 为 0（无可打断的 sleep），用户的停止请求也能在此生效。
                                if progress_callback:
                                    progress_callback("_cancel_check", {})
                                if not isinstance(novel_item, dict):
                                    continue
                                novel_id = int(novel_item.get("id", 0))
                                if not novel_id:
                                    continue

                                # 只有正文和必要资源都完整时才跳过；否则补同步。
                                archived = service._archive_complete_on_disk(novel_id, download_assets)
                                if archived and (refresh_remaining <= 0 or not needs_refresh(service.db, novel_id, rescan_days)):
                                    skipped_count += 1
                                    if progress_callback:
                                        progress_callback("phase", {"phase": f"  [{idx+1}/{len(all_novel_items)}] 跳过已存在: {novel_id}"})
                                    continue

                                # 抓取失败冷却窗口：连败作品本轮跳过重试（不发请求、
                                # 不烧 30s/章预算），窗口过后照常重试（瞬时风控隔日自愈）。
                                if novel_id in deferred_content:
                                    stats["deferred_unavailable"] = stats.get("deferred_unavailable", 0) + 1
                                    continue
                                if service._novel_in_fetch_cooldown(novel_id):
                                    stats["failed_cooldown"] = stats.get("failed_cooldown", 0) + 1
                                    stats.update(incomplete=True)
                                    stats.setdefault("aborted_reason", "novel_fetch_cooldown")
                                    continue

                                if archived:
                                    refresh_remaining -= 1
                                    stats["body_rechecks"] = stats.get("body_rechecks", 0) + 1

                                if progress_callback:
                                    progress_callback("phase", {"phase": f"  [{idx+1}/{len(all_novel_items)}] 同步章节: {novel_id}"})

                                novel_obj = types.SimpleNamespace(id=novel_id)
                                chapter_limiter.wait(stop_requested=lambda: service._check_cancel(progress_callback))
                                counters = service._sync_novel(
                                    novel_obj, None,  # 沿用已归档的 restrict，新作品落 public（S10）
                                    download_assets, write_markdown, write_raw_text,
                                    source_type="subscribed_series",
                                    source_key=str(sid),
                                )

                                if counters.get("novels", 0) > 0:
                                    chapter_count += 1
                                    stats["novels"] += 1
                                for metric in ("novels_created", "metadata_updated", "texts_updated", "assets_downloaded", "failed_assets"):
                                    stats[metric] = stats.get(metric, 0) + counters.get(metric, 0)
                                if counters.get("failed", 0):
                                    stats["failed"] = stats.get("failed", 0) + counters.get("failed", 0)
                                    stats["incomplete"] = True
                                    stats.setdefault("aborted_reason", "novel_sync_errors")
                                if counters.get("content_unavailable", 0):
                                    defer_series_content(service.db, novel_id)
                                    deferred_content.add(novel_id)
                                    # 正文确实已不可获取（作品删除/私密）：与临时失败分开计数，
                                    # 避免每轮同步都当成普通 failed 反复重试。
                                    stats["content_unavailable"] = (
                                        stats.get("content_unavailable", 0)
                                        + counters.get("content_unavailable", 0)
                                    )
                            if pages.complete and failures_before == stats.get("failed", 0):
                                service._check_cancel(progress_callback)
                                pages.publish()
                            stats["skipped"] = stats.get("skipped", 0) + skipped_count
                            if chapter_count:
                                logger.info("  Synced %d chapters, skipped %d for series %s", chapter_count, skipped_count, sid)
                                if progress_callback:
                                    progress_callback("phase", {"phase": f"系列 {title or sid}: 同步 {chapter_count} 章, 跳过 {skipped_count} 章"})
                            if chapter_count > 0:
                                synced_series_count += 1
                    else:
                        # 先分辨「Pixiv 明确说这个系列没了」和「拿不到详情，原因不明」。
                        # 复用状态检查那套 fail-safe 三态判定（同一份关键词/限流词表），
                        # 不额外发请求：series_data 就是刚拿到的响应。
                        verdict = _classify_series_response(series_data)
                        if verdict == "auth_failed":
                            # 认证失败同 unknown 一样拿不到详情，但它是确定性错误：
                            # 剩余系列也都会失败，立即中止并记 auth_failed。
                            logger.error("Series %s detail fetch failed: Pixiv 认证失败（token 已失效）", sid)
                            if progress_callback:
                                progress_callback("phase", {"phase": "Pixiv 认证失败（token 已失效），本轮追更同步中止"})
                            aborted_reason = "auth_failed"
                            break
                        if verdict == "missing":
                            dead_series += 1
                            consecutive_fetch_failures = 0
                            try:
                                service.db.upsert_series_status(int(sid), "deleted")
                                if service.db.rescue_series_signature(int(sid)) != before_signature:
                                    stats["catalog_changed"] = True
                            except InterruptedError:
                                raise
                            except Exception as exc:  # pragma: no cover - 状态写回失败不该中断同步
                                logger.warning("标记系列 %s 已删除失败: %s", sid, exc)
                            logger.info("Series %s is gone on Pixiv; marked deleted (not a fetch failure)", sid)
                            if progress_callback:
                                progress_callback("phase", {"phase": f"系列 {sid}: Pixiv 已删除，标记后跳过"})
                        else:
                            consecutive_fetch_failures += 1
                            stats["series_detail_errors"] = stats.get("series_detail_errors", 0) + 1
                            logger.warning("No detail found for series %s, keys: %s", sid, list(series_data.keys()) if isinstance(series_data, dict) else "N/A")
                            if progress_callback:
                                progress_callback("phase", {"phase": f"系列 {sid}: 获取详情失败，已连续失败 {consecutive_fetch_failures} 次"})
                            if consecutive_fetch_failures >= max_consecutive_fetch_failures:
                                logger.warning(
                                    "Stopping subscribed series sync after %d consecutive series detail failures: %s",
                                    consecutive_fetch_failures,
                                    verdict,
                                )
                                if progress_callback:
                                    progress_callback("phase", {"phase": "连续获取系列详情失败，已暂停追更系列同步"})
                                aborted_reason = "rate_limited" if verdict == "rate_limited" else "series_detail_unavailable"
                                break
                else:
                    consecutive_fetch_failures += 1
                    stats["series_detail_errors"] = stats.get("series_detail_errors", 0) + 1
                    logger.warning("Empty response for series %s", sid)
                    if progress_callback:
                        progress_callback("phase", {"phase": f"系列 {sid}: 获取详情为空，已连续失败 {consecutive_fetch_failures} 次"})
                    if consecutive_fetch_failures >= max_consecutive_fetch_failures:
                        logger.warning(
                            "Stopping subscribed series sync after %d consecutive empty series responses",
                            consecutive_fetch_failures,
                        )
                        if progress_callback:
                            progress_callback("phase", {"phase": "连续获取系列详情为空，已暂停追更系列同步"})
                        aborted_reason = "series_detail_unavailable"
                        break
            except InterruptedError:
                # 用户取消必须原样上抛。章节同步里的其它异常不能计入系列熔断。
                raise
            except SyncAccountError as exc:
                logger.warning("Series %s chapters aborted: %s", sid, exc.message)
                if progress_callback:
                    progress_callback("phase", {"phase": f"{exc.message}，本轮追更同步中止"})
                aborted_reason = exc.code
                break
            except Exception as e:
                stats["failed"] = stats.get("failed", 0) + 1
                logger.warning("Series %s processing failed: %s", sid, e)
                continue

        stats["series_synced"] = synced_series_count
        # 让调用方能判断"这轮到底跑完没有"：只看 series_synced 是看不出来的
        # （中止时它同样是 0）。
        stats["series_total"] = len(series_queue)
        stats["series_processed"] = queue_idx
        stats["series_remaining"] = max(len(series_queue) - queue_idx, 0)
        age = service.db.conn.execute("""SELECT CAST(max(julianday('now') - julianday(
            coalesce(a.checked_at,t.fetched_at))) AS INTEGER) FROM novels n
            JOIN series s ON n.series_id=s.series_id JOIN novel_texts t USING(novel_id)
            LEFT JOIN archive_refreshes a USING(novel_id)
            WHERE s.is_subscribed=1 AND s.status='normal' AND t.has_content=1""").fetchone()[0]
        if age is not None:
            stats["oldest_body_check_days"] = max(0, age)
        if stats.get("series_detail_errors"):
            stats["failed"] = stats.get("failed", 0) + stats["series_detail_errors"]
        # 已删系列是正常结论而非异常，单独计数：它既不该让本轮变成 incomplete，
        # 也需要在任务日志里看得见（否则 series_total 和实际同步量的差额无从解释）。
        if dead_series:
            stats["series_deleted"] = dead_series
            logger.info("Marked %d subscribed series as deleted on Pixiv", dead_series)
        if truncated_series:
            stats["truncated"] = True
            stats["truncated_series"] = truncated_series
            stats["incomplete"] = True
        if watchlist_unavailable:
            stats["watchlist_unavailable"] = True
            # 熔断（rate_limited）更严重，保留它作为主原因
            aborted_reason = aborted_reason or "watchlist_unavailable"
        if aborted_reason:
            stats["aborted_reason"] = aborted_reason
            stats["incomplete"] = True
            logger.warning(
                "Subscribed series sync aborted (%s): processed %d/%d series, synced %d series, %d novels",
                aborted_reason,
                queue_idx,
                len(series_queue),
                synced_series_count,
                stats["novels"],
            )
        else:
            logger.info("Subscribed series sync completed: %d series, %d novels", synced_series_count, stats["novels"])
        return stats

    if watchlist_unavailable:
        stats["watchlist_unavailable"] = True
        stats["aborted_reason"] = "watchlist_unavailable"
        stats["incomplete"] = True
    logger.info("Subscribed series sync completed: %d series", stats["series_synced"])
    return stats
