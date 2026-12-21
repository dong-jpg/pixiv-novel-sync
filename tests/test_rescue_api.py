from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pixiv_novel_sync.models import SourceRecord
from pixiv_novel_sync.storage_db import Database
from rescue_catalog_test_helpers import get_rescue_catalog_item
from pixiv_novel_sync.webapp import SettingsManager, create_app


def _seed_rescue_data(db_path: Path) -> None:
    db = Database(db_path)
    db.init_schema()
    db.conn.execute(
        "INSERT INTO users (user_id, name, raw_json) VALUES (1, '作者', '{}')"
    )
    db.conn.execute(
        """
        INSERT INTO novels (
            novel_id, user_id, title, caption, visible, restrict_value,
            x_restrict, text_length, total_bookmarks, total_views, tags_json,
            raw_json, meta_hash, status
        ) VALUES (10, 1, '救援小说', '简介', 1, 'public', 0, 2, 0, 0,
                  '["标签"]', '{"secret":"hidden"}', 'h10', 'deleted')
        """
    )
    db.conn.execute(
        "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
        "VALUES (10, '正文', 1, 't10')"
    )
    db.upsert_source(SourceRecord(10, "bookmark_public", "1"))
    db.conn.execute(
        """
        INSERT INTO novels (
            novel_id, user_id, title, visible, restrict_value, x_restrict,
            text_length, total_bookmarks, total_views, tags_json, raw_json,
            meta_hash, status
        ) VALUES (11, 1, '正常小说', 1, 'public', 0, 2, 0, 0,
                  '[]', '{}', 'h11', 'normal')
        """
    )
    db.conn.execute(
        "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
        "VALUES (11, '正常正文', 1, 't11')"
    )
    db.conn.execute(
        "INSERT INTO series (series_id, title, user_id, total_novels, status) VALUES (20, '救援系列', 1, 1, 'deleted')"
    )
    db.conn.execute(
        """
        INSERT INTO novels (
            novel_id, user_id, series_id, title, visible, restrict_value,
            x_restrict, text_length, total_bookmarks, total_views, tags_json,
            raw_json, meta_hash, status
        ) VALUES (21, 1, 20, '系列章节', 1, 'public', 0, 4, 0, 0,
                  '[]', '{}', 'h21', 'normal')
        """
    )
    db.conn.execute(
        "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
        "VALUES (21, '系列正文', 1, 't21')"
    )
    db.conn.commit()
    db.rebuild_rescue_catalog()
    db.close()


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DASHBOARD_TOKEN", raising=False)
    db_path = tmp_path / "state" / "rescue.db"
    monkeypatch.setenv("PIXIV_DB_PATH", str(db_path))
    env_path = tmp_path / ".env"
    env_path.write_text("PIXIV_REFRESH_TOKEN=test\n", encoding="utf-8")
    application = create_app(env_path=str(env_path), start_scheduler=False)
    application.config.update(TESTING=True, PIXIV_DB_PATH=str(db_path))
    _seed_rescue_data(db_path)
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def _rotate_token(client) -> str:
    response = client.post("/api/dashboard/rescue-token/rotate")
    assert response.status_code == 200
    return str(response.get_json()["data"]["token"])


