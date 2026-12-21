"""救援目录的构建、增量刷新与来源快照。"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

from .rescue_chapters import SERIES_COVERAGE


class RescueCatalogMixin:
    _CATALOG_SOURCE_ORDER = {
        "bookmark": 0,
        "subscribed_series": 1,
        "following_user": 2,
        "user_backup": 3,
        "other": 4,
    }
    _CATALOG_COLUMNS = (
        "item_type", "item_id", "content_kind", "series_id", "title", "user_id",
        "author_name", "cover_url", "rescue_state", "remote_status",
        "eligibility_reason", "expected_count", "local_count", "complete_count",
        "last_checked_at", "updated_at", "refreshed_at",
    )

    @staticmethod
    def _row_value(row: sqlite3.Row | dict[str, Any], key: str, default: Any = None) -> Any:
        """Read a value from either sqlite3.Row or a test-friendly mapping."""
        try:
            return row[key]
        except (IndexError, KeyError):
            return default

    @classmethod
    def _normalize_source(cls, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        """Map raw source facts to the stable catalog source vocabulary."""
        raw_type = str(cls._row_value(row, "source_type", "") or "").strip()
        raw_key = str(cls._row_value(row, "source_key", "") or "").strip()

        if raw_type.startswith("bookmark_"):
            source_kind = "bookmark"
            source_key = ""
        elif raw_type == "subscribed_series":
            source_kind = "subscribed_series"
            source_key = ""
        elif raw_type == "following_user_scan":
            source_kind = "following_user"
            source_key = raw_key
        elif raw_type == "user_backup":
            source_kind = "user_backup"
            source_key = raw_key
        else:
            source_kind = "other"
            # Keep distinct unknown facts distinct while still exposing one kind.
            source_key = f"{raw_type}:{raw_key}" if raw_type or raw_key else ""

        source_user_id = cls._row_value(row, "source_user_id")
        if source_kind in {"following_user", "user_backup"}:
            try:
                source_user_id = int(source_user_id if source_user_id is not None else raw_key)
            except (TypeError, ValueError):
                source_user_id = None
            if source_user_id is not None:
                source_key = str(source_user_id)
            source_user_name = cls._row_value(row, "source_user_name")
            if source_user_name is not None:
                source_user_name = str(source_user_name).strip() or None
        else:
            source_user_id = None
            source_user_name = None

        return {
            "source_kind": source_kind,
            "source_type": raw_type or source_kind,
            "source_key": source_key,
            "source_user_id": source_user_id,
            "source_user_name": source_user_name,
        }

    @classmethod
    def _source_sort_key(cls, source: dict[str, Any]) -> tuple[Any, ...]:
        return (
            cls._CATALOG_SOURCE_ORDER.get(str(source.get("source_kind") or "other"), 99),
            str(source.get("source_user_name") or "").casefold(),
            int(source.get("source_user_id") or 0),
            str(source.get("source_key") or ""),
            str(source.get("source_type") or ""),
        )

    @staticmethod
    def _catalog_timestamp() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    # P13：全量重建时先用索引筛出可能入目录的 ID，再进聚合查询。远端没删、也没有人工
    # include 的条目在后面的 Python 判定里必然被丢掉，提前排除结果逐条不变。
    _CATALOG_SERIES_CANDIDATES_SQL = """se.series_id IN (
                SELECT series_id FROM series WHERE status = 'deleted'
                UNION
                SELECT item_id FROM rescue_overrides
                WHERE item_type = 'series' AND action = 'include'
            )"""
    _CATALOG_NOVEL_CANDIDATES_SQL = """AND n.novel_id IN (
                SELECT novel_id FROM novels WHERE status IN ('deleted', 'restricted')
                UNION
                SELECT item_id FROM rescue_overrides
                WHERE item_type = 'novel' AND action = 'include'
            )"""

    def _catalog_series_rows(
        self,
        series_ids: set[int] | None = None,
        *,
        candidates_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return eligible series snapshots using only body completeness flags."""
        normalized_ids = sorted({int(value) for value in series_ids or set()})
        if series_ids is not None and not normalized_ids:
            return []
        # 已进「待确认删除」的系列排除在外（理由同 _catalog_novel_rows）。放在 WHERE
        # 而非 HAVING：pending 是「这个系列本身」的属性，与聚合无关。人工 include 覆盖优先。
        where_clauses = [
            """(
                ro.action = 'include'
                OR NOT EXISTS (
                    SELECT 1 FROM pending_deletions pd
                    WHERE pd.item_type = 'series'
                      AND pd.item_id = se.series_id
                      AND pd.status = 'pending'
                )
            )"""
        ]
        params: tuple[str, ...] = ()
        if normalized_ids:
            where_clauses.append("se.series_id IN (SELECT value FROM json_each(?))")
            params = (json.dumps(normalized_ids),)
        if candidates_only:
            where_clauses.append(self._CATALOG_SERIES_CANDIDATES_SQL)
        where_sql = "WHERE " + " AND ".join(where_clauses)
        rows = self.conn.execute(
            f"""
            SELECT
                se.series_id,
                se.title,
                se.user_id,
                u.name AS author_name,
                COALESCE(NULLIF(se.cover_url, ''), (
                    SELECT n2.cover_url
                    FROM novels n2
                    WHERE n2.series_id = se.series_id
                      AND n2.cover_url IS NOT NULL
                      AND n2.cover_url != ''
                    ORDER BY n2.create_date ASC, n2.novel_id ASC
                    LIMIT 1
                )) AS cover_url,
                COALESCE(se.total_novels, 0) AS expected_count,
                {SERIES_COVERAGE},
                COALESCE(se.status, 'unknown') AS remote_status,
                se.last_checked_at,
                se.last_seen_at AS updated_at,
                ro.action AS override_action
            FROM series se
            LEFT JOIN users u ON u.user_id = se.user_id
            LEFT JOIN novels n ON n.series_id = se.series_id
            LEFT JOIN novel_texts nt ON nt.novel_id = n.novel_id
            LEFT JOIN rescue_overrides chapter_override
              ON chapter_override.item_type = 'novel' AND chapter_override.item_id = n.novel_id
            LEFT JOIN rescue_overrides ro
              ON ro.item_type = 'series' AND ro.item_id = se.series_id
            {where_sql}
            GROUP BY
                se.series_id, se.title, se.user_id, u.name, se.cover_url,
                se.total_novels, se.status, se.last_checked_at, se.last_seen_at,
                ro.action
            ORDER BY se.series_id
            """,
            params,
        ).fetchall()

        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            remote_status = str(data.get("remote_status") or "unknown")
            remote_unavailable = self._remote_unavailable("series", remote_status, data.get("override_action"))
            expected_count = int(data.get("expected_count") or 0)
            local_count = int(data.get("local_count") or 0)
            complete_count = int(data.get("complete_count") or 0)
            rescue_state = self._series_state(
                remote_unavailable, expected_count, local_count, complete_count, data['inventory_complete']
            )
            if rescue_state is None:
                continue
            series_id = int(data["series_id"])
            result.append(
                {
                    "item_type": "series",
                    "item_id": series_id,
                    "content_kind": "series",
                    "series_id": series_id,
                    "title": str(data.get("title") or f"系列 {series_id}"),
                    "user_id": int(data.get("user_id") or 0),
                    "author_name": str(data.get("author_name") or ""),
                    "cover_url": data.get("cover_url"),
                    "rescue_state": rescue_state,
                    "remote_status": remote_status,
                    "eligibility_reason": "series_unavailable",
                    "expected_count": expected_count if expected_count > 0 else None,
                    "local_count": local_count,
                    "complete_count": complete_count,
                    "last_checked_at": data.get("last_checked_at"),
                    "updated_at": data.get("updated_at"),
                }
            )
        return result

    def _catalog_novel_rows(
        self,
        rescue_series_ids: set[int],
        novel_ids: set[int] | None = None,
        *,
        candidates_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Return eligible standalone/chapter snapshots in one set query."""
        normalized_ids = sorted({int(value) for value in novel_ids or set()})
        if novel_ids is not None and not normalized_ids:
            return []
        filter_sql = ""
        params: tuple[str, ...] = ()
        if normalized_ids:
            filter_sql = "AND n.novel_id IN (SELECT value FROM json_each(?))"
            params = (json.dumps(normalized_ids),)
        if candidates_only:
            filter_sql = f"{filter_sql} {self._CATALOG_NOVEL_CANDIDATES_SQL}"
        rows = self.conn.execute(
            f"""
            SELECT
                n.novel_id,
                n.series_id,
                n.title,
                n.user_id,
                u.name AS author_name,
                n.cover_url,
                COALESCE(n.status, 'unknown') AS remote_status,
                n.last_checked_at,
                n.last_seen_at AS updated_at,
                ro.action AS override_action
            FROM novels n
            LEFT JOIN users u ON u.user_id = n.user_id
            JOIN novel_texts nt ON nt.novel_id = n.novel_id
            LEFT JOIN rescue_overrides ro
              ON ro.item_type = 'novel' AND ro.item_id = n.novel_id
            WHERE COALESCE(nt.has_content, 0) = 1
              AND COALESCE(ro.action, '') != 'exclude'
              AND (
                    ro.action = 'include'
                    OR COALESCE(n.status, 'unknown') IN ('deleted', 'restricted')
              )
              AND (
                    ro.action = 'include'
                    OR NOT EXISTS (
                        SELECT 1 FROM pending_deletions pd
                        WHERE pd.item_type = 'novel'
                          AND pd.item_id = n.novel_id
                          AND pd.status = 'pending'
                    )
              )
              -- 父系列进了「待确认删除」（本人取消追更）时，它的章节同样不进目录：系列条目
              -- 已被上面的系列查询排除，章节若照常放行，会以「系列单章」带着「我的追更」
              -- 来源挂进拯救页。章节自己还有收藏来源（本人单独收藏过）时保留。
              AND (
                    ro.action = 'include'
                    OR n.series_id IS NULL
                    OR NOT EXISTS (
                        SELECT 1 FROM pending_deletions pd
                        WHERE pd.item_type = 'series'
                          AND pd.item_id = n.series_id
                          AND pd.status = 'pending'
                    )
                    OR EXISTS (
                        SELECT 1 FROM sources s
                        WHERE s.novel_id = n.novel_id
                          AND s.source_type LIKE 'bookmark_%'
                    )
              )
              {filter_sql}
            ORDER BY n.novel_id
            """,
            params,
        ).fetchall()

        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            series_value = data.get("series_id")
            series_id = int(series_value) if series_value is not None else None
            if series_id is not None and series_id in rescue_series_ids:
                continue
            novel_id = int(data["novel_id"])
            result.append(
                {
                    "item_type": "novel",
                    "item_id": novel_id,
                    "content_kind": "series_chapter" if series_id is not None else "standalone",
                    "series_id": series_id,
                    "title": str(data.get("title") or f"小说 {novel_id}"),
                    "user_id": int(data.get("user_id") or 0),
                    "author_name": str(data.get("author_name") or ""),
                    "cover_url": data.get("cover_url"),
                    "rescue_state": "success",
                    "remote_status": str(data.get("remote_status") or "unknown"),
                    "eligibility_reason": "novel_unavailable",
                    "expected_count": None,
                    "local_count": 1,
                    "complete_count": 1,
                    "last_checked_at": data.get("last_checked_at"),
                    "updated_at": data.get("updated_at"),
                }
            )
        return result

    def _catalog_source_fact_rows(
        self, keys: list[tuple[str, int]] | None = None,
    ) -> list[sqlite3.Row]:
        requested = "SELECT item_type, item_id FROM rescue_catalog"
        params = ()
        if keys is not None:
            requested = "SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)"
            params = (json.dumps(keys),)
        return self.conn.execute(
                f"""
                WITH requested(item_type, item_id) AS ({requested}), source_facts AS (
                    SELECT rc.item_type, rc.item_id, s.source_type, s.source_key
                    FROM requested rc
                    JOIN sources s ON s.novel_id = rc.item_id
                    WHERE rc.item_type = 'novel'
                    UNION ALL
                    SELECT rc.item_type, rc.item_id, s.source_type, s.source_key
                    FROM requested rc
                    JOIN novels n ON n.series_id = rc.item_id
                    JOIN sources s ON s.novel_id = n.novel_id
                    WHERE rc.item_type = 'series'
                    UNION ALL
                    SELECT rc.item_type, rc.item_id, 'subscribed_series', ''
                    FROM requested rc
                    JOIN series se ON se.series_id = rc.item_id
                    WHERE rc.item_type = 'series' AND se.is_subscribed = 1
                ), facts AS (
                    SELECT *, CASE WHEN source_type IN ('following_user_scan', 'user_backup')
                              THEN CAST(source_key AS INTEGER) END AS source_user_id FROM source_facts
                )
                SELECT fact.*, u.name AS source_user_name
                FROM facts fact
                LEFT JOIN users u ON u.user_id = fact.source_user_id
                ORDER BY fact.item_type, fact.item_id, fact.source_type, fact.source_key
                """,
                params,
        ).fetchall()

    def _catalog_all_sources(self, keys: list[tuple[str, int]] | None = None) -> dict[tuple[str, int], list[dict[str, Any]]]:
        grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
        seen: set[tuple[str, int, str, str]] = set()
        for row in self._catalog_source_fact_rows(keys):
            item_type = str(row["item_type"])
            item_id = int(row["item_id"])
            source = self._normalize_source(row)
            key = (item_type, item_id, str(source["source_kind"]), str(source["source_key"]))
            if key in seen:
                continue
            seen.add(key)
            grouped.setdefault((item_type, item_id), []).append(source)
        for sources in grouped.values():
            sources.sort(key=self._source_sort_key)
        return grouped

    @classmethod
    def _catalog_row_values(
        cls,
        row: dict[str, Any],
        refreshed_at: str,
    ) -> tuple[Any, ...]:
        return tuple(
            refreshed_at if column == "refreshed_at" else row[column]
            for column in cls._CATALOG_COLUMNS
        )

    def _insert_catalog_rows(
        self,
        rows: list[dict[str, Any]],
        refreshed_at: str,
    ) -> None:
        if not rows:
            return
        columns = ", ".join(self._CATALOG_COLUMNS)
        placeholders = ", ".join("?" for _ in self._CATALOG_COLUMNS)
        self.conn.executemany(
            f"INSERT INTO rescue_catalog ({columns}) VALUES ({placeholders})",
            [self._catalog_row_values(row, refreshed_at) for row in rows],
        )

    def _insert_catalog_sources_for_rows(
        self,
        rows: list[dict[str, Any]] | list[sqlite3.Row] | None = None,
    ) -> int:
        if rows == []:
            return 0
        keys = [(row['item_type'], row['item_id']) for row in rows] if rows is not None else None
        values = [
            (
                item_type,
                item_id,
                source["source_kind"],
                source["source_type"],
                source["source_key"],
                source["source_user_id"],
                source["source_user_name"],
            )
            for (item_type, item_id), sources in self._catalog_all_sources(keys).items()
            for source in sources
        ]
        if values:
            self.conn.executemany(
                """
                INSERT INTO rescue_catalog_sources (
                    item_type, item_id, source_kind, source_type, source_key,
                    source_user_id, source_user_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
        return len(values)

    def _delete_catalog_scope(
        self,
        series_ids: set[int],
        novel_ids: set[int],
    ) -> None:
        keys = {("series", int(value)) for value in series_ids}
        keys.update(("novel", int(value)) for value in novel_ids)
        if series_ids:
            rows = self.conn.execute(
                """
                WITH scope AS (SELECT value FROM json_each(?))
                SELECT item_type, item_id
                FROM rescue_catalog
                WHERE (item_type = 'series' AND item_id IN scope)
                   OR (item_type = 'novel' AND series_id IN scope)
                """,
                (json.dumps(sorted(series_ids)),),
            ).fetchall()
            keys.update((str(row["item_type"]), int(row["item_id"])) for row in rows)
        if not keys:
            return
        values = sorted(keys)
        self.conn.executemany(
            "DELETE FROM rescue_catalog_sources WHERE item_type = ? AND item_id = ?",
            values,
        )
        self.conn.executemany(
            "DELETE FROM rescue_catalog WHERE item_type = ? AND item_id = ?",
            values,
        )

    def _catalog_novel_series_ids(self, novel_ids: set[int]) -> set[int]:
        """Return current and last-known parents for the given novels."""
        if not novel_ids:
            return set()
        rows = self.conn.execute(
            """
            WITH scope AS (SELECT value FROM json_each(?))
            SELECT series_id
            FROM novels
            WHERE novel_id IN scope AND series_id IS NOT NULL
            UNION
            SELECT series_id
            FROM rescue_catalog_memberships
            WHERE novel_id IN scope
            UNION
            SELECT series_id
            FROM rescue_catalog
            WHERE item_type = 'novel'
              AND item_id IN scope
              AND series_id IS NOT NULL
            """,
            (json.dumps(sorted(novel_ids)),),
        ).fetchall()
        return {
            int(row["series_id"])
            for row in rows
            if row["series_id"] is not None
        }

    def _rescue_novel_series_ids(self, novel_id: int) -> set[int]:
        return self._catalog_novel_series_ids({int(novel_id)})

    def _catalog_series_novel_ids(self, series_ids: set[int]) -> set[int]:
        """Return current and last-known members for the given series."""
        if not series_ids:
            return set()
        rows = self.conn.execute(
            """
            WITH scope AS (SELECT value FROM json_each(?))
            SELECT novel_id
            FROM novels
            WHERE series_id IN scope
            UNION
            SELECT novel_id
            FROM rescue_catalog_memberships
            WHERE series_id IN scope
            UNION
            SELECT item_id AS novel_id
            FROM rescue_catalog
            WHERE item_type = 'novel'
              AND series_id IN scope
            """,
            (json.dumps(sorted(series_ids)),),
        ).fetchall()
        return {int(row["novel_id"]) for row in rows}

    def _expand_catalog_scope(
        self,
        series_ids: set[int],
        novel_ids: set[int],
    ) -> None:
        """Expand current/snapshot relationships until the affected scope is stable."""
        while True:
            previous_size = (len(series_ids), len(novel_ids))
            novel_ids.update(self._catalog_series_novel_ids(series_ids))
            series_ids.update(self._catalog_novel_series_ids(novel_ids))
            if previous_size == (len(series_ids), len(novel_ids)):
                return

    def _refresh_catalog_memberships(
        self,
        series_ids: set[int],
        novel_ids: set[int],
    ) -> None:
        """Replace persisted links for the incrementally affected scope."""
        if not series_ids and not novel_ids:
            return
        if series_ids:
            self.conn.executemany(
                "DELETE FROM rescue_catalog_memberships WHERE series_id = ?",
                [(value,) for value in sorted(series_ids)],
            )
        if novel_ids:
            self.conn.executemany(
                "DELETE FROM rescue_catalog_memberships WHERE novel_id = ?",
                [(value,) for value in sorted(novel_ids)],
            )
            self.conn.execute(
                """
                INSERT INTO rescue_catalog_memberships (novel_id, series_id)
                SELECT n.novel_id, n.series_id
                FROM novels n
                JOIN series se ON se.series_id = n.series_id
                WHERE n.novel_id IN (SELECT value FROM json_each(?))
                """,
                (json.dumps(sorted(novel_ids)),),
            )

    def _replace_catalog_memberships(self) -> None:
        """在重建事务中只替换变化的归属，不在 Python 中保留全库关系集合。"""
        self.conn.execute(
            """DELETE FROM rescue_catalog_memberships AS old
               WHERE NOT EXISTS (
                   SELECT 1 FROM novels n JOIN series se ON se.series_id = n.series_id
                   WHERE n.novel_id = old.novel_id AND n.series_id = old.series_id
               )"""
        )
        self.conn.execute(
            """INSERT INTO rescue_catalog_memberships (novel_id, series_id)
               SELECT n.novel_id, n.series_id FROM novels n
               JOIN series se ON se.series_id = n.series_id
               WHERE NOT EXISTS (
                   SELECT 1 FROM rescue_catalog_memberships old WHERE old.novel_id = n.novel_id
               )"""
        )

    def _update_catalog_meta(self, refreshed_at: str, duration_ms: int) -> None:
        item_count = int(self.conn.execute("SELECT COUNT(*) FROM rescue_catalog").fetchone()[0])
        self.conn.execute(
            """
            INSERT INTO rescue_catalog_meta (
                singleton_id, refreshed_at, item_count, duration_ms
            ) VALUES (1, ?, ?, ?)
            ON CONFLICT(singleton_id) DO UPDATE SET
                refreshed_at = excluded.refreshed_at,
                item_count = excluded.item_count,
                duration_ms = excluded.duration_ms
            """,
            (refreshed_at, item_count, duration_ms),
        )

    def rebuild_rescue_catalog(self) -> dict[str, int]:
        """Build the complete rescue catalog and source snapshot atomically."""
        started = time.perf_counter()
        refreshed_at = self._catalog_timestamp()
        with self.transaction():
            # P13：先在同一事务里筛出可能入目录的 ID，再交给原来的查询，结果逐条不变。
            # 只有远端标了 deleted / restricted 或有人工 include 的条目才可能入目录；
            # 以前两条查询扫全部 novels（status 在 raw_json 之后，要读溢出页）、聚合全部
            # 系列章节，再在 Python 里丢掉九成。这仍是同一事务内的全量重建，不是增量化。
            series_rows = self._catalog_series_rows(candidates_only=True)
            rescue_series_ids = {int(row["series_id"]) for row in series_rows}
            novel_rows = self._catalog_novel_rows(rescue_series_ids, candidates_only=True)

            # Sources have a foreign key to the catalog; clear both explicitly so
            # this remains correct even for databases created before the FK pragma.
            self.conn.execute("DELETE FROM rescue_catalog_sources")
            self.conn.execute("DELETE FROM rescue_catalog")
            self._insert_catalog_rows(series_rows + novel_rows, refreshed_at)

            source_count = self._insert_catalog_sources_for_rows()

            self._replace_catalog_memberships()

            duration_ms = max(0, int((time.perf_counter() - started) * 1000))
            self._update_catalog_meta(refreshed_at, duration_ms)

        return {
            "items": len(series_rows) + len(novel_rows),
            "sources": source_count,
            "duration_ms": duration_ms,
        }

    def refresh_rescue_sources(self, novel_id: int) -> None:
        with self.transaction():
            if self.conn.execute(
                """SELECT 1 FROM novels n JOIN pending_deletions pd ON pd.item_id = n.series_id
                   WHERE n.novel_id = ? AND pd.item_type = 'series' AND pd.status = 'pending'
                   AND n.status IN ('deleted', 'restricted') AND EXISTS (
                       SELECT 1 FROM sources s WHERE s.novel_id = n.novel_id AND s.source_type LIKE 'bookmark_%'
                   ) LIMIT 1""",
                (novel_id,),
            ).fetchone():
                self.refresh_rescue_scope(novel_ids=[novel_id])
                return
            rows = self.conn.execute(
                "SELECT item_type,item_id FROM rescue_catalog WHERE (item_type='novel' AND item_id=?) "
                "OR (item_type='series' AND item_id=(SELECT series_id FROM novels WHERE novel_id=?))",
                (novel_id, novel_id),
            ).fetchall()
            self.conn.executemany(
                "DELETE FROM rescue_catalog_sources WHERE item_type=? AND item_id=?",
                [(row["item_type"], row["item_id"]) for row in rows],
            )
            self._insert_catalog_sources_for_rows(rows)

    def refresh_rescue_item(self, item_type: str, item_id: int) -> dict[str, int]:
        """Atomically rebuild one item, its parent series, and affected chapters."""
        normalized_type = self._validate_rescue_item_type(item_type)
        normalized_id = int(item_id)

        with self.transaction():
            series_ids: set[int] = set()
            novel_ids: set[int] = set()

            if normalized_type == "novel":
                novel_ids.add(normalized_id)
                series_ids.update(self._rescue_novel_series_ids(normalized_id))
            else:
                series_ids.add(normalized_id)

            return self.refresh_rescue_scope(series_ids, novel_ids)

    def refresh_rescue_scope(
        self,
        series_ids: set[int] | list[int] | tuple[int, ...] = (),
        novel_ids: set[int] | list[int] | tuple[int, ...] = (),
    ) -> dict[str, int]:
        """合并多个系列或小说的当前与历史归属，在同一事务内重建一次。"""
        series_ids = {int(value) for value in series_ids}
        novel_ids = {int(value) for value in novel_ids}
        started = time.perf_counter()
        refreshed_at = self._catalog_timestamp()

        with self.transaction():
            self._expand_catalog_scope(
                series_ids,
                novel_ids,
            )

            self._delete_catalog_scope(series_ids, novel_ids)

            existing_series_ids: set[int] = set()
            if series_ids:
                existing_rows = self.conn.execute(
                    "SELECT series_id FROM series WHERE series_id IN (SELECT value FROM json_each(?))",
                    (json.dumps(sorted(series_ids)),),
                ).fetchall()
                existing_series_ids = {
                    int(row["series_id"])
                    for row in existing_rows
                }

            rows: list[dict[str, Any]] = []
            should_rebuild = bool(novel_ids) or bool(existing_series_ids)
            if should_rebuild:
                series_rows = self._catalog_series_rows(existing_series_ids)
                rescue_series_ids = {
                    int(row["series_id"])
                    for row in series_rows
                }
                novel_rows = self._catalog_novel_rows(
                    rescue_series_ids,
                    novel_ids,
                )
                rows = series_rows + novel_rows
                self._insert_catalog_rows(rows, refreshed_at)

            source_count = self._insert_catalog_sources_for_rows(rows)
            self._refresh_catalog_memberships(series_ids, novel_ids)
            duration_ms = max(0, int((time.perf_counter() - started) * 1000))

        return {
            "items": len(rows),
            "sources": source_count,
            "duration_ms": duration_ms,
        }

    def get_rescue_catalog_meta(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT refreshed_at, item_count, duration_ms
            FROM rescue_catalog_meta
            WHERE singleton_id = 1
            """
        ).fetchone()
        return dict(row) if row else None
