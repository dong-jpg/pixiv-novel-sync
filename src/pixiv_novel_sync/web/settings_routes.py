"""管理设置页面、分区配置保存和定时任务预览。"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from flask import abort, jsonify, redirect, render_template, request

from .utils import _safe_int, _settings_to_dict, cron_next_runs, cron_runs_per_day


def _cron_preview(body):
    expr = str(body.get("cron") or "").strip()
    tz_name = str(body.get("timezone") or "UTC")
    count = max(1, min(_safe_int(body.get("count"), 5), 10))
    effective_timezone = tz_name.strip() or "UTC"
    try:
        timezone = ZoneInfo(effective_timezone)
    except Exception:
        timezone_valid = False
        effective_timezone = "UTC"
        timezone = ZoneInfo(effective_timezone)
    else:
        timezone_valid = True

    runs = cron_next_runs(expr, effective_timezone, count) if 0 < len(expr) <= 200 else None
    return {
        "timezone": tz_name,
        "timezone_valid": timezone_valid,
        "effective_timezone": effective_timezone,
        "valid": runs is not None,
        "empty": not expr,
        "falls_back_to_interval": runs is None,
        "next_runs": [datetime.fromtimestamp(run, timezone).isoformat() for run in runs or ()],
        "runs_per_day": cron_runs_per_day(expr, effective_timezone) if runs is not None else None,
    }


def register_settings_routes(app, settings_provider, save_settings, api_error):
    @app.get("/dashboard/settings")
    def dashboard_settings_page():
        return redirect("/dashboard/settings/sync")

    @app.get("/dashboard/settings/<section>")
    def dashboard_settings_section_page(section: str):
        if section not in ("sync", "models", "agents", "system"):
            abort(404)
        return render_template(f"dashboard_settings_{section}.html")

    @app.get("/api/dashboard/settings")
    def dashboard_settings():
        return jsonify(_settings_to_dict(settings_provider()))

    @app.post("/api/dashboard/settings")
    @app.put("/api/dashboard/settings/<section>", endpoint="dashboard_settings_save_section")
    def dashboard_settings_save(section: str | None = None):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return api_error('设置必须为 JSON 对象')
        try:
            saved = save_settings(payload, section=section)
        except Exception as exc:
            return api_error("保存设置失败", detail=str(exc))
        return jsonify({"ok": True, "message": "设置已保存", "sync": saved})

    @app.post("/api/dashboard/settings/cron-preview")
    def dashboard_settings_cron_preview():
        """表达式无效时仍返回 200，界面按 valid 和 empty 区分错误与间隔模式。"""
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return api_error('预览参数必须为 JSON 对象')
        return jsonify({"ok": True, "data": _cron_preview(payload)})
