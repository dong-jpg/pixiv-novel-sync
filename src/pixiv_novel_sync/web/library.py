"""书库、作者、小说和系列的只读页面与接口。"""
from __future__ import annotations

from contextlib import closing

from flask import jsonify, render_template, request

from ..illustrations import asset_urls
from ..sync.following_snapshot import known_following_members
from .utils import _safe_int


def _page() -> int:
    return max(_safe_int(request.args.get("page", 1), 1), 1)


def register_library_routes(app, settings_provider, database_factory, utf8_json):
    @app.get("/dashboard/follows")
    def dashboard_follows_page():
        return render_template("dashboard_follows.html")

    @app.get("/dashboard/novels")
    def dashboard_novels_page():
        return render_template("dashboard_novels.html")

    @app.get("/dashboard/novels/<int:novel_id>")
    def dashboard_novel_detail_page(novel_id: int):
        return render_template("dashboard_novel_detail.html", novel_id=novel_id)

    @app.get("/dashboard/series/<int:series_id>")
    def dashboard_series_detail_page(series_id: int):
        return render_template("dashboard_series_detail.html", series_id=series_id)

    @app.get("/dashboard/users/<int:user_id>")
    def dashboard_user_detail_page(user_id: int):
        return render_template("dashboard_user_detail.html", user_id=user_id)

    @app.get("/api/dashboard/follows")
    def dashboard_follows():
        settings = settings_provider()
        with closing(database_factory(settings)) as db:
            members = known_following_members(db, settings.pixiv.user_id)
            if members is None:
                return jsonify({"error": "请先同步完整关注名单"}), 409
            payload = db.list_followed_users(member_ids=set(members), page=_page(), page_size=10)
        return jsonify(payload)

    @app.get("/api/dashboard/novels")
    def dashboard_novels():
        page = _page()
        page_size = min(max(_safe_int(request.args.get("page_size", 10), 10), 1), 100)
        category = request.args.get("category", "all").strip().lower()
        search = request.args.get("search", "").strip()
        sort = request.args.get("sort", "").strip()
        if sort not in {"", "updated_desc", "bookmarks_desc", "views_desc"}:
            sort = ""
        with closing(database_factory(settings_provider())) as db:
            if category == "bookmark":
                payload = db.list_bookmark_novels(page=page, page_size=page_size, search=search, sort=sort)
            elif category == "following":
                payload = db.list_following_series(page=page, page_size=page_size, search=search, sort=sort)
            else:
                payload = db.list_recent_novels(page=page, page_size=page_size, category="all", search=search, sort=sort)
        return jsonify(payload)

    @app.get("/api/dashboard/novels/<int:novel_id>")
    def dashboard_novel_detail(novel_id: int):
        with closing(database_factory(settings_provider())) as db:
            payload = db.get_novel_detail(novel_id, for_reader=True)
            if payload is not None:
                payload["illustrations"] = asset_urls(db, novel_id)
                payload["rescue"] = db.evaluate_rescue_novel(novel_id)
        if payload is None:
            return jsonify({"error": "novel not found"}), 404
        return utf8_json(payload)

    @app.get("/api/dashboard/series/<int:series_id>")
    def dashboard_series_detail(series_id: int):
        with closing(database_factory(settings_provider())) as db:
            payload = db.get_series_detail(series_id)
            if payload is not None:
                payload["rescue"] = db.evaluate_rescue_series(series_id)
        if payload is None:
            return jsonify({"error": "series not found"}), 404
        response = jsonify(payload)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.get("/api/dashboard/users")
    def dashboard_users():
        settings = settings_provider()
        status = request.args.get("status", "all").strip().lower()
        if status not in {"all", "normal", "suspended", "cleared", "no_novels", "unknown"}:
            status = "all"
        search = request.args.get("search", "").strip()
        with closing(database_factory(settings)) as db:
            members = known_following_members(db, settings.pixiv.user_id)
            scope = request.args.get("scope", "all")
            if scope not in ("all", "following"):
                return jsonify({"error": "无效作者范围"}), 400
            if scope == "following" and members is None:
                return jsonify({"error": "请先同步完整关注名单"}), 409
            payload = db.list_users(page=_page(), page_size=12, status=status, search=search,
                                    member_ids=set(members) if scope == "following" else None)
            for item in payload["items"]:
                item["following_scopes"] = members.get(item["user_id"], []) if members is not None else None
        return jsonify(payload)

    @app.get("/api/dashboard/users/<int:user_id>")
    def dashboard_user_detail(user_id: int):
        with closing(database_factory(settings_provider())) as db:
            payload = db.get_user_detail(user_id)
        if payload is None:
            return jsonify({"error": "user not found"}), 404
        return jsonify(payload)

    @app.get("/api/dashboard/users/<int:user_id>/novels")
    def dashboard_user_novels(user_id: int):
        category = request.args.get("category", "all")
        with closing(database_factory(settings_provider())) as db:
            if category == "series":
                payload = db.list_user_series(user_id, page=_page(), page_size=10)
            else:
                payload = db.list_user_novels(user_id, page=_page(), page_size=10, category=category)
        return jsonify(payload)