@pytest.mark.parametrize("action", ["rotate", "revoke"])
def test_late_cache_fill_cannot_revive_replaced_token(app, client, monkeypatch, action) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    old_token = _rotate_token(client)
    app.extensions["rescue_token_cache"].clear()
    original = Database.get_rescue_token_record
    read_old = threading.Event()
    release = threading.Event()
    changed = threading.Event()
    reader_thread = None

    def held_read(database):
        record = original(database)
        if threading.get_ident() == reader_thread:
            read_old.set()
            assert release.wait(5)
        return record

    def lookup_old():
        nonlocal reader_thread
        reader_thread = threading.get_ident()
        return app.test_client().get(
            "/api/rescue/v1/lookup?novel_ids=10",
            headers={"Authorization": "Bearer " + old_token},
        ).status_code

    def replace_token():
        try:
            other = app.test_client()
            if action == "rotate":
                return _rotate_token(other)
            response = other.delete("/api/dashboard/rescue-token")
            assert response.status_code == 200
            return None
        finally:
            changed.set()

    monkeypatch.setattr(Database, "get_rescue_token_record", held_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(lookup_old)
        try:
            assert read_old.wait(5)
            replacing = pool.submit(replace_token)
            changed.wait(0.5)
        finally:
            release.set()
        assert reading.result(timeout=5) == 200
        new_token = replacing.result(timeout=5)

    assert client.get("/api/rescue/v1/lookup?novel_ids=10", headers={
        "Authorization": "Bearer " + old_token,
    }).status_code == 401
    if new_token:
        assert client.get("/api/rescue/v1/lookup?novel_ids=10", headers={
            "Authorization": "Bearer " + new_token,
        }).status_code == 200


def _set_catalog_refreshed_at(app, refreshed_at: str) -> None:
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.conn.execute(
            "UPDATE rescue_catalog_meta SET refreshed_at = ? WHERE singleton_id = 1",
            (refreshed_at,),
        )
        db.conn.commit()
    finally:
        db.close()


def test_dashboard_rescue_list_filters_content_kind_and_source(client) -> None:
    response = client.get(
        "/api/dashboard/rescues?content_kind=standalone&source_kind=bookmark"
    )
    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["total"] == 1
    assert [
        (item["item_type"], item["item_id"], item["content_kind"])
        for item in data["items"]
    ] == [("novel", 10, "standalone")]
    assert any(source["kind"] == "bookmark" for source in data["items"][0]["sources"])


def test_dashboard_rescue_list_returns_503_before_first_refresh(client, monkeypatch) -> None:
    monkeypatch.setattr(Database, "get_rescue_catalog_meta", lambda self: None)
    monkeypatch.setattr(
        Database,
        "rebuild_rescue_catalog",
        lambda *_args: pytest.fail("请求线程不得执行首次完整刷新"),
    )
    response = client.get("/api/dashboard/rescues")
    assert response.status_code == 503
    assert response.get_json() == {"ok": False, "error": "救援目录尚未生成"}


def test_dashboard_rescue_list_content_kind_takes_priority_over_item_type(client) -> None:
    response = client.get(
        "/api/dashboard/rescues?content_kind=standalone&item_type=series"
    )

    data = response.get_json()["data"]
    assert [(item["item_type"], item["content_kind"]) for item in data["items"]] == [
        ("novel", "standalone")
    ]
    compatible = client.get(
        "/api/dashboard/rescues?content_kind=all&item_type=series"
    ).get_json()["data"]
    assert compatible["total"] == 1
    assert [(item["item_type"], item["item_id"]) for item in compatible["items"]] == [
        ("series", 20)
    ]


def test_dashboard_rescue_list_search_preserves_unicode_casefold(app, client) -> None:
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.conn.execute(
            "UPDATE rescue_catalog SET title = 'ÄRGER 救援' "
            "WHERE item_type = 'novel' AND item_id = 10"
        )
        db.conn.commit()
    finally:
        db.close()

    response = client.get("/api/dashboard/rescues?search=ärger")

    data = response.get_json()["data"]
    assert data["total"] == 1
    assert [(item["item_type"], item["item_id"]) for item in data["items"]] == [
        ("novel", 10)
    ]


@pytest.mark.parametrize("search", ["%", "_", "\\"])
def test_dashboard_rescue_list_search_treats_sql_wildcards_as_literals(
    app,
    client,
    search,
) -> None:
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.conn.execute(
            "UPDATE rescue_catalog SET title = '符号 % _ \\ 救援' "
            "WHERE item_type = 'novel' AND item_id = 10"
        )
        db.conn.commit()
    finally:
        db.close()

    response = client.get(
        "/api/dashboard/rescues",
        query_string={"search": search},
    )

    data = response.get_json()["data"]
    assert data["total"] == 1
    assert [(item["item_type"], item["item_id"]) for item in data["items"]] == [
        ("novel", 10)
    ]


def test_dashboard_rescue_list_source_filter_keeps_all_sources(app, client) -> None:
    db_path = app.config["PIXIV_DB_PATH"]
    db = Database(Path(db_path))
    try:
        db.upsert_source(SourceRecord(10, "following_user_scan", "1"))
        db.rebuild_rescue_catalog()
    finally:
        db.close()

    response = client.get("/api/dashboard/rescues?source_kind=following_user")

    items = response.get_json()["data"]["items"]
    assert len(items) == 1
    assert [source["kind"] for source in items[0]["sources"]] == [
        "bookmark",
        "following_user",
    ]


def test_dashboard_rescue_list_returns_chinese_labels(client) -> None:
    response = client.get("/api/dashboard/rescues")

    items = response.get_json()["data"]["items"]
    by_kind = {item["content_kind"]: item for item in items}
    assert by_kind["series"]["content_kind_label"] == "系列"
    assert by_kind["standalone"]["content_kind_label"] == "独立小说"
    assert by_kind["standalone"]["sources"] == [
        {
            "kind": "bookmark",
            "label": "我的收藏",
            "user_id": None,
            "user_name": None,
        }
    ]


def test_dashboard_rescue_list_returns_series_chapter_label(app, client) -> None:
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (30, '正常系列', 1, 1, 'normal')"
        )
        db.conn.execute(
            """
            INSERT INTO novels (
                novel_id, user_id, series_id, title, visible, restrict_value,
                x_restrict, text_length, total_bookmarks, total_views, tags_json,
                raw_json, meta_hash, status
            ) VALUES (31, 1, 30, '失效单章', 1, 'public', 0, 4, 0, 0,
                      '[]', '{}', 'h31', 'deleted')
            """
        )
        db.conn.execute(
            "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
            "VALUES (31, '单章正文', 1, 't31')"
        )
        db.conn.commit()
        db.rebuild_rescue_catalog()
    finally:
        db.close()

    response = client.get("/api/dashboard/rescues?content_kind=series_chapter")

    item = response.get_json()["data"]["items"][0]
    assert item["content_kind"] == "series_chapter"
    assert item["content_kind_label"] == "系列单章"


def test_dashboard_rescue_list_orders_and_labels_all_sources(app, client) -> None:
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.conn.executemany(
            "INSERT INTO users (user_id, name, raw_json) VALUES (?, ?, '{}')",
            [(2, "A作者"), (3, "A作者"), (4, "B作者")],
        )
        for source_type, source_key in [
            ("subscribed_series", "20"),
            ("following_user_scan", "3"),
            ("following_user_scan", "2"),
            ("following_user_scan", "4"),
            ("user_backup", "1"),
            ("unexpected_source", "x"),
        ]:
            db.upsert_source(SourceRecord(10, source_type, source_key))
        db.rebuild_rescue_catalog()
    finally:
        db.close()

    item = client.get(
        "/api/dashboard/rescues?content_kind=standalone"
    ).get_json()["data"]["items"][0]

    assert item["sources"] == [
        {"kind": "bookmark", "label": "我的收藏", "user_id": None, "user_name": None},
        {"kind": "subscribed_series", "label": "我的追更", "user_id": None, "user_name": None},
        {"kind": "following_user", "label": "关注用户：A作者", "user_id": 2, "user_name": "A作者"},
        {"kind": "following_user", "label": "关注用户：A作者", "user_id": 3, "user_name": "A作者"},
        {"kind": "following_user", "label": "关注用户：B作者", "user_id": 4, "user_name": "B作者"},
        {"kind": "user_backup", "label": "用户备份：作者", "user_id": 1, "user_name": "作者"},
        {"kind": "other", "label": "其他来源", "user_id": None, "user_name": None},
    ]


def test_dashboard_rescue_list_sorts_and_paginates_catalog(app, client) -> None:
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.conn.execute(
            """
            UPDATE rescue_catalog
            SET last_checked_at = CASE item_id
                    WHEN 10 THEN '2024-02-01 00:00:00'
                    ELSE '2024-01-01 00:00:00'
                END,
                updated_at = CASE item_id
                    WHEN 10 THEN '2024-01-01 00:00:00'
                    ELSE '2024-02-01 00:00:00'
                END
            """
        )
        db.conn.commit()
    finally:
        db.close()

    first = client.get(
        "/api/dashboard/rescues?sort=updated_desc&page=1&page_size=1"
    ).get_json()["data"]
    second = client.get(
        "/api/dashboard/rescues?sort=updated_desc&page=2&page_size=1"
    ).get_json()["data"]

    assert first["total"] == 2
    assert first["total_pages"] == 2
    assert first["page"] == 1
    assert second["page"] == 2
    assert len(first["items"]) == len(second["items"]) == 1
    assert first["items"][0]["item_id"] == 20
    assert second["items"][0]["item_id"] == 10
    checked = client.get(
        "/api/dashboard/rescues?sort=checked_desc&page=1&page_size=1"
    ).get_json()["data"]
    assert checked["items"][0]["item_id"] == 10


