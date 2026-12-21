"""手动同步、调度控制与任务预算。"""
from __future__ import annotations

from contextlib import closing
import logging

from flask import jsonify, request

from ..jobs.registry import SCHEDULER_TASK_CONFIGS, TASK_BY_KEY, TASK_LABELS
from ..work_analysis.contracts import WorkAnalysisError
from .managers import scheduler_task_log_type
from .utils import (
    _build_web_sync_job_spec,
    _job_to_dict,
    _safe_int,
    _shared_job_to_dict,
    _web_job_spec,
    cron_runs_per_day,
)


logger = logging.getLogger(__name__)


def _optional_object():
    if not request.get_data():
        return {}
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else None


def _schedule_budget(settings, history, days):
    timezone = settings.auto_sync_timezone or "UTC"
    tasks = {}
    total_estimated = 0.0
    for config in SCHEDULER_TASK_CONFIGS:
        name = config["name"]
        log_type = scheduler_task_log_type(name)
        stats = history.get(log_type, {})
        cron = str(getattr(settings, config["cron_setting"], "") or "").strip()
        interval = _safe_int(getattr(settings, config["interval_setting"], 0), 0)
        runs_per_day = cron_runs_per_day(cron, timezone) if cron else None
        cron_valid = runs_per_day is not None
        if not cron_valid and interval > 0:
            runs_per_day = round(24.0 / interval, 4)

        average = stats.get("avg_duration_seconds")
        last = stats.get("last_duration_seconds")
        reference = last if last is not None else average
        estimated = (round(runs_per_day * reference, 2)
                     if runs_per_day is not None and reference is not None else None)
        enabled = bool(getattr(settings, config["setting_check"], False))
        if enabled and estimated is not None:
            total_estimated += estimated
        tasks[name] = {
            "task_type": log_type,
            "label": TASK_LABELS[log_type],
            "enabled": enabled,
            "priority": config["priority"],
            "preemptible": config["preemptible"],
            "cron": cron,
            "cron_valid": cron_valid,
            "interval_hours": interval,
            "schedule_source": "cron" if cron_valid else "interval",
            "runs_per_day": runs_per_day,
            "runs": stats.get("runs", 0),
            "last_status": stats.get("last_status"),
            "last_started_at": stats.get("last_started_at"),
            "last_duration_seconds": last,
            "avg_duration_seconds": round(average, 2) if average is not None else None,
            "observed_daily_seconds": (round(stats["total_duration_seconds"] / days, 2)
                                       if stats.get("runs") else None),
            "estimated_daily_seconds": estimated,
        }
    return {
        "ok": True,
        "days": days,
        "timezone": timezone,
        "day_seconds": 86400,
        "tasks": tasks,
        "total_estimated_daily_seconds": round(total_estimated, 2),
        "total_duty_ratio": round(total_estimated / 86400.0, 6),
    }


