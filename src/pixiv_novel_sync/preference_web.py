from __future__ import annotations

from collections.abc import Callable
from typing import Any

from flask import Flask, jsonify, render_template, request

from .recommendations import RecommendationService
from .settings import Settings
from .storage_db import Database, prepare_schema


def register_preference_routes(app: Flask, settings: Settings | Callable[[], Settings]) -> None:
    @app.after_request
    def private_preference_responses(response):
        if request.path.startswith(("/api/dashboard/preferences/", "/api/dashboard/recommendations/")):
            response.headers["Cache-Control"] = "private, no-store, no-cache, max-age=0, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    def current_settings() -> Settings:
        return settings() if callable(settings) else settings

    def ok(data: Any = None):
        return jsonify({"ok": True, "data": data})

    def fail(exc: Exception):
        return jsonify({"ok": False, "error": str(exc)}), 400

    def json_payload() -> dict[str, Any]:
        return request.get_json(silent=True) or {}

    def db() -> Database:
        instance = Database(current_settings().storage.db_path)
        prepare_schema(instance)
        return instance

    @app.get("/dashboard/preferences")
    def dashboard_preferences_page():
        return render_template(
            "dashboard_preferences.html",
            work_analysis_view=request.args.get("view") == "work-analysis",
            work_learning_view=request.args.get("view") == "learning",
        )

    @app.get("/api/dashboard/preferences/profiles")
    def list_preference_profiles():
        instance = db()
        try:
            return ok(instance.list_preference_profiles())
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.get("/api/dashboard/preferences/profiles/<int:profile_id>")
    def get_preference_profile(profile_id: int):
        instance = db()
        try:
            profile = instance.get_preference_profile(profile_id)
            if not profile:
                return jsonify({"ok": False, "error": "偏好画像不存在"}), 404
            return ok(profile)
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.get("/api/dashboard/preferences/statistics-state")
    def preference_statistics_state():
        from .storage.preference_statistics import statistics_state
        instance = db()
        try:
            return ok(statistics_state(instance.conn))
        finally:
            instance.close()

    @app.post("/api/dashboard/preferences/profiles/analyze")
    def analyze_preference_profile():
        """Phase 7.6: 改为后台job。经统一提交器写入 task_logs，纳入任务日志页。"""
        from pixiv_novel_sync.jobs.models import JobType, JobSource, JobSpec

        payload = json_payload()
        if not isinstance(payload, dict):
            return fail(ValueError("请求必须是对象"))
        mode = payload.get("mode", "incremental")
        if mode not in ("incremental", "current_archive"):
            return fail(ValueError("未知统计模式"))
        generation = payload.get("expected_generation")
        if mode == "current_archive" and (type(generation) is not int or generation < 0):
            return fail(ValueError("重算需要当前统计版本"))
        submit_shared_web_job = app.config.get("submit_shared_web_job")
        if not callable(submit_shared_web_job):
            return fail(RuntimeError("Shared job submitter not available"))

        spec = JobSpec(
            source=JobSource.WEB,
            task_types=["preference_analyze"],
            job_type=JobType.PREFERENCE_ANALYZE,
            params={
                "scope": payload.get("scope", {}),
                **({"mode": mode, "expected_generation": generation} if mode == "current_archive" else {}),
                **{key: payload[key] for key in ("name", "description") if key in payload},
                "is_default": bool(payload.get("is_default", True)),
            },
        )
        try:
            job = submit_shared_web_job(
                spec,
                current_settings(),
                task_type="preference_analyze",
                task_name="重算当前书库统计" if mode == "current_archive" else "增量分析本地偏好",
            )
        except RuntimeError as exc:
            return fail(exc)
        return ok({"job_id": job.job_id})

    @app.put("/api/dashboard/preferences/profiles/<int:profile_id>")
    def update_preference_profile(profile_id: int):
        instance = db()
        try:
            instance.update_preference_profile(profile_id, json_payload())
            return ok(instance.get_preference_profile(profile_id))
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.post("/api/dashboard/preferences/profiles/<int:profile_id>/default")
    def set_default_preference_profile(profile_id: int):
        instance = db()
        try:
            if not instance.get_preference_profile(profile_id):
                return jsonify({"ok": False, "error": "偏好画像不存在"}), 404
            instance.set_default_preference_profile(profile_id)
            return ok()
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.delete("/api/dashboard/preferences/profiles/<int:profile_id>")
    def delete_preference_profile(profile_id: int):
        instance = db()
        try:
            instance.delete_preference_profile(profile_id)
            return ok()
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.post("/api/dashboard/recommendations/search-plan")
    def build_recommendation_search_plan():
        payload = json_payload()
        instance = db()
        try:
            profile_id = payload.get("profile_id")
            profile = instance.get_preference_profile(int(profile_id)) if profile_id else instance.get_default_preference_profile()
            if not profile:
                return jsonify({"ok": False, "error": "需要先生成偏好画像"}), 400
            service = RecommendationService(instance, current_settings())
            return ok(service.build_search_plan(profile, payload.get("filters") or {}))
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.post("/api/dashboard/recommendations/run")
    def run_recommendations():
        """Phase 7.6: 改为后台job。经统一提交器写入 task_logs，纳入任务日志页。"""
        from pixiv_novel_sync.jobs.models import JobType, JobSource, JobSpec

        payload = json_payload()
        submit_shared_web_job = app.config.get("submit_shared_web_job")
        if not callable(submit_shared_web_job):
            return fail(RuntimeError("Shared job submitter not available"))

        spec = JobSpec(
            source=JobSource.WEB,
            task_types=["recommendation_run"],
            job_type=JobType.RECOMMENDATION_RUN,
            params={
                "profile_id": int(payload["profile_id"]) if payload.get("profile_id") else None,
                "search_plan": payload.get("search_plan"),
            },
        )
        try:
            job = submit_shared_web_job(
                spec,
                current_settings(),
                task_type="recommendation_run",
                task_name="生成推荐",
            )
        except RuntimeError as exc:
            return fail(exc)
        return ok({"job_id": job.job_id})

    @app.get("/api/dashboard/recommendations/items")
    def list_recommendation_items():
        instance = db()
        try:
            status = request.args.get("status") or None
            # 带 page 参数走分页信封（首页推书列表用）；不带则保持平铺数组，
            # 偏好页与 recommendations.run 的返回值依赖旧形状。
            raw_page = request.args.get("page")
            if raw_page is not None:
                page = int(raw_page)
                page_size = int(request.args.get("page_size") or 10)
                return ok(
                    instance.list_recommendation_items_paged(
                        page=page, page_size=page_size, status=status
                    )
                )
            limit = int(request.args.get("limit") or 100)
            return ok(instance.list_recommendation_items(status=status, limit=limit))
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    # 反馈类型固定枚举：与状态回写白名单一致，非法值直接 400，避免任意字符串写库
    ALLOWED_FEEDBACK_TYPES = {"interested", "dismissed", "saved", "muted"}

    @app.post("/api/dashboard/recommendations/items/<int:item_id>/feedback")
    def create_recommendation_feedback(item_id: int):
        payload = json_payload()
        instance = db()
        try:
            feedback_type = str(payload.get("feedback_type") or "").strip()
            if not feedback_type:
                return jsonify({"ok": False, "error": "缺少 feedback_type"}), 400
            if feedback_type not in ALLOWED_FEEDBACK_TYPES:
                return jsonify({
                    "ok": False,
                    "error": "feedback_type 无效，允许值: " + ", ".join(sorted(ALLOWED_FEEDBACK_TYPES)),
                }), 400
            with instance.transaction():
                item = instance.get_recommendation_item(item_id)
                if not item:
                    return jsonify({"ok": False, "error": "推荐项不存在"}), 404
                instance.create_recommendation_feedback({
                    "item_type": item["item_type"],
                    "novel_id": item.get("novel_id"),
                    "series_id": item.get("series_id"),
                    "author_id": item.get("author_id"),
                    "feedback_type": feedback_type,
                    "note": payload.get("note"),
                })
                instance.update_recommendation_item_status(item_id, feedback_type)
            return ok()
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.get("/api/dashboard/recommendations/mutes")
    def list_recommendation_mutes():
        instance = db()
        try:
            return ok(instance.list_recommendation_mutes())
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.post("/api/dashboard/recommendations/mutes")
    def create_recommendation_mute():
        payload = json_payload()
        instance = db()
        try:
            mute_type = str(payload.get("mute_type") or "").strip()
            mute_value = str(payload.get("mute_value") or "").strip()
            if mute_type not in {"author", "tag"} or not mute_value:
                return jsonify({"ok": False, "error": "屏蔽类型或值无效"}), 400
            mute_id = instance.create_recommendation_mute(mute_type, mute_value, payload.get("reason"))
            return ok({"id": mute_id})
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()

    @app.delete("/api/dashboard/recommendations/mutes/<int:mute_id>")
    def delete_recommendation_mute(mute_id: int):
        instance = db()
        try:
            instance.delete_recommendation_mute(mute_id)
            return ok()
        except Exception as exc:
            return fail(exc)
        finally:
            instance.close()
