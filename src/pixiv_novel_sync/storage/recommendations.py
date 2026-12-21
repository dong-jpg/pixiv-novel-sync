"""推荐系统相关数据库操作 Mixin"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .preference_profiles import PreferenceProfilesMixin
from .utils import _LazyNovelMembership, novel_source_url, series_source_url

SERIES_CACHE_LIMIT = 512
SERIES_CACHE_HOURS = 36


class RecommendationsMixin(PreferenceProfilesMixin):
    """推荐轮次、候选、反馈和屏蔽规则。"""

    def recommendation_inventory(self, profile_id: int, *, expiry_days: int = 14) -> tuple[int, int]:
        """归档默认画像中已过期、没有反馈的未读项，保留原行及去重依据。"""
        with self.transaction() as connection:
            expired = connection.execute(
                """
                UPDATE recommendation_items AS item SET status = 'expired'
                WHERE item.profile_id = ? AND item.status = 'new'
                  AND datetime(item.created_at) < datetime('now', '-' || ? || ' days')
                  AND NOT EXISTS (
                      SELECT 1 FROM recommendation_feedback AS feedback
                      WHERE feedback.novel_id = item.novel_id OR feedback.series_id = item.series_id
                  )
                """,
                (profile_id, max(1, int(expiry_days))),
            ).rowcount
            backlog = connection.execute(
                "SELECT count(*) FROM recommendation_items WHERE profile_id = ? AND status = 'new'",
                (profile_id,),
            ).fetchone()[0]
        return int(backlog), int(expired)

    def prune_recommendation_items(self, keep_runs: int = 30, *, profile_id: int | None = None) -> int:
        """清理旧推荐条目（P10：recommendation_items 以前随推荐轮次线性增长）。

        保守：只清「最近 keep_runs 轮都没再推到」、仍是 new、而且没有任何反馈
        （recommendation_feedback 里没有同一本 / 同一系列）的条目。用户看过、表过态的
        一条都不动。清掉的 ID 写进 recommendation_seen，「不重复推荐」照常生效。
        返回删除行数。
        """
        keep = max(1, int(keep_runs))
        with self.transaction():
            row = self.conn.execute(
                "SELECT id FROM recommendation_runs WHERE (? IS NULL OR profile_id=?) "
                "ORDER BY id DESC LIMIT 1 OFFSET ?",
                (profile_id, profile_id, keep - 1),
            ).fetchone()
            if row is None:
                return 0
            cutoff_run_id = int(row[0])
            stale = """
                FROM recommendation_items ri
                WHERE ri.run_id < ?
                  AND (? IS NULL OR ri.profile_id = ?)
                  AND ri.status = 'new'
                  AND NOT EXISTS (
                      SELECT 1 FROM recommendation_feedback f
                      WHERE (ri.novel_id IS NOT NULL AND f.novel_id = ri.novel_id)
                         OR (ri.series_id IS NOT NULL AND f.series_id = ri.series_id)
                  )
            """
            self.conn.execute(
                f"""
                INSERT OR IGNORE INTO recommendation_seen (item_type, item_id)
                SELECT 'novel', ri.novel_id {stale} AND ri.novel_id IS NOT NULL
                UNION
                SELECT 'series', ri.series_id {stale} AND ri.series_id IS NOT NULL
                """,
                (cutoff_run_id, profile_id, profile_id) * 2,
            )
            cursor = self.conn.execute(
                f"DELETE FROM recommendation_items WHERE id IN (SELECT ri.id {stale})",
                (cutoff_run_id, profile_id, profile_id),
            )
            return int(cursor.rowcount or 0)

    def cached_recommendation_series(self, owner_id: int, series_id: int) -> tuple[int, int] | None:
        row = self.conn.execute(
            """SELECT total_length,chapter_count FROM recommendation_series_cache
               WHERE owner_id=? AND series_id=? AND total_length>0 AND chapter_count>0
                 AND checked_at>datetime('now',?) AND checked_at<=CURRENT_TIMESTAMP""",
            (owner_id, series_id, f'-{SERIES_CACHE_HOURS} hours'),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def cache_recommendation_series(self, owner_id: int, series: dict[int, tuple[int, int]]) -> None:
        if not series:
            return
        with self.transaction() as connection:
            connection.executemany(
                """INSERT OR REPLACE INTO recommendation_series_cache(owner_id,series_id,total_length,chapter_count)
                   VALUES (?,?,?,?)""",
                [(owner_id, identity, length, count) for identity, (length, count) in series.items()],
            )
            connection.execute(
                """DELETE FROM recommendation_series_cache WHERE checked_at<=datetime('now',?)
                   OR checked_at>CURRENT_TIMESTAMP OR rowid IN (
                       SELECT rowid FROM recommendation_series_cache ORDER BY rowid DESC LIMIT -1 OFFSET ?
                   )""", (f'-{SERIES_CACHE_HOURS} hours', SERIES_CACHE_LIMIT),
            )

    def create_recommendation_run(self, profile_id: int, search_plan: dict[str, Any], status: str = "running") -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO recommendation_runs (profile_id, status, search_plan_json)
            VALUES (?, ?, ?)
            """,
            (profile_id, status, json.dumps(search_plan, ensure_ascii=False)),
        )
        self._commit_if_needed()
        return int(cursor.lastrowid)

    def update_recommendation_run(self, run_id: int, status: str, stats: dict[str, Any] | None = None, error_message: str | None = None) -> None:
        self.conn.execute(
            """
            UPDATE recommendation_runs
            SET status = ?, stats_json = ?, error_message = ?, finished_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (status, json.dumps(stats or {}, ensure_ascii=False), error_message, run_id),
        )
        self._commit_if_needed()

    def _row_to_recommendation_run(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for source, target in (("search_plan_json", "search_plan"), ("stats_json", "stats")):
            try:
                item[target] = json.loads(item.get(source) or "{}")
            except (TypeError, ValueError):
                item[target] = {}
            item.pop(source, None)
        return item

    def list_recommendation_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM recommendation_runs ORDER BY started_at DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [self._row_to_recommendation_run(row) for row in rows]

    def _row_to_recommendation_item(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for source, target, fallback in (("tags_json", "tags", []), ("matched_json", "matched", {})):
            try:
                item[target] = json.loads(item.get(source) or "")
            except (TypeError, ValueError):
                item[target] = fallback
            item.pop(source, None)
        try:
            risk_notes = json.loads(item.get("risk_notes_json") or "")
        except (TypeError, ValueError):
            risk_notes = []
        item["risk_notes"] = (
            [note for note in risk_notes if isinstance(note, str)]
            if isinstance(risk_notes, list)
            else []
        )
        item["x_restrict"] = int(item.get("x_restrict") or 0)
        item.pop("risk_notes_json", None)
        if item.get("item_type") == "series":
            item["source_url"] = series_source_url(item.get("series_id"))
        else:
            item["source_url"] = novel_source_url(item.get("novel_id"))
        return item

    def upsert_recommendation_item(self, data: dict[str, Any]) -> int:
        item_type = data["item_type"]
        novel_id = data.get("novel_id")
        series_id = data.get("series_id")
        values = (
            int(data["run_id"]), int(data["profile_id"]), item_type, novel_id, series_id,
            data.get("title") or "未命名", data.get("author_id"), data.get("author_name"), data.get("caption"),
            json.dumps(data.get("tags") or [], ensure_ascii=False), int(data.get("text_length") or 0),
            int(data.get("series_total_text_length") or 0), int(data.get("series_total_novels") or 0),
            int(data.get("total_bookmarks") or 0), int(data.get("total_views") or 0), float(data.get("score") or 0),
            data.get("reason"), json.dumps(data.get("matched") or {}, ensure_ascii=False), data.get("source_query"),
            int(data.get("x_restrict") or 0),
            json.dumps(data.get("risk_notes") or [], ensure_ascii=False),
            data.get("status") or "new",
        )
        existing = self.conn.execute(
            """
            SELECT id FROM recommendation_items
            WHERE item_type = ? AND COALESCE(novel_id, 0) = ? AND COALESCE(series_id, 0) = ?
            """,
            (item_type, int(novel_id or 0), int(series_id or 0)),
        ).fetchone()
        if existing:
            item_id = int(existing[0])
            self.conn.execute(
                """
                UPDATE recommendation_items SET
                    run_id = ?, profile_id = ?, item_type = ?, novel_id = ?, series_id = ?, title = ?,
                    author_id = ?, author_name = ?, caption = ?, tags_json = ?, text_length = ?,
                    series_total_text_length = ?, series_total_novels = ?, total_bookmarks = ?, total_views = ?,
                    score = ?, reason = ?, matched_json = ?, source_query = ?, x_restrict = ?,
                    risk_notes_json = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                values[:-1] + (item_id,),
            )
        else:
            cursor = self.conn.execute(
                """
                INSERT INTO recommendation_items (
                    run_id, profile_id, item_type, novel_id, series_id, title, author_id, author_name,
                    caption, tags_json, text_length, series_total_text_length, series_total_novels,
                    total_bookmarks, total_views, score, reason, matched_json, source_query,
                    x_restrict, risk_notes_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
            item_id = int(cursor.lastrowid)
        self._commit_if_needed()
        return item_id

    @staticmethod
    def _recommendation_status_filter(status: str | None) -> tuple[str, list[Any]]:
        if status:
            return " WHERE status = ?", [status]
        return " WHERE status NOT IN ('dismissed', 'muted', 'expired')", []

    def list_recommendation_items(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        where_sql, params = self._recommendation_status_filter(status)
        sql = f"SELECT * FROM recommendation_items{where_sql} ORDER BY score DESC, updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_recommendation_item(row) for row in rows]

    def list_recommendation_items_paged(
        self,
        page: int = 1,
        page_size: int = 10,
        status: str | None = None,
    ) -> dict[str, Any]:
        """按「最新一轮推书在前」分页返回推荐结果。

        排序键是 run_id 而不是 created_at / updated_at：同一本书被新一轮重推时
        upsert 会刷新 run_id 与 updated_at，而 created_at 停在首次入库；反馈操作
        （update_recommendation_item_status）也会刷 updated_at，拿它排序会让一条
        被点过「不感兴趣」的老结果跳回第一页。run_id 只随推书轮次变化，
        「最新一轮的结果整体排最前、轮内按分数」正是首页想要的语义。
        """
        where_sql, params = self._recommendation_status_filter(status)
        normalized_size = max(1, min(int(page_size), 50))
        with self.read_transaction() as connection:
            total = int(connection.execute(
                f"SELECT COUNT(*) FROM recommendation_items{where_sql}", params
            ).fetchone()[0])
            total_pages = max((total + normalized_size - 1) // normalized_size, 1)
            normalized_page = min(max(1, int(page)), total_pages)
            rows = connection.execute(
                f"SELECT * FROM recommendation_items{where_sql} "
                "ORDER BY run_id DESC, score DESC, id DESC LIMIT ? OFFSET ?",
                (*params, normalized_size, (normalized_page - 1) * normalized_size),
            ).fetchall()
        return {
            "items": [self._row_to_recommendation_item(row) for row in rows],
            "page": normalized_page,
            "page_size": normalized_size,
            "total": total,
            "total_pages": total_pages,
        }

    def get_recent_recommendation_items(self, limit: int = 100, status: str | None = None) -> list[dict[str, Any]]:
        """获取最近推荐项目用于相似度检测"""
        return self.list_recommendation_items(status=status, limit=limit)

    def get_recommendation_item(self, item_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM recommendation_items WHERE id = ?",
            (int(item_id),),
        ).fetchone()
        return self._row_to_recommendation_item(row) if row else None

    def update_recommendation_item_status(self, item_id: int, status: str) -> None:
        self.conn.execute("UPDATE recommendation_items SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?", (status, item_id))
        self._commit_if_needed()

    def create_recommendation_feedback(self, data: dict[str, Any]) -> int:
        cursor = self.conn.execute(
            """
            INSERT INTO recommendation_feedback (item_type, novel_id, series_id, author_id, feedback_type, note)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (data["item_type"], data.get("novel_id"), data.get("series_id"), data.get("author_id"), data["feedback_type"], data.get("note")),
        )
        self._commit_if_needed()
        return int(cursor.lastrowid)

    def list_recommendation_mutes(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM recommendation_mutes ORDER BY created_at DESC").fetchall()
        return [dict(row) for row in rows]

    def create_recommendation_mute(self, mute_type: str, mute_value: str, reason: str | None = None) -> int:
        self.conn.execute(
            """
            INSERT INTO recommendation_mutes (mute_type, mute_value, reason)
            VALUES (?, ?, ?)
            ON CONFLICT(mute_type, mute_value) DO UPDATE SET reason = excluded.reason
            """,
            (mute_type, mute_value, reason),
        )
        if mute_type == "author" and str(mute_value).isdigit():
            self.conn.execute(
                """
                UPDATE recommendation_items
                SET status = 'muted', updated_at = CURRENT_TIMESTAMP
                WHERE author_id = ? AND status = 'new'
                """,
                (int(mute_value),),
            )
        row = self.conn.execute(
            "SELECT id FROM recommendation_mutes WHERE mute_type = ? AND mute_value = ?",
            (mute_type, mute_value),
        ).fetchone()
        self._commit_if_needed()
        return int(row[0])

    def delete_recommendation_mute(self, mute_id: int) -> None:
        with self.transaction() as connection:
            mute = connection.execute(
                "SELECT mute_type, mute_value FROM recommendation_mutes WHERE id = ?", (mute_id,)
            ).fetchone()
            if not mute:
                return
            connection.execute("DELETE FROM recommendation_mutes WHERE id = ?", (mute_id,))
            if mute["mute_type"] != "tag":
                return
            tag = mute["mute_value"]
            for item in self.list_preference_profiles():
                profile = item["profile"]
                if not isinstance(profile, dict):
                    continue
                negative = profile.get("negative_preferences") or {}
                if not isinstance(negative, dict) or tag not in (negative.get("mute_derived_tags") or []):
                    continue
                for field in ("excluded_tags", "mute_derived_tags"):
                    negative[field] = [value for value in negative.get(field, []) if value != tag]
                self.update_preference_profile(item["id"], {"profile": profile})

    def get_recommendation_filter_state(self) -> dict[str, Any]:
        # 5.3: archived 判断走主键索引 EXISTS 惰性查询,不再 SELECT 全表灌进内存。
        # recommendation_items 量级小(通常几百条),保留 set 即可。
        archived_ids = _LazyNovelMembership(
            self.conn, "SELECT 1 FROM novels WHERE novel_id = ? LIMIT 1"
        )
        recommended_ids = {int(row[0]) for row in self.conn.execute("SELECT novel_id FROM recommendation_items WHERE novel_id IS NOT NULL").fetchall()}
        # 被 prune_recommendation_items 清掉的旧条目：ID 留在 recommendation_seen，照样算「推荐过」
        recommended_ids |= {
            int(row[0])
            for row in self.conn.execute(
                "SELECT item_id FROM recommendation_seen WHERE item_type = 'novel'"
            ).fetchall()
        }
        dismissed_ids = {int(row[0]) for row in self.conn.execute("SELECT novel_id FROM recommendation_items WHERE novel_id IS NOT NULL AND status IN ('dismissed', 'muted')").fetchall()}
        # 独立的反馈记录(recommendation_feedback)同样计入排除:
        # item 可能被后续 run 覆盖回 new,但 dismissed 反馈是用户明确表态,必须持续生效
        dismissed_ids |= {
            int(row[0])
            for row in self.conn.execute(
                "SELECT novel_id FROM recommendation_feedback WHERE novel_id IS NOT NULL AND feedback_type IN ('dismissed', 'muted')"
            ).fetchall()
        }
        recommended_series_ids = {
            int(row[0])
            for row in self.conn.execute(
                "SELECT series_id FROM recommendation_items WHERE series_id IS NOT NULL"
                " UNION SELECT item_id FROM recommendation_seen WHERE item_type = 'series'"
            ).fetchall()
        }
        dismissed_series_ids = {
            int(row[0])
            for row in self.conn.execute(
                """
                SELECT series_id FROM recommendation_items
                WHERE series_id IS NOT NULL AND status IN ('dismissed', 'muted')
                """
            ).fetchall()
        }
        # 系列同理并入 feedback 表中的 dismissed/muted 记录
        dismissed_series_ids |= {
            int(row[0])
            for row in self.conn.execute(
                "SELECT series_id FROM recommendation_feedback WHERE series_id IS NOT NULL AND feedback_type IN ('dismissed', 'muted')"
            ).fetchall()
        }
        mutes = self.list_recommendation_mutes()
        return {
            "archived_novel_ids": archived_ids,
            "recommended_novel_ids": recommended_ids,
            "dismissed_novel_ids": dismissed_ids,
            "recommended_series_ids": recommended_series_ids,
            "dismissed_series_ids": dismissed_series_ids,
            "muted_authors": {str(item["mute_value"]) for item in mutes if item["mute_type"] == "author"},
            "muted_tags": {str(item["mute_value"]) for item in mutes if item["mute_type"] == "tag"},
        }
