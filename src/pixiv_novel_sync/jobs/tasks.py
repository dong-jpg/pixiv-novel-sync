from __future__ import annotations

from collections.abc import Callable
from numbers import Number
from typing import Any

from pixiv_novel_sync.jobs.services import JobReporter, _catalog_inputs_changed, _rebuild_rescue_catalog
from .outcome import task_outcome
from .registry import JOB_LABELS as _TASK_LABELS



def _is_addable_number(value: Any) -> bool:
    return isinstance(value, Number) and not isinstance(value, bool)


def _job_reporter_from_context(context: dict[str, Any]) -> JobReporter:
    return JobReporter(manager=context.get("manager"), job_id=context.get("job_id"))



def _stop_requested_from_context(context: dict[str, Any]) -> Callable[[], bool]:
    manager = context.get("manager")
    job_id = context.get("job_id")

    def stop_requested() -> bool:
        if manager is None or not job_id or not hasattr(manager, "is_cancel_requested"):
            return False
        return bool(manager.is_cancel_requested(str(job_id)))

    return stop_requested



def execute_task(task_type: str, settings: Any, context: dict[str, Any] | None = None) -> dict[str, Any] | None:
    context = context or {}
    reporter = _job_reporter_from_context(context)
    stop_requested = _stop_requested_from_context(context)
    claim_finalization = context.get("claim_finalization")

    if task_type == "bookmark":
        from pixiv_novel_sync.jobs.quick_sync import run_bookmark_sync

        if claim_finalization is None:
            return run_bookmark_sync(settings, stop_requested=stop_requested)
        return run_bookmark_sync(
            settings,
            stop_requested=stop_requested,
            claim_finalization=claim_finalization,
        )

    if task_type in {"following_users", "following_novels", "subscribed_series"}:
        return _run_direct_sync_task(task_type, settings, context, stop_requested=stop_requested)

    if task_type == "user_backup":
        from pixiv_novel_sync.jobs.quick_sync import run_scheduled_user_backup

        return run_scheduled_user_backup(
            settings,
            reporter=reporter,
            stop_requested=stop_requested,
            claim_finalization=claim_finalization,
            include_private=True,
        )

    if task_type.startswith("user_backup:"):
        from pixiv_novel_sync.jobs.services import run_user_backup_task

        user_id = int(task_type.split(":", 1)[1])
        kwargs = {"reporter": reporter, "stop_requested": stop_requested}
        if claim_finalization is not None:
            kwargs["claim_finalization"] = claim_finalization
        return run_user_backup_task(settings, user_id, **kwargs)

    if task_type == "user_status":
        from pixiv_novel_sync.jobs.services import run_user_status_task

        return run_user_status_task(settings, reporter=reporter, stop_requested=stop_requested)

    if task_type == "novel_status":
        from pixiv_novel_sync.jobs.services import run_novel_status_task

        kwargs = {"reporter": reporter, "stop_requested": stop_requested}
        if claim_finalization is not None:
            kwargs["claim_finalization"] = claim_finalization
        return run_novel_status_task(settings, **kwargs)

    if task_type == "series_status":
        from pixiv_novel_sync.jobs.services import run_series_status_task

        kwargs = {"reporter": reporter, "stop_requested": stop_requested}
        if claim_finalization is not None:
            kwargs["claim_finalization"] = claim_finalization
        return run_series_status_task(settings, **kwargs)

    if task_type == "pending_deletion_detection":
        from pixiv_novel_sync.jobs.services import run_pending_deletion_detection_task

        return run_pending_deletion_detection_task(settings, reporter=reporter, stop_requested=stop_requested)

    if task_type == "preference_analyze":  # Phase 7.6
        return _run_preference_analyze_task(settings, context)

    if task_type == "recommendation_run":  # Phase 7.6
        return _run_recommendation_run_task(settings, context)

    raise RuntimeError(f"Unsupported task type for CLI execution: {task_type}")


