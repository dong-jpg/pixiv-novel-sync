"""本地统计偏好画像和增量词项存储。"""
from __future__ import annotations

import json
import sqlite3
from typing import Any


class PreferenceProfilesMixin:
    def _row_to_preference_profile(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for source, target, fallback in (
            ("source_scope_json", "source_scope", {}),
            ("stats_json", "stats", {}),
            ("profile_json", "profile", {}),
        ):
            try:
                item[target] = json.loads(item.get(source) or "")
            except (TypeError, ValueError):
                item[target] = fallback
            item.pop(source, None)
        item["is_default"] = bool(item.get("is_default"))
        return item

    def list_preference_profiles(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM preference_profiles ORDER BY is_default DESC, updated_at DESC").fetchall()
        return [self._row_to_preference_profile(row) for row in rows]

    def get_preference_profile(self, profile_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM preference_profiles WHERE id = ?", (profile_id,)).fetchone()
        return self._row_to_preference_profile(row) if row else None

    def get_default_preference_profile(self) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM preference_profiles WHERE is_default = 1 ORDER BY updated_at DESC LIMIT 1").fetchone()
        return self._row_to_preference_profile(row) if row else None

    def create_preference_profile(self, data: dict[str, Any]) -> int:
        with self.transaction():
            if data.get("is_default"):
                self.conn.execute("UPDATE preference_profiles SET is_default = 0")
            cursor = self.conn.execute(
                """
                INSERT INTO preference_profiles (name, description, source_scope_json, stats_json, profile_json, is_default)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    data.get("name") or "未命名偏好画像",
                    data.get("description"),
                    json.dumps(data.get("source_scope") or {}, ensure_ascii=False),
                    json.dumps(data.get("stats") or {}, ensure_ascii=False),
                    json.dumps(data.get("profile") or {}, ensure_ascii=False),
                    1 if data.get("is_default") else 0,
                ),
            )
            return int(cursor.lastrowid)

    def update_preference_profile(self, profile_id: int, data: dict[str, Any]) -> None:
        allowed = {"name", "description", "source_scope", "stats", "profile", "is_default"}
        if not isinstance(data, dict) or not data:
            raise ValueError("画像内容不能为空")
        unknown = set(data) - allowed
        if unknown:
            raise ValueError("不能保存未知字段：" + "、".join(sorted(unknown)))
        for key in ("source_scope", "stats", "profile"):
            if key in data and not isinstance(data[key], dict):
                raise ValueError(f"{key} 必须是对象")
        fields: list[str] = []
        params: list[Any] = []
        for key in ("name", "description"):
            if key in data:
                fields.append(f"{key} = ?")
                params.append(data[key])
        for key, column in (("source_scope", "source_scope_json"), ("stats", "stats_json"), ("profile", "profile_json")):
            if key in data:
                fields.append(f"{column} = ?")
                params.append(json.dumps(data[key] or {}, ensure_ascii=False))
        if "is_default" in data:
            fields.append("is_default = ?")
            params.append(1 if data["is_default"] else 0)
        if not fields:
            return
        fields.append("updated_at = CURRENT_TIMESTAMP")
        params.append(profile_id)
        with self.transaction():
            # Existence and default guards must use the same write snapshot as
            # the update: a concurrently deleted target must not clear the
            # remaining default profile before an UPDATE that affects no rows.
            current = self.get_preference_profile(profile_id)
            if current is None:
                raise ValueError("偏好画像不存在")
            if "is_default" in data and not data["is_default"] and current.get("is_default"):
                others = self.conn.execute(
                    "SELECT COUNT(*) FROM preference_profiles WHERE is_default = 1 AND id != ?",
                    (profile_id,),
                ).fetchone()[0]
                if int(others) == 0:
                    raise ValueError("不能取消唯一的默认画像")
            if data.get("is_default"):
                self.conn.execute("UPDATE preference_profiles SET is_default = 0 WHERE id != ?", (profile_id,))
            self.conn.execute(f"UPDATE preference_profiles SET {', '.join(fields)} WHERE id = ?", params)

    def set_default_preference_profile(self, profile_id: int) -> None:
        with self.transaction():
            if self.get_preference_profile(profile_id) is None:
                raise ValueError("偏好画像不存在")
            self.conn.execute("UPDATE preference_profiles SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END", (profile_id,))

    def delete_preference_profile(self, profile_id: int) -> None:
        self.conn.execute("DELETE FROM preference_profiles WHERE id = ?", (profile_id,))
        self._commit_if_needed()

    _PREFERENCE_SOURCE_SQL = """
        SELECT n.novel_id, n.title, n.caption, n.user_id, n.series_id, n.text_length,
               n.total_bookmarks, n.total_views, n.tags_json, n.x_restrict, n.create_date,
               u.name AS author_name, nt.text_raw,
               (SELECT GROUP_CONCAT(s.source_type) FROM sources s WHERE s.novel_id = n.novel_id) AS source_types
        FROM novels n
        JOIN novel_texts nt ON nt.novel_id = n.novel_id
        LEFT JOIN users u ON u.user_id = n.user_id
        WHERE n.text_length >= ? AND nt.has_content = 1
    """

    def fetch_preference_source_rows(self, min_text_length: int = 1000, limit: int = 0) -> list[dict[str, Any]]:
        sql = self._PREFERENCE_SOURCE_SQL + " ORDER BY n.total_bookmarks DESC, n.text_length DESC, n.novel_id"
        params: list[Any] = [int(min_text_length)]
        if limit > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def fetch_unanalyzed_preference_rows(self, min_text_length: int = 1000, batch_size: int = 200) -> list[dict[str, Any]]:
        """取一批尚未分析的小说(含正文),用于增量累加。只加载 batch_size 篇，避免 OOM。"""
        sql = self._PREFERENCE_SOURCE_SQL + """
            AND NOT EXISTS (SELECT 1 FROM preference_analyzed_novels a WHERE a.novel_id = n.novel_id)
            ORDER BY n.novel_id
            LIMIT ?
        """
        rows = self.conn.execute(sql, [int(min_text_length), max(1, int(batch_size))]).fetchall()
        return [dict(row) for row in rows]

    def count_unanalyzed_preference_rows(self, min_text_length: int = 1000) -> int:
        """统计尚未分析的合格小说数量(进度用)。"""
        row = self.conn.execute(
            """
            SELECT COUNT(*) FROM novels n
            JOIN novel_texts nt ON nt.novel_id = n.novel_id
            WHERE n.text_length >= ?
              AND nt.has_content = 1
              AND NOT EXISTS (SELECT 1 FROM preference_analyzed_novels a WHERE a.novel_id = n.novel_id)
            """,
            [int(min_text_length)],
        ).fetchone()
        return int(row[0]) if row else 0

    def count_analyzed_preference_rows(self) -> int:
        """已分析小说数量。"""
        row = self.conn.execute("SELECT COUNT(*) FROM preference_analyzed_novels").fetchone()
        return int(row[0]) if row else 0

    def get_preference_accumulator(self) -> dict[str, Any]:
        """读取累加器标量状态(不存在则返回零值结构)。"""
        row = self.conn.execute("SELECT * FROM preference_accumulator WHERE id = 1").fetchone()
        if not row:
            return {
                "novel_count": 0, "series_novel_count": 0, "total_chars": 0,
                "length_buckets": {}, "source_dist": {}, "x_restrict_dist": {},
                "min_text_length": 1000,
            }
        item = dict(row)
        return {
            "novel_count": int(item.get("novel_count") or 0),
            "series_novel_count": int(item.get("series_novel_count") or 0),
            "total_chars": int(item.get("total_chars") or 0),
            "length_buckets": self._loads_dict(item.get("length_buckets_json")),
            "source_dist": self._loads_dict(item.get("source_dist_json")),
            "x_restrict_dist": self._loads_dict(item.get("x_restrict_dist_json")),
            "min_text_length": int(item.get("min_text_length") or 1000),
        }

    def _loads_dict(self, raw: Any) -> dict[str, Any]:
        try:
            data = json.loads(raw or "{}")
            return data if isinstance(data, dict) else {}
        except (TypeError, ValueError):
            return {}

    def top_preference_terms(self, term_type: str, limit: int) -> list[dict[str, Any]]:
        """读取某类词项的 top-N(重建画像用)。"""
        rows = self.conn.execute(
            "SELECT term AS name, count FROM preference_term_counts WHERE term_type = ? ORDER BY count DESC, term ASC LIMIT ?",
            (term_type, max(1, int(limit))),
        ).fetchall()
        return [{"name": r["name"], "count": int(r["count"])} for r in rows]

    def merge_preference_batch(
        self,
        term_deltas: dict[str, dict[str, int]],
        scalar_deltas: dict[str, Any],
        analyzed_ids: list[int],
        min_text_length: int,
    ) -> None:
        """单事务合并一批分析结果: UPSERT 词项计数 + 累加标量 + 记录已分析小说。"""
        with self.transaction():
            self.prepare_preference_accumulator_scope(min_text_length)
            # 1. UPSERT 词项计数
            for term_type, counter in term_deltas.items():
                if not counter:
                    continue
                # P14：按主键 (term_type, term) 的顺序写入，B 树按页顺序推进，
                # 不再随机跳页（合成库 28 万键并入 35 万行 157 s → 82 s）。
                self.conn.executemany(
                    """
                    INSERT INTO preference_term_counts (term_type, term, count)
                    VALUES (?, ?, ?)
                    ON CONFLICT(term_type, term) DO UPDATE SET count = count + excluded.count
                    """,
                    sorted((term_type, term, int(delta)) for term, delta in counter.items()),
                )

            # 2. 累加标量(读-改-写;累加器单行)
            cur = self.get_preference_accumulator()
            new_length = self._merge_count_dict(cur["length_buckets"], scalar_deltas.get("length_buckets", {}))
            new_source = self._merge_count_dict(cur["source_dist"], scalar_deltas.get("source_dist", {}))
            new_xrestrict = self._merge_count_dict(cur["x_restrict_dist"], scalar_deltas.get("x_restrict_dist", {}))
            self.conn.execute(
                """
                UPDATE preference_accumulator
                SET novel_count = novel_count + ?,
                    series_novel_count = series_novel_count + ?,
                    total_chars = total_chars + ?,
                    length_buckets_json = ?,
                    source_dist_json = ?,
                    x_restrict_dist_json = ?,
                    min_text_length = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = 1
                """,
                (
                    int(scalar_deltas.get("novel_count", 0)),
                    int(scalar_deltas.get("series_novel_count", 0)),
                    int(scalar_deltas.get("total_chars", 0)),
                    json.dumps(new_length, ensure_ascii=False),
                    json.dumps(new_source, ensure_ascii=False),
                    json.dumps(new_xrestrict, ensure_ascii=False),
                    int(min_text_length),
                ),
            )

            # 3. 记录已分析小说(去重)
            if analyzed_ids:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO preference_analyzed_novels (novel_id) VALUES (?)",
                    [(int(nid),) for nid in analyzed_ids],
                )
                self.conn.execute("UPDATE preference_statistics_state SET generation=generation+1,"
                                  "basis='historical',snapshot_revision=NULL WHERE id=1")

    def prepare_preference_accumulator_scope(self, min_text_length: int) -> bool:
        """选择分析范围；门槛变化时原子清空旧统计，并记录空范围。"""
        with self.transaction():
            existing = self.conn.execute(
                "SELECT min_text_length FROM preference_accumulator WHERE id = 1"
            ).fetchone()
            scope_changed = existing is not None and int(existing[0]) != int(min_text_length)
            if scope_changed:
                self.reset_preference_accumulator()
            self.conn.execute(
                """
                INSERT INTO preference_accumulator (id, novel_count, series_novel_count, total_chars,
                    length_buckets_json, source_dist_json, x_restrict_dist_json, min_text_length)
                VALUES (1, 0, 0, 0, '{}', '{}', '{}', ?)
                ON CONFLICT(id) DO NOTHING
                """,
                (int(min_text_length),),
            )
            return scope_changed

    def _merge_count_dict(self, base: dict[str, Any], delta: dict[str, Any]) -> dict[str, int]:
        out: dict[str, int] = {str(k): int(v) for k, v in (base or {}).items()}
        for k, v in (delta or {}).items():
            out[str(k)] = out.get(str(k), 0) + int(v)
        return out

    def reset_preference_accumulator(self) -> None:
        """清空累加器与已分析记录,用于从头重算。"""
        with self.transaction():
            self.conn.execute("DELETE FROM preference_term_counts")
            self.conn.execute("DELETE FROM preference_analyzed_novels")
            self.conn.execute("DELETE FROM preference_accumulator")
            self.conn.execute("UPDATE preference_statistics_state SET generation=generation+1,"
                              "basis='historical',snapshot_revision=NULL WHERE id=1")

    def prune_preference_term_noise(
        self,
        term_types: tuple[str, ...],
        max_rows: int,
        min_count: int = 2,
        target_ratio: float = 0.7,
    ) -> int:
        """词项表超过 max_rows 时清理高基数类型里的低频词，返回删除行数。

        D5：以前超过阈值后只删 count < 2，若留下的词本身就超过阈值，之后每批都会触发，
        把本批刚加的 count=1 词删掉——每批各出现一次的词永远攒不起来，画像取决于分批
        顺序。现在一次清到 max_rows × target_ratio 以下（门槛从 min_count 起逐级提高），
        留出余量让新词在之后几批里攒到 2 以上，清理变成隔一阵才发生一次。
        """
        total = int(self.conn.execute("SELECT COUNT(*) FROM preference_term_counts").fetchone()[0])
        if total <= int(max_rows):
            return 0
        target = int(int(max_rows) * float(target_ratio))
        placeholders = ",".join("?" for _ in term_types)
        deleted = 0
        threshold = max(2, int(min_count))
        with self.transaction():
            # 门槛逐级提高；32 级之后还清不到目标说明高频词本身就太多，留给下次。
            for _ in range(32):
                cursor = self.conn.execute(
                    f"DELETE FROM preference_term_counts WHERE term_type IN ({placeholders}) AND count < ?",
                    (*term_types, threshold),
                )
                removed = int(cursor.rowcount or 0)
                deleted += removed
                total -= removed
                if total <= target:
                    break
                threshold += 1
        return deleted