def register_sync_routes(app, settings_provider, settings_manager, database_factory, api_error, submit_failure):
    coordinator = app.extensions["work_analysis_coordinator"]
    manager = app.config["job_manager"]
    scheduler = app.config["auto_sync_scheduler"]

    @app.post("/api/dashboard/sync/cancel")
    def dashboard_sync_cancel():
        payload = _optional_object()
        if payload is None or payload.keys() - {"job_id"} or set(request.args) - {"job_id"}:
            return api_error("取消参数无效")
        identifiers = request.args.getlist("job_id")
        if "job_id" in payload:
            identifiers.append(payload["job_id"])
        if identifiers:
            if any(not isinstance(value, str) or not value.strip() for value in identifiers):
                return api_error("任务 ID 无效")
            job_id = identifiers[0].strip()
            if any(value.strip() != job_id for value in identifiers[1:]):
                return api_error("任务 ID 不一致")
        else:
            current = manager.current_job()
            if current is None:
                return api_error("没有可取消的任务", 404)
            job_id = current.job_id
        try:
            accepted = coordinator.cancel_shared_job(job_id)
        except WorkAnalysisError as error:
            return api_error(error.code, error.status)
        if not accepted:
            return api_error("任务不存在、已结束，或正在收尾", 409)
        return jsonify({"ok": True, "job_id": job_id, "message": "已请求取消"})

    @app.post("/api/dashboard/sync/start")
    def dashboard_sync_start():
        settings = settings_provider()
        spec = _build_web_sync_job_spec(settings)
        try:
            job = coordinator.request_sync(spec, settings, "manual", "全量手动同步")
        except Exception as exc:
            return submit_failure(exc)
        return jsonify({"ok": True, "message": job.message, "job": _shared_job_to_dict(job)})

    @app.get("/api/dashboard/sync/status")
    def dashboard_sync_status():
        job_id = request.args.get("job_id", "").strip()
        job = manager.get_job(job_id) if job_id else manager.current_job()
        return jsonify({"job": _shared_job_to_dict(job) if job is not None else None})

    def submit_single(task, *, params=None, progress=None):
        settings = settings_provider()
        try:
            spec = _web_job_spec([task.key], params=params)
            job = coordinator.request_sync(spec, settings, task.key, task.manual_label or task.label, progress=progress)
        except Exception as exc:
            return submit_failure(exc)
        message = "任务已排队，等待共享执行槽" if job.shared_waiting else "任务已启动"
        return jsonify({"ok": True, "message": message, "job": _shared_job_to_dict(job)})

    @app.post("/api/dashboard/sync/<task_type>")
    def dashboard_sync_single(task_type: str):
        task = TASK_BY_KEY.get(task_type)
        if task is None or not task.scheduler_name:
            return api_error("不支持的任务类型")
        return submit_single(task)

    @app.post("/api/dashboard/sync/subscribed-series")
    def dashboard_sync_subscribed_series():
        payload = _optional_object()
        if payload is None or payload.keys() - {"limit"}:
            return api_error("追更参数无效")
        limit = payload.get("limit", 0)
        if isinstance(limit, str) and limit.strip().isdecimal():
            limit = _safe_int(limit, -1)
        if type(limit) is not int or limit < 0:
            return api_error("追更数量必须是非负整数")
        return submit_single(TASK_BY_KEY["subscribed_series"], params={"limit": limit},
                             progress={"series_limit": limit})

    @app.get("/api/dashboard/auto-sync/status")
    def auto_sync_status():
        status = scheduler.get_status()
        status["enabled"] = settings_provider().sync.auto_sync_enabled
        if status.get("current_task_job_id"):
            job = manager.get_job(status["current_task_job_id"])
            if job:
                status["current_job"] = _job_to_dict(job)
        return jsonify(status)

    @app.get("/api/dashboard/auto-sync/budget")
    def auto_sync_budget():
        days = max(1, min(_safe_int(request.args.get("days"), 3), 30))
        settings = settings_provider()
        try:
            with closing(database_factory(settings)) as database:
                history = database.get_task_duration_stats(days=days)
        except Exception as exc:
            logger.warning("读取调度耗时统计失败：%s", exc)
            history = {}
        return jsonify(_schedule_budget(settings.sync, history, days))

    @app.post("/api/dashboard/auto-sync/toggle")
    def auto_sync_toggle():
        enabled = (_optional_object() or {}).get("enabled")
        if type(enabled) is not bool:
            return jsonify({"error": "自动同步开关必须为布尔值"}), 400
        if settings_manager.config_path:
            settings_manager.set_auto_sync_enabled(enabled)
        else:
            settings_manager.invalidate()
        library = scheduler.library_analysis_service
        if enabled or (library is not None and library.enabled()):
            scheduler.start()
        else:
            scheduler.stop()
        return jsonify({"ok": True, "enabled": enabled})

    @app.post("/api/dashboard/auto-sync/stop-task")
    def auto_sync_stop_task():
        if scheduler.stop_current_task():
            return jsonify({"ok": True, "message": "正在停止当前任务"})
        return jsonify({"ok": False, "message": "当前没有正在执行的定时任务"})