def _run_direct_sync_task(
    task_type: str,
    settings: Any,
    context: dict[str, Any],
    stop_requested: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    from pixiv_novel_sync.auth import PixivAuthManager
    from .models import JobSource
    from pixiv_novel_sync.storage_db import Database, prepare_schema
    from pixiv_novel_sync.storage_files import FileStorage
    from pixiv_novel_sync.sync_engine import BookmarkNovelSyncService

    manager = context.get("manager")
    job_id = context.get("job_id")
    params = context.get("params", {})
    claim_finalization = context.get("claim_finalization")
    series_limit = int(params.get("limit") or settings.sync.series_sync_limit or 0)

    add_log = _job_reporter_from_context(context).add_log

    add_log("info", f"=== 开始{task_label(task_type)} ===")
    auth = PixivAuthManager(settings.pixiv)
    api, auth_result = auth.login(stop_requested=stop_requested)
    if auth_result.user_id is None:
        raise RuntimeError("Unable to determine PIXIV_USER_ID. Set PIXIV_USER_ID in .env.")
    if getattr(settings.pixiv, "user_id", None) is None:
        settings.pixiv.user_id = auth_result.user_id
    from .services import _persist_self_profile
    _persist_self_profile(settings, auth_result)
    add_log("success", f"登录成功, 用户ID: {auth_result.user_id}")

    db = Database(settings.storage.db_path)
    try:
        prepare_schema(db)
        storage = FileStorage(settings)
        storage.ensure_dirs([settings.storage.public_dir, settings.storage.private_dir, settings.storage.db_path.parent])
        service = BookmarkNovelSyncService(
            api=api,
            db=db,
            storage=storage,
            settings=settings,
        )
        service.stop_requested = stop_requested
        progress_callback = _build_progress_callback(
            manager,
            str(job_id) if job_id else None,
            stop_requested=stop_requested,
        )

        catalog_journal = task_type == "subscribed_series" and hasattr(db, 'get_rescue_catalog_meta')
        rebuild_pending = False
        if catalog_journal:
            rebuild_pending = bool(db.get_watermark('series_catalog_dirty') or db.get_rescue_catalog_meta() is None)
            db.update_watermark('series_catalog_dirty', {'pending': True})
        if task_type == "following_users":
            return service.sync_following_lists(progress_callback=progress_callback)
        if task_type == "following_novels":
            stats = service.sync_following_updates(progress_callback=progress_callback)
        elif task_type == "subscribed_series":
            job = context.get('job')
            options = {'force_recheck': True} if job and job.spec.source in (JobSource.WEB, JobSource.CLI) else {}
            stats = service.sync_subscribed_series(progress_callback=progress_callback, limit=series_limit, **options)
        else:
            raise RuntimeError(f"Unsupported direct sync task: {task_type}")

        if stop_requested is not None and stop_requested():
            raise InterruptedError("Task stopped by user")
        if claim_finalization is not None and not claim_finalization():
            raise InterruptedError("Task stopped by user")
        if (_catalog_inputs_changed(stats) or stats.get('catalog_changed') or rebuild_pending
                or task_type == 'subscribed_series' and (not catalog_journal or stats.get('failed'))):
            stats.update(_rebuild_rescue_catalog(db, _job_reporter_from_context(context)))
            if catalog_journal and 'rescue_catalog_items' in stats:
                db.update_watermark('series_catalog_dirty', {})
        elif catalog_journal:
            db.update_watermark('series_catalog_dirty', {})
        return stats
    finally:
        db.close()


def _build_progress_callback(
    manager: Any,
    job_id: str | None,
    stop_requested: Callable[[], bool] | None = None,
) -> Callable[[str, dict[str, Any]], None] | None:
    if manager is None or not job_id:
        return None

    reporter = JobReporter(manager=manager, job_id=job_id)
    safe_add_log = reporter.add_log
    safe_update_progress = reporter.update_progress

    def on_progress(event_type: str, data: dict[str, Any]) -> None:
        if stop_requested is not None and stop_requested():
            raise InterruptedError("Task stopped by user")

        if event_type == "page":
            safe_add_log("info", f"正在获取第 {data.get('page', '?')} 页...")
        elif event_type == "rate_limit":
            safe_add_log("info", f"等待 {data.get('seconds', 1)} 秒")
        elif event_type == "phase":
            safe_update_progress(phase=data.get("phase"), message=data.get("phase"))
        elif event_type == "user_synced":
            safe_update_progress(phase="同步关注用户列表", current=data.get("total", 0), total=0)
        elif event_type == "user_start":
            safe_update_progress(
                phase=data.get("phase", "同步用户小说"),
                current=data.get("current", 0),
                total=data.get("total", 0) or 0,
                author=data.get("author", ""),
            )
        elif event_type == "novel_start":
            safe_update_progress(
                phase=data.get("phase", "同步用户小说"),
                current_novel=str(data.get("title", ""))[:40],
                author=data.get("author", ""),
            )
        elif event_type == "series_start":
            safe_update_progress(
                phase="同步追更系列",
                current=data.get("current", 0),
                total=data.get("total", 0),
                current_novel=str(data.get("title", ""))[:40],
            )

    return on_progress


def build_default_task_list(settings: Any) -> list[str]:
    sync = settings.sync
    tasks: list[str] = []

    if sync.sync_bookmarks:
        tasks.append("bookmark")
    if sync.sync_following_users:
        tasks.append("following_users")
    if sync.sync_following_novels:
        tasks.append("following_novels")
    if sync.sync_subscribed_series:
        tasks.append("subscribed_series")

    return tasks


def task_label(task_type: str) -> str:
    if task_type.startswith("user_backup:"):
        user_id = task_type.split(":", 1)[1]
        return f"用户 {user_id} 全量备份"

    return _TASK_LABELS.get(task_type, task_type)


def merge_stats(total: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    partial = task_outcome(total) == 'partial' or task_outcome(update) == 'partial'
    for key, value in update.items():
        current = total.get(key)
        if key.startswith("rescue_catalog_"):
            total[key] = value
        elif _is_addable_number(current) and _is_addable_number(value):
            total[key] = current + value
        else:
            total[key] = value

    if partial and task_outcome(total) != 'partial':
        total['partial_result'] = True
    return total


def _merge_saved_negative_preferences(profile: dict[str, Any], old_profile: dict[str, Any]) -> dict[str, Any]:
    """保留手工设置；上轮由静音表派生的标签仅从本轮静音表重新生成。"""
    old_neg = (old_profile or {}).get("negative_preferences") or {}
    new_neg = dict((profile or {}).get("negative_preferences") or {})
    derived = set(old_neg.get("mute_derived_tags") or [])
    manual = [tag for tag in old_neg.get("excluded_tags") or [] if tag not in derived]
    new_neg["mute_derived_tags"] = [tag for tag in new_neg.get("excluded_tags") or [] if tag not in manual]
    tags: list[str] = []
    for tag in manual + list(new_neg.get("excluded_tags") or []):
        text = str(tag).strip()
        if text and text not in tags:
            tags.append(text)
    new_neg["excluded_tags"] = tags
    for key in ("excluded_keywords", "avoid_themes"):
        old_vals = [str(item).strip() for item in (old_neg.get(key) or []) if str(item).strip()]
        if old_vals:
            new_neg[key] = old_vals
    merged = dict(profile or {})
    merged["negative_preferences"] = new_neg
    return merged


def _run_preference_analyze_task(settings: Any, context: dict[str, Any]) -> dict[str, Any]:
    """Phase 7.6 / 增量重构: 偏好分析长任务。

    增量累加: 每次只分析未处理的小说,跳过已分析,从累加器重建并更新默认画像。
    手动按钮触发大批量(默认 2000 篇);定时任务每次跑少量(默认 200 篇)。
    """
    from pixiv_novel_sync.storage_db import Database, prepare_schema
    from pixiv_novel_sync.preferences import PreferenceAnalyzer
    from pixiv_novel_sync.ai.keyword_cache import refresh_keywords

    reporter = _job_reporter_from_context(context)
    stop_requested = _stop_requested_from_context(context)
    claim_finalization = context.get("claim_finalization")
    reporter.add_log("info", "=== 开始增量分析本地偏好 ===")

    db = Database(settings.storage.db_path)
    current_rebuild = None
    try:
        prepare_schema(db)
        analyzer = PreferenceAnalyzer(db)
        existing = db.get_default_preference_profile()
        params = context.get("params", {})
        scope = dict(params.get("scope", {}) or {})

        min_text_length = int(scope.get("min_text_length") or 1000)
        batch_size = int(scope.get("batch_size") or getattr(settings.sync, "preference_analyze_batch_size", 200) or 200)
        max_batches = int(scope.get("max_batches") or 10)  # 手动: 默认 10 批 ≈ 2000 篇

        # 可选: 重置后从头重算
        if params.get("reset"):
            reporter.add_log("info", "重置累加器,从头重新分析全部小说")
            db.reset_preference_accumulator()

        def progress(processed: int, remaining: int) -> None:
            # 每批结束后检查取消信号，让偏好分析任务可被中断
            if stop_requested():
                raise InterruptedError("Task stopped by user")
            reporter.add_log("info", f"已分析 {processed} 篇 (本次), 剩余约 {remaining} 篇待分析")

        if params.get("mode") == "current_archive":
            from pixiv_novel_sync.preference_statistics import CurrentArchiveRebuild
            current_rebuild = CurrentArchiveRebuild(
                db, min_text_length=min_text_length, expected_generation=params.get("expected_generation"),
                stop_requested=stop_requested)
            result, rebuilt = current_rebuild.prepare(progress)
        else:
            result = analyzer.analyze_incremental(
                batch_size=batch_size, max_batches=max_batches, min_text_length=min_text_length, progress=progress)
            rebuilt = analyzer.rebuild_profile_from_accumulator()
        stats = rebuilt.get("stats") or {}
        old_stats = (existing or {}).get("stats") or {}
        fresh_scope = params.get("reset") or result.get("scope_changed")
        result.update(refresh_keywords(
            settings.storage.db_path, stats, {} if fresh_scope else old_stats,
            has_new=bool(result.get("processed_this_run")), stop_requested=stop_requested, reporter=reporter,
        ))

        # A14-02 修复第二处：发布默认画像是对外可见的终态副作用，与取消必须互斥。
        # 在写入前领取 FinalizationClaim——取消已接受的场合 claim 会失败，
        # 任务按 cancelled 收口，不再覆盖画像。
        if stop_requested is not None and stop_requested():
            raise InterruptedError("Task stopped by user")
        if claim_finalization is not None and not claim_finalization():
            raise InterruptedError("Task stopped by user")

        rebuilt["stats"] = stats

        def kept_text(key: str, default: str) -> str:
            if key in params:
                return params[key]
            if existing and existing.get(key) not in (None, ""):
                return existing[key]
            return default

        # 更新单一默认画像(不存在则创建)。名字和说明只在本次参数显式给出时覆盖。
        profile_payload = {
            "name": kept_text("name", "本地偏好画像"),
            "description": kept_text("description", "基于本地归档小说增量统计生成"),
            "source_scope": rebuilt["source_scope"],
            "stats": rebuilt["stats"],
            "is_default": True,
        }
        with db.transaction() as conn:
            if db.get_default_preference_profile() != existing:
                raise ValueError("默认画像在分析期间已变化，保留原内容，请重新运行")
            rebuilt["profile"] = _merge_saved_negative_preferences(
                analyzer.build_profile(stats), (existing or {}).get("profile") or {},
            )
            profile_payload["profile"] = rebuilt["profile"]
            if current_rebuild is not None:
                current_rebuild.publish(conn)
            if existing:
                profile_id = int(existing["id"])
                if any(existing.get(key) != value for key, value in profile_payload.items()):
                    db.update_preference_profile(profile_id, profile_payload)
                    action = "更新"
                else:
                    action = "沿用"
            else:
                profile_id = db.create_preference_profile(profile_payload)
                action = "创建"

        positive_tags = (rebuilt.get("profile") or {}).get("positive_preferences", {}).get("tags", [])
        reporter.add_log(
            "success",
            f"分析完成: {action} profile #{profile_id}, 本次处理 {result['processed_this_run']} 篇, "
            f"累计已分析 {result['analyzed_total']} 篇, 剩余 {result['remaining']} 篇, "
            f"发现 {len(positive_tags)} 个偏好标签"
            + ("  [全部分析完成]" if result["done"] else ""),
        )
        return {"profile_id": profile_id, **result, **rebuilt}
    finally:
        if current_rebuild is not None:
            current_rebuild.close()
        db.close()


def _run_recommendation_run_task(settings: Any, context: dict[str, Any]) -> dict[str, Any]:
    """Phase 7.6: 推荐运行长任务"""
    from pixiv_novel_sync.storage_db import Database, prepare_schema
    from pixiv_novel_sync.recommendations import RECOMMENDATION_BACKLOG_LIMIT, RecommendationService

    reporter = _job_reporter_from_context(context)
    stop_requested = _stop_requested_from_context(context)
    reporter.add_log("info", "=== 开始生成推荐 ===")

    db = Database(settings.storage.db_path)
    try:
        prepare_schema(db)
        from .models import JobSource
        job = context.get("job")
        options = {}
        if job is not None and job.spec.source == JobSource.SCHEDULER:
            if stop_requested():
                raise InterruptedError("Task stopped by user")
            profile = db.get_default_preference_profile()
            if not profile:
                raise RuntimeError("需要先生成默认偏好画像")
            backlog, expired = db.recommendation_inventory(profile["id"])
            if expired:
                reporter.add_log("info", f"已归档 {expired} 条超过 14 天且无反馈的未读推荐")
            if backlog >= RECOMMENDATION_BACKLOG_LIMIT:
                reporter.add_log("info", f"待阅读推荐已有 {backlog} 条，本轮不检索")
                return {"backlog": backlog, "expired_items": expired, "skipped_reason": "recommendation_backlog", "searched": 0}
            options["scheduled_inventory"] = {"backlog": backlog, "expired_items": expired, "profile_id": profile["id"]}
        service = RecommendationService(db, settings)
        service.stop_requested = stop_requested
        params = context.get("params", {})
        profile_id = params.get("profile_id")
        search_plan = params.get("search_plan")

        def progress_callback(event_type: str, data: dict[str, Any]) -> None:
            if stop_requested():
                raise InterruptedError("Task stopped by user")
            if event_type == "phase":
                reporter.add_log("info", str(data.get("phase", "")))

        try:
            result = service.run(
                profile_id=profile_id,
                search_plan=search_plan,
                progress_callback=progress_callback,
                claim_finalization=context.get("claim_finalization"),
                **options,
            )
        except InterruptedError:
            # 用户主动取消：记录日志后向上传播，由 JobRunner 统一收口为 cancelled 终态，
            # 不再吞掉异常返回"成功"结果（否则任务日志会显示成功）。
            reporter.add_log("info", "推荐任务已停止")
            raise

        summary = result.get("stats") or {}
        # RecommendationService keeps its counters inside stats, while the
        # shared task log classifies completion from the outer task result.
        # Preserve usable recommendations and expose any incomplete search.
        task_result = dict(result)
        for key in ("backlog", "expired_items", "searched", "saved", "budget_exhausted", "network_requests",
                    "skipped_reason", "series_cache_hits", "search_ms", "series_ms", "score_ms", "publish_ms"):
            if key in summary:
                task_result[key] = summary[key]
        for key in ("incomplete", "aborted_reason", "truncated"):
            if summary.get(key):
                task_result[key] = summary[key]
        saved = int(summary.get("saved", 0))
        if any(task_result.get(key) for key in ("incomplete", "aborted_reason", "truncated")):
            reporter.add_log("warning", f"推荐部分完成: 已保留 {saved} 部小说，部分查询或候选处理未完成")
        else:
            reporter.add_log("success", f"推荐完成: 发现 {saved} 部小说")
        return task_result
    finally:
        db.close()
