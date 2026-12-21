from __future__ import annotations

import sqlite3
from typing import Any

from .reading_progress import _utc
from .utils import escape_fts_query, series_source_url

# 与 novels 一致：unknown 表示本次检查没拿到可信结果，不得覆盖已有状态
UNKNOWN_STATUS = "unknown"


class SeriesMixin:
    """系列数据管理 Mixin"""

    # 从基类访问的属性
    conn: sqlite3.Connection
    _lock: Any
    _commit_if_needed: Any

    def ensure_archived_series(self, series_id: int, title: str, user_id: int) -> None:
        self.conn.execute(
            """INSERT INTO series(series_id,title,user_id,total_novels,is_subscribed,source_url)
            VALUES(?,?,?,0,0,?) ON CONFLICT(series_id) DO UPDATE SET
            title=CASE WHEN series.title='' THEN excluded.title ELSE series.title END""",
            (series_id, title, user_id, series_source_url(series_id)),
        )
        self._commit_if_needed()

    def upsert_series_status(self, series_id: int, status: str) -> None:
        """更新系列状态；status 为 "unknown" 时只刷新 last_checked_at，不改写 status。"""
        if status == UNKNOWN_STATUS:
            self.conn.execute(
                "UPDATE series SET last_confirmed_at=coalesce(last_confirmed_at,last_checked_at,'1970-01-01'), "
                "last_checked_at = CURRENT_TIMESTAMP WHERE series_id = ?",
                (series_id,),
            )
        else:
            self.conn.execute(
                "UPDATE series SET status = ?, last_confirmed_at = CURRENT_TIMESTAMP, last_checked_at = CURRENT_TIMESTAMP WHERE series_id = ?",
                (status, series_id),
            )
        self._commit_if_needed()

    def upsert_subscribed_series(self, series_id: int, title: str, description: str, user_id: int, cover_url: str | None, total_novels: int = 0) -> None:
        self.conn.execute(
            """
            INSERT INTO series (series_id, title, description, user_id, cover_url, total_novels, source_url, is_subscribed, last_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP)
            ON CONFLICT(series_id) DO UPDATE SET
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE series.title END,
                description = CASE WHEN excluded.description != '' THEN excluded.description ELSE series.description END,
                user_id = CASE WHEN excluded.user_id != 0 THEN excluded.user_id ELSE series.user_id END,
                cover_url = CASE
                    WHEN excluded.cover_url IS NOT NULL AND excluded.cover_url != ''
                    THEN excluded.cover_url ELSE series.cover_url END,
                total_novels = CASE WHEN excluded.total_novels > 0 THEN excluded.total_novels ELSE series.total_novels END,
                -- source_url 由主键 series_id 唯一确定，COALESCE 只补历史遗留空值。
                source_url = COALESCE(series.source_url, excluded.source_url),
                is_subscribed = 1,
                last_seen_at = CURRENT_TIMESTAMP
            """,
            (series_id, title, description, user_id, cover_url, total_novels, series_source_url(series_id)),
        )
        self._commit_if_needed()

    def rescue_series_signature(self, series_id):
        row = self.conn.execute("""SELECT s.title,s.description,s.user_id,s.cover_url,s.total_novels,
            s.is_subscribed,s.status,u.name FROM series s LEFT JOIN users u USING(user_id)
            WHERE s.series_id=?""", (series_id,)).fetchone()
        return tuple(row) if row else None

    def repair_blank_series_titles(self) -> int:
        """用已归档小说的系列信息修复空标题，避免追更列表显示未命名系列。"""
        cursor = self.conn.execute(
            """
            UPDATE series
            SET title = COALESCE(
                    NULLIF((
                        SELECT json_extract(n.raw_json, '$.series.title')
                        FROM novels n
                        WHERE n.series_id = series.series_id
                          AND json_valid(n.raw_json)
                          AND json_extract(n.raw_json, '$.series.title') IS NOT NULL
                          AND json_extract(n.raw_json, '$.series.title') != ''
                        ORDER BY n.create_date ASC
                        LIMIT 1
                    ), ''),
                    NULLIF((
                        SELECT MIN(n.title)
                        FROM novels n
                        WHERE n.series_id = series.series_id
                          AND n.title IS NOT NULL
                          AND n.title != ''
                    ), '')
                )
            WHERE (title IS NULL OR title = '')
              AND EXISTS (SELECT 1 FROM novels n WHERE n.series_id = series.series_id)
            """
        )
        self._commit_if_needed()
        return cursor.rowcount if cursor.rowcount is not None else 0

    def get_series_detail(self, series_id: int) -> dict[str, Any] | None:
        from ..sync.series_inventory import observed_order

        series_row = self.conn.execute(
            "SELECT * FROM series WHERE series_id = ?", (series_id,)
        ).fetchone()
        rows = self.conn.execute(
            """
            SELECT n.novel_id, n.user_id, n.series_id, n.title, n.caption, n.visible,
                   n.restrict_value, n.x_restrict, n.text_length, n.total_bookmarks,
                   n.total_views, n.cover_url, n.tags_json, n.create_date, n.meta_hash,
                   n.source_url, n.archive_dir, n.first_seen_at, n.last_seen_at, n.status,
                   n.last_checked_at, n.last_confirmed_at, coalesce(fa.failures,0) AS fetch_fail_count,
                   fa.retry_at AS fetch_fail_until, coalesce(rp.progress,0) AS reading_progress,
                   coalesce(rp.status,'unread') AS reading_status, coalesce(rp.version,0) AS reading_version,
                   rp.is_reset AS reading_is_reset, coalesce(rp.last_read_at,rp.updated_at) AS last_read_at,
                   u.name AS author_name
            FROM novels n
            LEFT JOIN users u ON u.user_id = n.user_id
            LEFT JOIN novel_fetch_attempts fa ON fa.novel_id=n.novel_id
            LEFT JOIN reading_progress rp ON rp.novel_id=n.novel_id
            WHERE n.series_id = ?
            ORDER BY n.create_date, n.novel_id
            """,
            (series_id,),
        )
        novels = [dict(row, reading_is_reset=bool(row['reading_is_reset']), last_read_at=_utc(row['last_read_at']))
                  for row in rows]
        if series_row is None:
            if not novels:
                return None
            first = novels[0]
            series_info = {
                "series_id": series_id,
                "title": first["title"] or f"系列 {series_id}",
                "description": "",
                "user_id": first["user_id"],
                "author_name": first["author_name"] or "未知",
                "cover_url": first["cover_url"],
            }
        else:
            series_info = dict(series_row)
            if not series_info.get("title") and novels:
                series_info["title"] = novels[0]["title"]
        if not series_info.get("cover_url"):
            series_info["cover_url"] = next((row["cover_url"] for row in novels if row["cover_url"]), None)
        series_info["expected_count"] = series_info.get("total_novels") or None
        order = {novel_id: index for index, novel_id in enumerate(observed_order(self.conn, series_id))}
        series_info["inventory_observed"] = bool(order)
        if order:
            novels.sort(key=lambda row: order.get(row["novel_id"], len(order)))
        series_info["novels"] = novels
        series_info["total_novels"] = len(novels)
        series_info["total_text_length"] = sum(row["text_length"] or 0 for row in novels)
        return series_info

    def list_following_series(self, page: int = 1, page_size: int = 10,
                             search: str = "", sort: str = "") -> dict[str, Any]:
        """获取订阅的系列列表"""
        page = max(page, 1)
        page_size = max(page_size, 1)

        where_clauses: list[str] = ["se.is_subscribed = 1"]
        params_count: list[Any] = []
        if search:
            # 章节全文子查询走 rowid（== novel_id）：novel_id 是 UNINDEXED 列，
            # SELECT novel_id 只能全表扫描 FTS 索引（0.22 秒 vs 0.002 秒）。
            where_clauses.append(
                """(se.title LIKE ? OR (
                   (se.title IS NULL OR se.title = '') AND EXISTS (
                     SELECT 1 FROM novels n0 WHERE n0.series_id = se.series_id AND n0.novel_id IN (SELECT rowid FROM novel_fts WHERE novel_fts MATCH ?)
                   )
                   ) OR u.name LIKE ?)"""
            )
            search_pattern = f"%{search}%"
            params_count.extend([search_pattern, escape_fts_query(search), search_pattern])

        where_sql = " AND ".join(where_clauses)
        total = int(
            self.conn.execute(
                f"SELECT COUNT(*) FROM series se LEFT JOIN users AS u ON u.user_id = se.user_id WHERE {where_sql}",
                params_count,
            ).fetchone()[0]
        )
        total_pages = max((total + page_size - 1) // page_size, 1)
        page = min(page, total_pages)
        offset = (page - 1) * page_size

        order_sql = "se.last_seen_at DESC, se.series_id DESC"
        if sort == "updated_desc":
            order_sql = "se.last_seen_at DESC, se.series_id DESC"
        elif sort == "bookmarks_desc":
            # Phase 5.5: 子查询改JOIN预聚合消除N+1
            order_sql = "COALESCE(agg.total_bookmarks, 0) DESC, se.series_id DESC"
        elif sort == "views_desc":
            # Phase 5.5: 子查询改JOIN预聚合消除N+1
            order_sql = "COALESCE(agg.total_views, 0) DESC, se.series_id DESC"

        params_query: list[Any] = []
        if search:
            search_pattern = f"%{search}%"
            params_query.extend([search_pattern, escape_fts_query(search), search_pattern])
        params_query.extend([page_size, offset])

        # Phase 5.5: 预聚合避免ORDER BY子查询
        aggregation_join = ""
        if sort in ("bookmarks_desc", "views_desc"):
            aggregation_join = """
            LEFT JOIN (
                SELECT series_id,
                       SUM(total_bookmarks) AS total_bookmarks,
                       SUM(total_views) AS total_views
                FROM novels
                GROUP BY series_id
            ) agg ON agg.series_id = se.series_id
            """

        rows = self.conn.execute(
            f"""
            SELECT
                se.series_id,
                CASE WHEN se.title IS NOT NULL AND se.title != '' THEN se.title
                     ELSE (SELECT MIN(n.title) FROM novels n WHERE n.series_id = se.series_id)
                END AS series_title,
                se.description AS series_description,
                se.user_id,
                u.name AS author_name,
                CASE WHEN se.cover_url IS NOT NULL AND se.cover_url != '' THEN se.cover_url
                     ELSE (SELECT n2.cover_url FROM novels n2 WHERE n2.series_id = se.series_id AND n2.cover_url IS NOT NULL AND n2.cover_url != '' LIMIT 1)
                END AS cover_url,
                u.raw_json AS author_raw_json,
                se.total_novels AS chapter_count,
                se.last_seen_at AS last_updated,
                COALESCE((SELECT SUM(n.text_length) FROM novels n WHERE n.series_id = se.series_id), 0) AS total_text_length
            FROM series se
            LEFT JOIN users AS u ON u.user_id = se.user_id
            {aggregation_join}
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            params_query,
        ).fetchall()
        items = [dict(row) for row in rows]
        # 6.7: 提取作者头像，前端字段名是 author_avatar_url
        for item in items:
            raw_json = item.pop("author_raw_json", None)
            if raw_json:
                from ..storage_db import Database
                item["author_avatar_url"] = Database._extract_user_avatar(Database._load_raw_json(raw_json))
            else:
                item["author_avatar_url"] = None
        return {
            "items": items,
            "page": page, "page_size": page_size,
            "total": total, "total_pages": total_pages, "category": "following",
        }

    def delete_series(self, series_id: int) -> list[int]:
        """删除系列（不删除小说，只解除关联）"""
        from .connection import DatabaseConnection
        # 使用基类的 transaction 方法
        with DatabaseConnection.transaction(self):
            affected_rows = self.conn.execute(
                """
                SELECT novel_id
                FROM (
                    SELECT novel_id
                    FROM novels
                    WHERE series_id = ?
                    UNION
                    SELECT novel_id
                    FROM rescue_catalog_memberships
                    WHERE series_id = ?
                    UNION
                    SELECT item_id AS novel_id
                    FROM rescue_catalog
                    WHERE item_type = 'novel' AND series_id = ?
                )
                ORDER BY novel_id
                """,
                (series_id, series_id, series_id),
            ).fetchall()
            affected_chapter_ids = [int(row["novel_id"]) for row in affected_rows]
            catalog_keys = {("series", int(series_id))}
            catalog_keys.update(
                ("novel", novel_id)
                for novel_id in affected_chapter_ids
            )
            self.conn.executemany(
                "DELETE FROM rescue_catalog_sources WHERE item_type = ? AND item_id = ?",
                sorted(catalog_keys),
            )
            self.conn.executemany(
                "DELETE FROM rescue_catalog WHERE item_type = ? AND item_id = ?",
                sorted(catalog_keys),
            )
            self.conn.execute("UPDATE novels SET series_id = NULL WHERE series_id = ?", (series_id,))
            self.conn.execute(
                "DELETE FROM rescue_catalog_memberships WHERE series_id = ?",
                (series_id,),
            )
            self.conn.execute("DELETE FROM recommendation_items WHERE item_type = 'series' AND series_id = ?", (series_id,))
            self.conn.execute("DELETE FROM recommendation_feedback WHERE series_id = ?", (series_id,))
            self.conn.execute("DELETE FROM pending_deletions WHERE item_type = 'series' AND item_id = ? AND status != 'confirmed'", (series_id,))
            self.conn.execute(
                "DELETE FROM rescue_overrides WHERE item_type = 'series' AND item_id = ?",
                (series_id,),
            )
            self.conn.execute("DELETE FROM series WHERE series_id = ?", (series_id,))
        return affected_chapter_ids

    def get_series_ids_for_status_check(self, limit: int | None = None) -> list[int]:
        """按 last_checked_at 升序返回待状态检查的系列 ID（从未检查过的排最前）。

        与 ``get_novel_ids_for_status_check`` / ``get_users_for_status_check`` 同一套
        轮转语义。按 series_id 固定排序会在每轮熔断中止时饿死队尾，
        因此不能用固定 ID 顺序代替轮转时间。
        """
        sql = (
            "SELECT series_id FROM series "
            "ORDER BY last_checked_at, series_id"
        )
        params: tuple[Any, ...] = ()
        if limit is not None and int(limit) > 0:
            sql += " LIMIT ?"
            params = (int(limit),)
        rows = self.conn.execute(sql, params).fetchall()
        return [row[0] for row in rows]

    def get_known_missing_series_ids(self) -> set[int]:
        """返回数据库里已经标记为 deleted/suspended 的系列 ID 集合。

        给 series_status 的「连续大量 deleted」熔断做去噪，与小说侧的
        ``get_known_missing_novel_ids`` 同一语义：Pixiv 再次确认一个本来就是
        deleted 的系列，是一致的结论而不是「限流伪装成不存在」的证据。生产事故
        （2026-11）：45 个已删系列按 last_checked_at 聚集成连续块，每轮复查都凑满
        30 连触发 suspicious_missing_streak 假熔断——中止点在 278/279（99%），
        基本跑完的整轮被打成黄色。
        """
        rows = self.conn.execute(
            "SELECT series_id FROM series WHERE status IN ('deleted', 'suspended')"
        ).fetchall()
        return {int(row[0]) for row in rows}