def test_dashboard_rescue_list_reports_catalog_freshness(
    app,
    client,
    monkeypatch,
) -> None:
    fresh = client.get("/api/dashboard/rescues").get_json()["data"]
    assert fresh["refreshed_at"]
    assert fresh["stale"] is False

    floor_stale_at = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    _set_catalog_refreshed_at(app, floor_stale_at)
    floor_stale = client.get("/api/dashboard/rescues").get_json()["data"]
    assert floor_stale["refreshed_at"] == floor_stale_at
    assert floor_stale["stale"] is True
    assert floor_stale["items"]

    original_load = SettingsManager.load

    def load_with_long_intervals(self, *args, **kwargs):
        settings = original_load(self, *args, **kwargs)
        settings.sync.auto_sync_novel_status_interval_hours = 18
        settings.sync.auto_sync_series_status_interval_hours = 30
        return settings

    monkeypatch.setattr(SettingsManager, "load", load_with_long_intervals)

    fresh_at = (datetime.now(timezone.utc) - timedelta(hours=59)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    _set_catalog_refreshed_at(app, fresh_at)

    long_interval_fresh = client.get("/api/dashboard/rescues").get_json()["data"]
    assert long_interval_fresh["refreshed_at"] == fresh_at
    assert long_interval_fresh["stale"] is False
    assert long_interval_fresh["items"]

    stale_at = (datetime.now(timezone.utc) - timedelta(hours=61)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    _set_catalog_refreshed_at(app, stale_at)

    stale = client.get("/api/dashboard/rescues").get_json()["data"]
    assert stale["refreshed_at"] == stale_at
    assert stale["stale"] is True
    assert stale["items"] == long_interval_fresh["items"]


@pytest.mark.parametrize(
    "query",
    ["content_kind=novel", "source_kind=other"],
)
def test_dashboard_rescue_list_rejects_invalid_catalog_filters(client, query) -> None:
    response = client.get(f"/api/dashboard/rescues?{query}")

    assert response.status_code == 400
    assert response.get_json()["ok"] is False


@pytest.mark.parametrize("action", ["put", "delete"])
def test_dashboard_rescue_override_refreshes_item_without_full_rebuild(
    client,
    monkeypatch,
    action,
) -> None:
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        Database,
        "refresh_rescue_item",
        lambda self, item_type, item_id: calls.append((item_type, item_id)) or {},
    )
    monkeypatch.setattr(
        Database,
        "rebuild_rescue_catalog",
        lambda *_args: pytest.fail("纠错接口不得执行全量目录刷新"),
    )

    if action == "put":
        response = client.put(
            "/api/dashboard/rescue-overrides/novel/10",
            json={"action": "exclude"},
        )
    else:
        response = client.delete("/api/dashboard/rescue-overrides/novel/10")

    assert response.status_code == 200
    assert calls == [("novel", 10)]


@pytest.mark.parametrize("action", ["put", "delete"])
def test_dashboard_rescue_override_keeps_change_when_incremental_refresh_fails(
    app,
    client,
    monkeypatch,
    caplog,
    action,
) -> None:
    db_path = Path(app.config["PIXIV_DB_PATH"])
    if action == "delete":
        db = Database(db_path)
        try:
            db.set_rescue_override("novel", 10, "exclude", "待删除")
        finally:
            db.close()

    def fail_refresh(self, item_type: str, item_id: int):
        raise RuntimeError("refresh boom")

    monkeypatch.setattr(Database, "refresh_rescue_item", fail_refresh)

    with caplog.at_level(logging.ERROR, logger="pixiv_novel_sync.rescue_web"):
        if action == "put":
            response = client.put(
                "/api/dashboard/rescue-overrides/novel/10",
                json={"action": "exclude", "note": "保留纠错"},
            )
        else:
            response = client.delete("/api/dashboard/rescue-overrides/novel/10")

    assert response.status_code == 500
    db = Database(db_path)
    try:
        override = db.get_rescue_override("novel", 10)
    finally:
        db.close()
    if action == "put":
        assert override is not None
        assert override["action"] == "exclude"
        assert override["note"] == "保留纠错"
    else:
        assert override is None
    assert "救援纠错已保存，但目录增量刷新失败" in caplog.text


def test_rescue_public_api_requires_bearer_token(client) -> None:
    response = client.get("/api/rescue/v1/novels/10")

    assert response.status_code == 401
    assert "Bearer" in response.headers["WWW-Authenticate"]


def test_rescue_public_api_rejects_query_token(client) -> None:
    response = client.get("/api/rescue/v1/novels/10?token=secret")

    assert response.status_code == 401


def test_rescue_public_api_uses_rescue_auth_for_non_local_request(client) -> None:
    response = client.get(
        "/api/rescue/v1/novels/10",
        environ_base={"REMOTE_ADDR": "203.0.113.10"},
    )

    assert response.status_code == 401
    assert "Bearer" in response.headers["WWW-Authenticate"]


def test_dashboard_rotates_single_active_token(client) -> None:
    first = client.post("/api/dashboard/rescue-token/rotate")
    assert first.headers["Cache-Control"] == "no-store"
    old_token = str(first.get_json()["data"]["token"])
    new_token = _rotate_token(client)

    assert old_token != new_token
    assert client.get(
        "/api/rescue/v1/novels/10",
        headers={"Authorization": f"Bearer {old_token}"},
    ).status_code == 401
    assert client.get(
        "/api/rescue/v1/novels/10",
        headers={"Authorization": f"Bearer {new_token}"},
    ).status_code == 200

    status = client.get("/api/dashboard/rescue-token/status").get_json()["data"]
    assert status["configured"] is True
    assert status["token_prefix"].startswith("rsq_")
    assert "token" not in status
    assert "token_hash" not in status

    status_response = client.get("/api/dashboard/rescue-token/status")
    assert status_response.headers["Cache-Control"] == "no-store"


def test_rescue_novel_response_uses_field_whitelist_and_security_headers(client) -> None:
    token = _rotate_token(client)
    response = client.get(
        "/api/rescue/v1/novels/10",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    data = response.get_json()["data"]
    assert data["novel_id"] == 10
    assert data["text_raw"] == "正文"
    assert data["source_notice"] == "内容来自私人备份，并非 Pixiv 官方恢复"
    assert "raw_json" not in data
    assert "local_path" not in data
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Robots-Tag"] == "noindex, nofollow, noarchive"


def test_rescue_public_api_hides_normal_private_novel(client) -> None:
    token = _rotate_token(client)
    response = client.get(
        "/api/rescue/v1/novels/11",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 404


def test_rescue_parent_series_exposes_chapter_and_paginated_directory(client) -> None:
    token = _rotate_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    series = client.get("/api/rescue/v1/series/20", headers=headers)
    directory = client.get(
        "/api/rescue/v1/series/20/chapters?page=1&page_size=1",
        headers=headers,
    )
    chapter = client.get("/api/rescue/v1/novels/21", headers=headers)

    assert series.status_code == 200
    assert series.get_json()["data"]["rescue_state"] == "success"
    assert directory.status_code == 200
    assert directory.get_json()["data"]["items"][0]["novel_id"] == 21
    assert chapter.status_code == 200
    assert chapter.get_json()["data"]["eligibility_reason"] == "parent_series_unavailable"


def _seed_series_chapters(app) -> None:
    """给已删系列 20 再加两章（章节 21 已在基础数据里，发布时间为空 → 排第 1）。"""
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        for novel_id, status, created, text in (
            (22, "deleted", "2026-01-02T10:00:00+09:00", "第二章" * 411 + "末"),
            (23, "normal", "2026-01-03T10:00:00+09:00", "第三章" * 266 + "末末"),
        ):
            db.conn.execute(
                """
                INSERT INTO novels (
                    novel_id, user_id, series_id, title, visible, restrict_value,
                    x_restrict, text_length, total_bookmarks, total_views, tags_json,
                    raw_json, meta_hash, status, create_date
                ) VALUES (?, 1, 20, ?, 1, 'public', 1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (novel_id, f"第{novel_id - 20}章", len(text), novel_id * 10, novel_id * 100,
                 '["R-18", "设定"]', '{"is_original": true, "novel_ai_type": 1, "secret": "x"}',
                 f"h{novel_id}", status, created),
            )
            db.conn.execute(
                "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) VALUES (?, ?, 1, ?)",
                (novel_id, text, f"t{novel_id}"),
            )
        db.conn.execute(
            "INSERT INTO assets (novel_id, asset_type, remote_url, local_path, file_hash, downloaded_at) "
            "VALUES (22, 'cover', 'https://i.pximg.net/c.jpg', 'covers/22.jpg', 'f22', '2026-01-02')"
        )
        db.conn.commit()
        db.rebuild_rescue_catalog()
    finally:
        db.close()


def test_rescue_series_chapters_expose_pixiv_card_fields(app, client) -> None:
    """系列页卡片照 Pixiv：每章标签、收藏/浏览快照、原创/AI 标记、有无封面；头部总字数与更新时间。"""
    _seed_series_chapters(app)
    token = _rotate_token(client)
    response = client.get(
        "/api/rescue/v1/series/20/chapters", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200
    data = response.get_json()["data"]
    items = data["items"]
    assert [(item["novel_id"], item["chapter_number"]) for item in items] == [(21, 1), (22, 2), (23, 3)]
    second = items[1]
    assert second["tags"] == ["R-18", "设定"]
    assert (second["total_bookmarks"], second["total_views"], second["x_restrict"]) == (220, 2200, 1)
    assert second["is_original"] is True and second["ai_type"] == 1
    assert second["has_cover"] is True and items[2]["has_cover"] is False
    # 原始 JSON 不外传
    assert all("raw_json" not in item and "tags_json" not in item for item in items)
    assert data["total_text_length"] == 4 + 1234 + 800
    assert data["last_create_date"] == "2026-01-03T10:00:00+09:00"


def test_rescue_novel_exposes_stats_and_series_navigation(app, client) -> None:
    """正文页：同步时的收藏/浏览快照与原创标记；系列章节带「第几话」与上一话/下一话。"""
    _seed_series_chapters(app)
    token = _rotate_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    chapter = client.get("/api/rescue/v1/novels/22", headers=headers).get_json()["data"]
    assert (chapter["total_bookmarks"], chapter["total_views"]) == (220, 2200)
    assert chapter["is_original"] is True and chapter["ai_type"] == 1
    assert chapter["series_nav"] == {
        "series_id": 20,
        "series_title": "救援系列",
        "chapter_number": 2,
        "chapter_total": 3,
        "prev": {"novel_id": 21, "title": "系列章节", "chapter_number": 1},
        "next": {"novel_id": 23, "title": "第3章", "chapter_number": 3},
    }
    first = client.get("/api/rescue/v1/novels/21", headers=headers).get_json()["data"]
    assert first["series_nav"]["prev"] is None and first["series_nav"]["next"]["novel_id"] == 22
    # 不属于系列的单篇没有系列导航；原始 JSON 不外传
    standalone = client.get("/api/rescue/v1/novels/10", headers=headers).get_json()["data"]
    assert standalone["series_nav"] is None
    assert "raw_json" not in standalone and "secret" not in str(standalone)


def _set_user_raw_json(app, raw_json: str) -> None:
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.conn.execute("UPDATE users SET raw_json = ? WHERE user_id = 1", (raw_json,))
        db.conn.commit()
    finally:
        db.close()


def test_rescue_series_list_and_lookup_expose_pixiv_series_card_fields(app, client) -> None:
    """0.12.0「拯救系列」tab 与追更列表填空照搬 Pixiv 系列卡：已备份话数、最新一话、R-18、封面、作者头像。

    章节数与最新一话只算已备份章节（has_content = 1），口径同章节目录；x_restrict 取系列内最大值。
    """
    _seed_series_chapters(app)
    _set_user_raw_json(app, '{"profile_image_urls": {"medium": "https://i.pximg.net/user-profile/img/a_170.jpg"},'
                            ' "secret": "x"}')
    token = _rotate_token(client)
    headers = {"Authorization": f"Bearer {token}"}
    expected = {
        "user_id": 1, "chapter_count": 3, "last_create_date": "2026-01-03T10:00:00+09:00",
        "latest_novel_id": 23, "x_restrict": 1, "has_cover": True,
        "author_avatar_url": "https://i.pximg.net/user-profile/img/a_170.jpg",
    }

    listed = client.get("/api/rescue/v1/series?page=1&page_size=10", headers=headers)
    assert listed.status_code == 200
    data = listed.get_json()["data"]
    assert [item["series_id"] for item in data["items"]] == [20]
    card = data["items"][0]
    assert {key: card[key] for key in expected} == expected
    assert card["expected_count"] == 1 and card["rescue_state"] == "success"

    looked_up = client.get("/api/rescue/v1/lookup?series_ids=20", headers=headers)
    assert looked_up.status_code == 200
    series = looked_up.get_json()["data"]["series"]
    assert len(series) == 1
    assert {key: series[0][key] for key in expected} == expected
    assert series[0]["expected_count"] == 1
    # 原始 JSON 不外传
    for payload in (listed.get_json(), looked_up.get_json()):
        assert "raw_json" not in str(payload) and "secret" not in str(payload)

    # 头像只放行 Pixiv 图床的 https 地址
    _set_user_raw_json(app, '{"profile_image_urls": {"medium": "http://evil.example/a.jpg"}}')
    again = client.get("/api/rescue/v1/lookup?series_ids=20", headers=headers).get_json()["data"]["series"][0]
    assert again["author_avatar_url"] is None


def test_dashboard_rescue_list_and_override_crud(client) -> None:
    listed = client.get("/api/dashboard/rescues?item_type=novel&state=success")
    assert listed.status_code == 200
    assert listed.get_json()["data"]["items"][0]["novel_id"] == 10

    excluded = client.put(
        "/api/dashboard/rescue-overrides/novel/10",
        json={"action": "exclude", "note": "仍然可访问"},
    )
    assert excluded.status_code == 200
    assert client.get(
        "/api/dashboard/rescues?item_type=novel&state=success"
    ).get_json()["data"]["items"] == []

    restored = client.delete("/api/dashboard/rescue-overrides/novel/10")
    assert restored.status_code == 200
    assert client.get(
        "/api/dashboard/rescues?item_type=novel&state=success"
    ).get_json()["data"]["items"][0]["novel_id"] == 10


def test_delete_series_route_refreshes_unbound_chapters_and_historical_parent(
    app,
    client,
    monkeypatch,
) -> None:
    db_path = Path(app.config["PIXIV_DB_PATH"])
    db = Database(db_path)
    try:
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (30, '当前系列', 1, 1, 'normal')"
        )
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (40, '历史系列', 1, 1, 'deleted')"
        )
        db.conn.execute(
            """
            INSERT INTO novels (
                novel_id, user_id, series_id, title, visible, restrict_value,
                x_restrict, text_length, total_bookmarks, total_views, tags_json,
                raw_json, meta_hash, status
            ) VALUES (31, 1, 40, '历史章节', 1, 'public', 0, 4, 0, 0,
                      '[]', '{}', 'h31', 'deleted')
            """
        )
        db.conn.execute(
            "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
            "VALUES (31, '历史正文', 1, 't31')"
        )
        db.conn.commit()
        db.rebuild_rescue_catalog()
        assert get_rescue_catalog_item(db, "series", 40) is not None
        db.conn.execute("UPDATE novels SET series_id = 30 WHERE novel_id = 31")
        db.conn.commit()
    finally:
        db.close()

    monkeypatch.setattr(
        Database,
        "rebuild_rescue_catalog",
        lambda *_args: pytest.fail("系列删除不得执行全量目录刷新"),
    )

    response = client.delete("/api/dashboard/series/30")

    assert response.status_code == 200
    db = Database(db_path)
    try:
        chapter = get_rescue_catalog_item(db, "novel", 31)
        assert chapter is not None
        assert chapter["content_kind"] == "standalone"
        assert get_rescue_catalog_item(db, "series", 40) is None
        assert db.conn.execute(
            "SELECT series_id FROM novels WHERE novel_id = 31"
        ).fetchone()[0] is None
    finally:
        db.close()


def test_delete_historical_series_route_keeps_current_chapter_and_reclassifies(
    app,
    client,
    monkeypatch,
) -> None:
    db_path = Path(app.config["PIXIV_DB_PATH"])
    db = Database(db_path)
    try:
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (30, '当前系列', 1, 1, 'normal')"
        )
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (40, '历史系列', 1, 1, 'deleted')"
        )
        db.conn.execute(
            """
            INSERT INTO novels (
                novel_id, user_id, series_id, title, visible, restrict_value,
                x_restrict, text_length, total_bookmarks, total_views, tags_json,
                raw_json, meta_hash, status
            ) VALUES (31, 1, 40, '历史章节', 1, 'public', 0, 4, 0, 0,
                      '[]', '{}', 'h31', 'deleted')
            """
        )
        db.conn.execute(
            "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
            "VALUES (31, '历史正文', 1, 't31')"
        )
        db.conn.commit()
        db.rebuild_rescue_catalog()
        db.conn.execute("UPDATE novels SET series_id = 30 WHERE novel_id = 31")
        db.conn.commit()
    finally:
        db.close()

    monkeypatch.setattr(
        Database,
        "rebuild_rescue_catalog",
        lambda *_args: pytest.fail("删除系列不得执行全量目录刷新"),
    )

    response = client.delete("/api/dashboard/series/40")

    assert response.status_code == 200
    db = Database(db_path)
    try:
        row = db.conn.execute(
            "SELECT series_id FROM novels WHERE novel_id = 31"
        ).fetchone()
        assert row is not None
        assert row["series_id"] == 30
        chapter = get_rescue_catalog_item(db, "novel", 31)
        assert chapter is not None
        assert chapter["content_kind"] == "series_chapter"
        assert get_rescue_catalog_item(db, "series", 40) is None
    finally:
        db.close()


def test_confirm_removal_keeps_independently_archived_chapters(app, client):
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.conn.execute("UPDATE novels SET series_id=20 WHERE novel_id=11")
        db.upsert_source(SourceRecord(21, "bookmark_public", "1"))
        db.upsert_source(SourceRecord(21, "subscribed_series", "20"))
        db.upsert_source(SourceRecord(11, "subscribed_series", "20"))
        db.add_pending_deletion("series", 20, "已取消追更", "救援系列", "作者", "")
        item = client.get("/api/dashboard/pending-deletions").get_json()["items"][0]
        assert (item["total_novels"], item["protected_count"], item["remove_count"]) == (2, 1, 1)
        url = f"/api/dashboard/pending-deletions/{item['id']}/confirm"
        assert client.post(url + "?remove_count=2").status_code == 409
        db.conn.execute("UPDATE novels SET meta_hash='updated' WHERE novel_id=11")
        db.conn.commit()
        assert client.post(url, query_string={"impact_revision": item["impact_revision"]}).status_code == 409
        assert db.get_pending_deletion_count() == 1
        item = db.list_pending_deletions()["items"][0]
        result = client.post(url, query_string={"impact_revision": item["impact_revision"], "remove_count": 1})
        assert result.status_code == 200
        assert result.get_json()["removed_count"] == result.get_json()["protected_count"] == 1
        assert db.get_novel_detail(11) is None
        retained = db.get_novel_detail(21)
        assert retained["series_id"] is None and retained["text_raw"] == "系列正文"
        assert [row[0] for row in db.conn.execute("SELECT source_type FROM sources WHERE novel_id=21")] == ["bookmark_public"]
        assert db.conn.execute("SELECT status FROM pending_deletions WHERE id=?", (item["id"],)).fetchone()[0] == "confirmed"
    finally:
        db.close()


def test_confirm_bookmark_only_removes_one_source(app, client):
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        db.upsert_source(SourceRecord(10, "user_backup", "1"))
        db.add_pending_deletion("novel", 10, "取消收藏", "小说", "作者", "", "bookmark_public")
        item = db.list_pending_deletions()["items"][0]
        assert item["remove_count"] == 0
        assert client.get('/api/dashboard/novels/10').get_json()['rescue']['pending_removal'] is True
        assert '仍有其他来源的作品会保留' in client.get('/dashboard/novels/10').get_data(as_text=True)
        response = client.post(f"/api/dashboard/pending-deletions/{item['id']}/confirm?remove_count=0")
        assert response.status_code == 200
        assert db.get_novel_detail(10)["text_raw"] == "正文"
        assert [row[0] for row in db.conn.execute("SELECT source_type FROM sources WHERE novel_id=10")] == ["user_backup"]
    finally:
        db.close()


@pytest.mark.parametrize('owner', ['1', None])
def test_confirm_bookmark_keeps_other_owners_and_rejects_ambiguous_legacy_records(app, client, owner):
    with Database(Path(app.config['PIXIV_DB_PATH'])) as db:
        db.upsert_source(SourceRecord(10, 'bookmark_public', '2'))
        db.add_pending_deletion('novel', 10, '取消收藏', '小说', '作者', '', 'bookmark_public', owner)
        item = db.list_pending_deletions()['items'][0]
        assert item['protected_count'] == 1 and item['remove_count'] == 0
        assert 'source_key' not in item
        url = f"/api/dashboard/pending-deletions/{item['id']}/confirm"
        db.upsert_source(SourceRecord(10, 'bookmark_public', '3'))
        assert client.post(url, query_string={'impact_revision': item['impact_revision']}).status_code == 409
        current = db.list_pending_deletions()['items'][0]
        response = client.post(url, query_string={'impact_revision': current['impact_revision']})
        assert response.status_code == (200 if owner else 409)
        assert db.get_pending_deletion_count() == (0 if owner else 1)
        assert db.get_novel_detail(10)['text_raw'] == '正文'
        keys = {row[0] for row in db.conn.execute('SELECT source_key FROM sources WHERE novel_id=10')}
        assert keys == ({'2', '3'} if owner else {'1', '2', '3'})


def test_keep_local_survives_cleanup_until_remote_returns(app, client):
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        candidate = ("novel", 10, "取消收藏", "小说", "作者", "", "bookmark_public")
        assert db.add_pending_deletion(*candidate)
        db.restore_pending_deletion_atomic(db.list_pending_deletions()["items"][0]["id"])
        db.conn.execute("UPDATE pending_deletions SET restored_at=datetime('now','-60 days')")
        db.conn.commit()
        assert db.cleanup_old_pending_deletions()["cleaned_up"] == 0
        assert '直到同步重新发现' in client.get('/dashboard/settings/system').get_data(as_text=True)
        assert not db.add_pending_deletion(*candidate)
        assert db.cleanup_stale_pending({10}, "novel") == 1
        assert db.add_pending_deletion(*candidate)
        assert db.get_pending_deletion_count() == 1
    finally:
        db.close()


def test_confirm_pending_series_consumes_delete_series_chapter_ids(
    app,
    client,
    monkeypatch,
) -> None:
    db_path = Path(app.config["PIXIV_DB_PATH"])
    db = Database(db_path)
    try:
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (50, '待删除系列', 1, 1, 'deleted')"
        )
        db.conn.execute(
            """
            INSERT INTO novels (
                novel_id, user_id, series_id, title, visible, restrict_value,
                x_restrict, text_length, total_bookmarks, total_views, tags_json,
                raw_json, meta_hash, status
            ) VALUES (51, 1, 50, '待删除章节', 1, 'public', 0, 4, 0, 0,
                      '[]', '{}', 'h51', 'deleted')
            """
        )
        db.conn.execute(
            "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
            "VALUES (51, '待删除正文', 1, 't51')"
        )
        db.add_pending_deletion("series", 50, "已取消追更", "待删除系列", "作者", "")
        deletion_id = db.conn.execute(
            "SELECT id FROM pending_deletions WHERE item_type = 'series' AND item_id = 50"
        ).fetchone()[0]
        db.conn.commit()
    finally:
        db.close()

    deleted_ids: list[int] = []
    refreshed_ids: list[int] = []
    original_delete_series = Database.delete_series
    original_refresh = Database.refresh_rescue_scope

    def capture_delete(self, series_id: int):
        result = original_delete_series(self, series_id)
        chapter = self.conn.execute(
            "SELECT series_id FROM novels WHERE novel_id = 51"
        ).fetchone()
        assert chapter is not None
        assert chapter["series_id"] is None
        deleted_ids.extend(result)
        return result

    def capture_refresh(self, series_ids=(), novel_ids=()):
        for item_id in novel_ids:
            assert self.conn.execute(
                "SELECT 1 FROM novels WHERE novel_id = ?", (item_id,)
            ).fetchone() is None
            refreshed_ids.append(int(item_id))
        return original_refresh(self, series_ids, novel_ids)

    monkeypatch.setattr(Database, "delete_series", capture_delete)
    monkeypatch.setattr(Database, "refresh_rescue_scope", capture_refresh)

    response = client.post(f"/api/dashboard/pending-deletions/{deletion_id}/confirm")

    assert response.status_code == 200
    assert deleted_ids == [51]
    assert refreshed_ids == [51]
    db = Database(db_path)
    try:
        assert db.conn.execute(
            "SELECT 1 FROM series WHERE series_id = 50"
        ).fetchone() is None
        assert db.conn.execute(
            "SELECT 1 FROM novels WHERE novel_id = 51"
        ).fetchone() is None
        assert db.conn.execute(
            "SELECT 1 FROM rescue_catalog_memberships WHERE novel_id = 51"
        ).fetchone() is None
    finally:
        db.close()


def test_confirm_pending_historical_series_does_not_delete_current_chapter(
    app,
    client,
) -> None:
    db_path = Path(app.config["PIXIV_DB_PATH"])
    db = Database(db_path)
    try:
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (30, '当前系列', 1, 1, 'normal')"
        )
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (40, '历史系列', 1, 1, 'deleted')"
        )
        db.conn.execute(
            """
            INSERT INTO novels (
                novel_id, user_id, series_id, title, visible, restrict_value,
                x_restrict, text_length, total_bookmarks, total_views, tags_json,
                raw_json, meta_hash, status
            ) VALUES (31, 1, 40, '历史章节', 1, 'public', 0, 4, 0, 0,
                      '[]', '{}', 'h31', 'deleted')
            """
        )
        db.conn.execute(
            "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
            "VALUES (31, '历史正文', 1, 't31')"
        )
        db.conn.commit()
        db.rebuild_rescue_catalog()
        db.conn.execute("UPDATE novels SET series_id = 30 WHERE novel_id = 31")
        db.conn.commit()
        db.add_pending_deletion("series", 40, "已取消追更", "历史系列", "作者", "")
        deletion_id = db.conn.execute(
            "SELECT id FROM pending_deletions WHERE item_type = 'series' AND item_id = 40"
        ).fetchone()[0]
        db.conn.commit()
    finally:
        db.close()

    response = client.post(f"/api/dashboard/pending-deletions/{deletion_id}/confirm")

    assert response.status_code == 200
    db = Database(db_path)
    try:
        row = db.conn.execute(
            "SELECT series_id FROM novels WHERE novel_id = 31"
        ).fetchone()
        assert row is not None
        assert row["series_id"] == 30
        chapter = get_rescue_catalog_item(db, "novel", 31)
        assert chapter is not None
        assert chapter["content_kind"] == "series_chapter"
        assert get_rescue_catalog_item(db, "series", 40) is None
    finally:
        db.close()


def test_delete_series_refresh_failure_rolls_back_and_can_retry(
    app,
    client,
    monkeypatch,
) -> None:
    db_path = Path(app.config["PIXIV_DB_PATH"])
    db = Database(db_path)
    try:
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (60, '可重试系列', 1, 2, 'deleted')"
        )
        for novel_id in (61, 62):
            db.conn.execute(
                """
                INSERT INTO novels (
                    novel_id, user_id, series_id, title, visible, restrict_value,
                    x_restrict, text_length, total_bookmarks, total_views, tags_json,
                    raw_json, meta_hash, status
                ) VALUES (?, 1, 60, ?, 1, 'public', 0, 4, 0, 0,
                          '[]', '{}', ?, 'deleted')
                """,
                (novel_id, f"章节 {novel_id}", f"h{novel_id}"),
            )
            db.conn.execute(
                "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
                "VALUES (?, ?, 1, ?)",
                (novel_id, f"正文 {novel_id}", f"t{novel_id}"),
            )
        db.conn.commit()
        db.rebuild_rescue_catalog()
    finally:
        db.close()

    original_refresh = Database.refresh_rescue_scope

    def fail_on_second(self, series_ids=(), novel_ids=()):
        if 62 in {int(value) for value in novel_ids}:
            raise RuntimeError("第二章刷新失败")
        return original_refresh(self, series_ids, novel_ids)

    monkeypatch.setattr(Database, "refresh_rescue_scope", fail_on_second)
    failed = client.delete("/api/dashboard/series/60")
    assert failed.status_code == 500

    db = Database(db_path)
    try:
        assert db.conn.execute(
            "SELECT 1 FROM series WHERE series_id = 60"
        ).fetchone() is not None
        assert db.conn.execute(
            "SELECT COUNT(*) FROM novels WHERE series_id = 60"
        ).fetchone()[0] == 2
        assert get_rescue_catalog_item(db, "series", 60) is not None
    finally:
        db.close()

    monkeypatch.setattr(Database, "refresh_rescue_scope", original_refresh)
    succeeded = client.delete("/api/dashboard/series/60")
    assert succeeded.status_code == 200


def test_confirm_pending_series_refresh_failure_keeps_pending_record(
    app,
    client,
    monkeypatch,
) -> None:
    db_path = Path(app.config["PIXIV_DB_PATH"])
    db = Database(db_path)
    try:
        db.conn.execute(
            "INSERT INTO series (series_id, title, user_id, total_novels, status) "
            "VALUES (70, '待确认可重试系列', 1, 1, 'deleted')"
        )
        db.conn.execute(
            """
            INSERT INTO novels (
                novel_id, user_id, series_id, title, visible, restrict_value,
                x_restrict, text_length, total_bookmarks, total_views, tags_json,
                raw_json, meta_hash, status
            ) VALUES (71, 1, 70, '待确认章节', 1, 'public', 0, 4, 0, 0,
                      '[]', '{}', 'h71', 'deleted')
            """
        )
        db.conn.execute(
            "INSERT INTO novel_texts (novel_id, text_raw, has_content, text_hash) "
            "VALUES (71, '待确认正文', 1, 't71')"
        )
        db.add_pending_deletion("series", 70, "已取消追更", "待确认可重试系列", "作者", "")
        deletion_id = db.conn.execute(
            "SELECT id FROM pending_deletions WHERE item_type = 'series' AND item_id = 70"
        ).fetchone()[0]
        db.conn.commit()
        db.rebuild_rescue_catalog()
    finally:
        db.close()

    original_refresh = Database.refresh_rescue_scope
    monkeypatch.setattr(
        Database,
        "refresh_rescue_scope",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("待确认刷新失败")),
    )

    failed = client.post(f"/api/dashboard/pending-deletions/{deletion_id}/confirm")
    assert failed.status_code == 500
    db = Database(db_path)
    try:
        row = db.conn.execute(
            "SELECT status FROM pending_deletions WHERE id = ?", (deletion_id,)
        ).fetchone()
        assert row is not None and row["status"] == "pending"
        assert db.conn.execute(
            "SELECT 1 FROM series WHERE series_id = 70"
        ).fetchone() is not None
        assert db.conn.execute(
            "SELECT 1 FROM novels WHERE novel_id = 71"
        ).fetchone() is not None
    finally:
        db.close()

    monkeypatch.setattr(Database, "refresh_rescue_scope", original_refresh)
    succeeded = client.post(f"/api/dashboard/pending-deletions/{deletion_id}/confirm")
    assert succeeded.status_code == 200


def test_dashboard_novel_detail_includes_rescue_evaluation(client) -> None:
    rescued = client.get("/api/dashboard/novels/10").get_json()
    normal = client.get("/api/dashboard/novels/11").get_json()

    assert rescued["rescue"]["rescue_state"] == "success"
    assert rescued["rescue"]["remote_status"] == "deleted"
    assert rescued["rescue"]["complete_count"] == 1
    assert rescued["rescue"]["override_action"] is None
    assert normal["rescue"]["rescue_state"] is None
    assert normal["rescue"]["remote_status"] == "normal"


def test_dashboard_novel_detail_sends_the_body_once_as_utf8(app, client) -> None:
    """回归（审查 2026-10-28 性能 P3）：详情接口同时返回 text_raw 与 text_markdown（后者是
    标题/简介 + 同一份正文），汉字还被转成 \\uXXXX，20 万字小说 2.4 MB；只发一份 UTF-8
    是 0.61 MB。阅读页只在 text_raw 为空时才用 markdown，那种情况照旧回 markdown。"""
    db = Database(Path(app.config["PIXIV_DB_PATH"]))
    try:
        body = "第一章\n" + "长篇正文。" * 2000
        db.conn.execute(
            "UPDATE novel_texts SET text_raw = ?, text_markdown = ? WHERE novel_id = 10",
            (body, "# 救援小说\n\n" + body),
        )
        db.conn.execute(
            "UPDATE novel_texts SET text_raw = '', text_markdown = '# 只有 markdown' WHERE novel_id = 11"
        )
        db.conn.commit()
    finally:
        db.close()

    response = client.get("/api/dashboard/novels/10")
    payload = response.get_json()
    assert payload["text_raw"] == body
    assert payload["text_markdown"] is None
    assert "长篇正文。".encode("utf-8") in response.data
    assert b"\\u957f" not in response.data
    assert len(response.data) < len(body.encode("utf-8")) + 4_000

    fallback = client.get("/api/dashboard/novels/11").get_json()
    assert fallback["text_markdown"] == "# 只有 markdown"


def test_rescue_lookup_deduplicates_ids_before_the_40_id_limit(client) -> None:
    """回归（审查 2026-10-28 W6）：去重拿字符串 chunk 去比 list[int]，永远不生效，
    重复 ID 会挤占 40 个的配额，返回里也会出现重复条目。"""
    token = _rotate_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    response = client.get("/api/rescue/v1/lookup?novel_ids=" + ",".join(["10"] * 41), headers=headers)

    assert response.status_code == 200
    novels = response.get_json()["data"]["novels"]
    assert [item["novel_id"] for item in novels] == [10]


def test_dashboard_series_detail_includes_rescue_coverage(client) -> None:
    detail = client.get("/api/dashboard/series/20").get_json()

    assert detail["rescue"]["rescue_state"] == "success"
    assert detail["rescue"]["expected_count"] == 1
    assert detail["rescue"]["local_count"] == 1
    assert detail["rescue"]["complete_count"] == 1
    assert detail["rescue"]["override_action"] is None


def test_dashboard_detail_reflects_manual_rescue_override(client) -> None:
    response = client.put(
        "/api/dashboard/rescue-overrides/novel/11",
        json={"action": "include", "note": "页面确认失效"},
    )

    assert response.status_code == 200
    rescue = client.get("/api/dashboard/novels/11").get_json()["rescue"]
    assert rescue["rescue_state"] == "success"
    assert rescue["override_action"] == "include"
    assert rescue["override_note"] == "页面确认失效"


def test_rescue_public_api_is_read_only(client) -> None:
    token = _rotate_token(client)
    response = client.post(
        "/api/rescue/v1/novels/10",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 405


@pytest.mark.parametrize(
    "path",
    [
        "/api/rescue/v1/novels/10",
        "/api/rescue/v1/series/20",
        "/api/rescue/v1/series/20/chapters",
    ],
)
def test_rescue_public_api_rejects_options(client, path: str) -> None:
    response = client.open(path, method="OPTIONS")

    assert response.status_code == 405
    assert "no-store" in response.headers["Cache-Control"]


def test_revoke_rescue_token_rejects_the_old_bearer(app, client) -> None:
    token = _rotate_token(client)
    revoked = client.delete("/api/dashboard/rescue-token")
    assert revoked.status_code == 200
    assert revoked.get_json()["data"]["configured"] is False
    response = client.get(
        "/api/rescue/v1/novels/10",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 401


def test_rescue_public_api_returns_429_when_limiter_rejects(app, client, monkeypatch) -> None:
    token = _rotate_token(client)
    limiter = app.extensions["rescue_rate_limiter"]
    monkeypatch.setattr(limiter, "allow", lambda _key: False)

    response = client.get(
        "/api/rescue/v1/novels/10",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 429


def test_public_rescue_prefix_bypasses_dashboard_session_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_TOKEN", "admin-secret")
    db_path = tmp_path / "secured" / "rescue.db"
    monkeypatch.setenv("PIXIV_DB_PATH", str(db_path))
    env_path = tmp_path / "secured.env"
    env_path.write_text("PIXIV_REFRESH_TOKEN=test\n", encoding="utf-8")
    secured_app = create_app(env_path=str(env_path), start_scheduler=False)
    secured_app.config.update(TESTING=True)
    secured_client = secured_app.test_client()

    response = secured_client.get("/api/rescue/v1/novels/10")

    assert response.status_code == 401
    assert "Bearer" in response.headers["WWW-Authenticate"]


def test_dashboard_rescue_override_uses_existing_csrf_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DASHBOARD_TOKEN", "admin-secret")
    db_path = tmp_path / "csrf" / "rescue.db"
    monkeypatch.setenv("PIXIV_DB_PATH", str(db_path))
    env_path = tmp_path / "csrf.env"
    env_path.write_text("PIXIV_REFRESH_TOKEN=test\n", encoding="utf-8")
    csrf_app = create_app(env_path=str(env_path), start_scheduler=False)
    csrf_app.config.update(TESTING=True)
    _seed_rescue_data(db_path)
    csrf_client = csrf_app.test_client()
    assert csrf_client.post(
        "/api/auth/login", data={"token": "admin-secret"}
    ).status_code == 302

    blocked = csrf_client.put(
        "/api/dashboard/rescue-overrides/novel/10",
        json={"action": "exclude"},
    )
    csrf_token = csrf_client.get("/api/csrf-token").get_json()["csrf_token"]
    allowed = csrf_client.put(
        "/api/dashboard/rescue-overrides/novel/10",
        json={"action": "exclude"},
        headers={"X-CSRF-Token": csrf_token},
    )

    assert blocked.status_code == 403
    assert allowed.status_code == 200


def test_public_rescue_api_redacts_database_errors(
    client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = _rotate_token(client)

    def fail_read(_self, _novel_id):
        raise RuntimeError("C:/private/archive/path")

    monkeypatch.setattr(Database, "get_rescue_novel", fail_read)
    response = client.get(
        "/api/rescue/v1/novels/10",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 500
    assert response.is_json
    assert response.get_json()["error"] == "救援内容读取失败"
    assert "private" not in response.get_data(as_text=True)
