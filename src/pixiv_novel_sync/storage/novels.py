from __future__ import annotations

import json
from typing import Any

from ..models import AssetRecord, NovelRecord, NovelTextRecord, SourceRecord
from .utils import escape_fts_query, novel_source_url

# 状态检查拿不到可信结果时的占位状态：不允许写进 status 列覆盖已有状态
UNKNOWN_STATUS = "unknown"


class NovelsMixin:
    """小说相关数据库操作 Mixin"""

    def upsert_novel(self, record: NovelRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO novels (
                novel_id, user_id, series_id, title, caption, visible, restrict_value,
                x_restrict, text_length, total_bookmarks, total_views, cover_url,
                tags_json, create_date, raw_json, meta_hash, source_url, archive_dir
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(novel_id) DO UPDATE SET
                user_id = excluded.user_id,
                series_id = excluded.series_id,
                title = excluded.title,
                caption = excluded.caption,
                visible = excluded.visible,
                restrict_value = excluded.restrict_value,
                x_restrict = excluded.x_restrict,
                text_length = excluded.text_length,
                total_bookmarks = excluded.total_bookmarks,
                total_views = excluded.total_views,
                cover_url = excluded.cover_url,
                tags_json = excluded.tags_json,
                create_date = excluded.create_date,
                raw_json = excluded.raw_json,
                meta_hash = excluded.meta_hash,
                -- source_url 由主键 novel_id 唯一确定，正常情况下永不变化；
                -- COALESCE 只为补上历史遗留的空值，不会覆盖已写入的地址。
                source_url = COALESCE(novels.source_url, excluded.source_url),
                archive_dir = CASE
                    WHEN novels.archive_dir IS NOT NULL AND novels.archive_dir != ''
                    THEN novels.archive_dir ELSE excluded.archive_dir END,
                last_seen_at = CURRENT_TIMESTAMP
            """,
            (
                record.novel_id,
                record.user_id,
                record.series_id,
                record.title,
                record.caption,
                1 if record.visible else 0,
                record.restrict,
                record.x_restrict,
                record.text_length,
                record.total_bookmarks,
                record.total_views,
                record.cover_url,
                record.tags_json,
                record.create_date,
                record.raw_json,
                record.meta_hash,
                novel_source_url(record.novel_id),
                record.archive_dir,
            ),
        )
        self._commit_if_needed()

    def upsert_novel_text(self, record: NovelTextRecord) -> None:
        self.conn.execute(
            """
            INSERT INTO novel_texts (
                novel_id, text_raw, has_content, text_markdown, text_hash, fetched_at
            )
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(novel_id) DO UPDATE SET
                text_raw = excluded.text_raw,
                has_content = excluded.has_content,
                text_markdown = excluded.text_markdown,
                text_hash = excluded.text_hash,
                fetched_at = CURRENT_TIMESTAMP
            """,
            (
                record.novel_id,
                record.text_raw,
                1 if record.text_raw.strip() else 0,
                record.text_markdown,
                record.text_hash,
            ),
        )
        self._commit_if_needed()

    def upsert_source(self, record: SourceRecord) -> None:
        with self.transaction():
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO sources (novel_id, source_type, source_key)
                VALUES (?, ?, ?)
                """,
                (record.novel_id, record.source_type, record.source_key),
            )
            if cursor.rowcount:
                self.refresh_rescue_sources(record.novel_id)

    def record_asset(self, novel_id: int, asset_type: str, remote_url: str, local_path: str, file_hash: str | None) -> None:
        self.conn.execute(
            """
            INSERT INTO assets (novel_id, asset_type, remote_url, local_path, file_hash, downloaded_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(novel_id, asset_type, remote_url) DO UPDATE SET
                local_path = excluded.local_path,
                file_hash = excluded.file_hash,
                downloaded_at = CURRENT_TIMESTAMP
            """,
            (novel_id, asset_type, remote_url, local_path, file_hash),
        )
        self._commit_if_needed()

    def record_assets(self, records: list[AssetRecord]) -> None:
        if not records:
            return
        with self.transaction():
            self.conn.executemany(
                """
                INSERT INTO assets (novel_id, asset_type, remote_url, local_path, file_hash, downloaded_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(novel_id, asset_type, remote_url) DO UPDATE SET
                    local_path = excluded.local_path,
                    file_hash = excluded.file_hash,
                    downloaded_at = CURRENT_TIMESTAMP
                """,
                [(record.novel_id, record.asset_type, record.remote_url, record.local_path, record.file_hash) for record in records],
            )

    def get_recorded_asset_urls(self, novel_id: int) -> set[str]:
        rows = self.conn.execute(
            """
            SELECT remote_url
            FROM assets
            WHERE novel_id = ? AND file_hash IS NOT NULL AND file_hash != ''
            """,
            (novel_id,),
        ).fetchall()
        return {str(row[0]) for row in rows}

    def novel_archive_complete(self, novel_id: int, require_assets: bool = False) -> bool:
        """检查小说是否已达到可跳过同步的最低完整度。

        元数据本身不足以代表归档完成；正文必须存在。启用资源下载时，
        如果元数据里有封面 URL，还要求封面已成功记录到 assets 表。
        """
        row = self.conn.execute(
            """
            SELECT n.cover_url, nt.has_content
            FROM novels n
            JOIN novel_texts nt ON nt.novel_id = n.novel_id
            WHERE n.novel_id = ?
            """,
            (novel_id,),
        ).fetchone()
        if row is None or not row["has_content"]:
            return False
        cover_url = str(row["cover_url"] or "").strip()
        if require_assets and cover_url:
            asset = self.conn.execute(
                """
                SELECT 1
                FROM assets
                WHERE novel_id = ? AND remote_url = ? AND file_hash IS NOT NULL AND file_hash != ''
                LIMIT 1
                """,
                (novel_id, cover_url),
            ).fetchone()
            if asset is None:
                return False
        return True

    def touch_novel(self, novel_id: int) -> None:
        """更新小说的 last_seen_at 时间戳"""
        self.conn.execute(
            "UPDATE novels SET last_seen_at = CURRENT_TIMESTAMP WHERE novel_id = ?",
            (novel_id,),
        )
        self._commit_if_needed()

    def get_novel_detail(self, novel_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT
                n.novel_id,
                n.title,
                n.caption,
                n.user_id,
                n.series_id,
                u.name AS author_name,
                u.account AS author_account,
                n.cover_url,
                n.restrict_value,
                n.total_bookmarks,
                n.total_views,
                n.text_length,
                n.create_date,
                n.first_seen_at,
                n.last_seen_at,
                n.status,
                n.last_checked_at,
                n.source_url,
                n.archive_dir,
                nt.text_raw,
                nt.text_hash,
                nt.text_markdown,
                n.raw_json,
                rp.status AS reading_status,
                rp.progress AS reading_progress,
                rp.last_read_at
            FROM novels AS n
            LEFT JOIN users AS u ON u.user_id = n.user_id
            LEFT JOIN novel_texts AS nt ON nt.novel_id = n.novel_id
            LEFT JOIN reading_progress AS rp ON rp.novel_id = n.novel_id
            WHERE n.novel_id = ?
            """,
            (novel_id,),
        ).fetchone()
        if row is None:
            return None

        data = dict(row)
        data["novel_kind"] = "single" if data.get("series_id") is None else "series"
        data["raw_json"] = self._load_raw_json(str(data.get("raw_json") or "{}"))
        return data

    def list_novel_archive_refs(
        self,
        novel_ids: list[int] | None = None,
        user_id: int | None = None,
        series_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """列出删除本地归档文件所需的小说元数据和已记录资源路径。"""
        # Phase 5.4: novel_ids分批避免超过SQLite参数限制
        if novel_ids is not None:
            if not novel_ids:
                return []
            BATCH_SIZE = 900
            results: list[dict[str, Any]] = []
            for i in range(0, len(novel_ids), BATCH_SIZE):
                batch = novel_ids[i:i + BATCH_SIZE]
                results.extend(self._list_novel_archive_refs_batch(batch, user_id, series_id))
            return results
        return self._list_novel_archive_refs_batch(None, user_id, series_id)

    def _list_novel_archive_refs_batch(
        self,
        novel_ids: list[int] | None,
        user_id: int | None,
        series_id: int | None,
    ) -> list[dict[str, Any]]:
        """内部批次查询"""
        where_clauses: list[str] = []
        params: list[Any] = []
        if novel_ids is not None:
            placeholders = ",".join(["?"] * len(novel_ids))
            where_clauses.append(f"n.novel_id IN ({placeholders})")
            params.extend(int(nid) for nid in novel_ids)
        if user_id is not None:
            where_clauses.append("n.user_id = ?")
            params.append(int(user_id))
        if series_id is not None:
            where_clauses.append("n.series_id = ?")
            params.append(int(series_id))
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        rows = self.conn.execute(
            f"""
            SELECT
                n.novel_id,
                n.restrict_value,
                n.user_id,
                COALESCE(u.name, 'unknown') AS author_name,
                n.title,
                n.archive_dir,
                GROUP_CONCAT(a.local_path, char(10)) AS asset_paths
            FROM novels n
            LEFT JOIN users u ON u.user_id = n.user_id
            LEFT JOIN assets a ON a.novel_id = n.novel_id
            {where_sql}
            GROUP BY n.novel_id
            """,
            params,
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw_paths = str(item.get("asset_paths") or "")
            item["asset_paths"] = [path for path in raw_paths.split("\n") if path]
            result.append(item)
        return result

    def count_series_novel_texts(self, series_id: int) -> int:
        """统计本地已保存正文的系列章节数。"""
        row = self.conn.execute(
            """
            SELECT COUNT(*)
            FROM novels n
            JOIN novel_texts nt ON nt.novel_id = n.novel_id
            WHERE n.series_id = ? AND nt.has_content = 1
            """,
            (series_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def count_series_complete_novels(self, series_id: int, require_assets: bool = False) -> int:
        """统计系列里达到可跳过同步完整度的章节数。"""
        if not require_assets:
            return self.count_series_novel_texts(series_id)
        row = self.conn.execute(
            """
            SELECT COUNT(*)
            FROM novels n
            JOIN novel_texts nt ON nt.novel_id = n.novel_id
            WHERE n.series_id = ?
              AND nt.has_content = 1
              AND (
                    n.cover_url IS NULL
                    OR n.cover_url = ''
                    OR EXISTS (
                        SELECT 1
                        FROM assets a
                        WHERE a.novel_id = n.novel_id
                          AND a.remote_url = n.cover_url
                          AND a.file_hash IS NOT NULL
                          AND a.file_hash != ''
                    )
                  )
            """,
            (series_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def list_series_novel_texts(self, series_id: int) -> list[dict[str, Any]]:
        """为写作导入复用阅读页的远端章序和发布日期回退顺序。"""
        from ..sync.series_inventory import observed_order

        with self.read_transaction() as connection:
            order = {identity: index for index, identity in enumerate(observed_order(connection, series_id))}
            rows = connection.execute(
                """SELECT n.novel_id,nt.text_raw,nt.text_markdown,n.title,n.create_date
                FROM novels n LEFT JOIN novel_texts nt USING(novel_id)
                WHERE n.series_id=? ORDER BY n.create_date,n.novel_id""", (series_id,),
            ).fetchall()
        return [dict(row) for row in sorted(rows, key=lambda row: order.get(row["novel_id"], len(order)))]

    def delete_novel(self, novel_id: int) -> None:
        """删除小说及其相关数据"""
        with self.transaction():
                old_series_ids = self._rescue_novel_series_ids(novel_id)
                # FTS 走 rowid（== novel_id）：按 novel_id 会全表扫描 UNINDEXED 列，
                # 生产实测单次 39 秒，详见 replace_fts 的说明。
                self.conn.execute("DELETE FROM novel_fts WHERE rowid = ?", (novel_id,))
                self.conn.execute("DELETE FROM pending_deletions WHERE item_type = 'novel' AND item_id = ?", (novel_id,))
                self.conn.execute("DELETE FROM recommendation_items WHERE novel_id = ?", (novel_id,))
                self.conn.execute("DELETE FROM recommendation_feedback WHERE novel_id = ?", (novel_id,))
                self.conn.execute("DELETE FROM reading_progress WHERE novel_id = ?", (novel_id,))
                # D4：保留 preference_analyzed_novels 标记。词频累加器不能按本扣减，
                # 清掉标记的话作品被同步带回后会再分析一次，词频与 novel_count 翻倍。
                self.conn.execute(
                    "DELETE FROM rescue_catalog_sources WHERE item_type = 'novel' AND item_id = ?",
                    (novel_id,),
                )
                self.conn.execute(
                    "DELETE FROM rescue_catalog WHERE item_type = 'novel' AND item_id = ?",
                    (novel_id,),
                )
                self.conn.execute(
                    "DELETE FROM rescue_overrides WHERE item_type = 'novel' AND item_id = ?",
                    (novel_id,),
                )
                self.conn.execute("DELETE FROM novels WHERE novel_id = ?", (novel_id,))
                for series_id in sorted(old_series_ids):
                    self.refresh_rescue_item("series", series_id)

    def delete_bookmark(self, novel_id: int) -> None:
        """删除收藏记录，并在同一事务里刷新它的救援目录条目。

        拯救目录的来源与 personal_relation 是反规范化的快照：只删 sources 不刷新，
        拯救页会继续显示「我的收藏」，而实时算的 personal_hold 已是 False，两边矛盾，
        直到下一次同步任务全量重建（审查 2026-10-28 W4）。
        """
        with self.transaction():
            self.conn.execute(
                "DELETE FROM sources WHERE novel_id = ? AND source_type LIKE 'bookmark_%'",
                (novel_id,),
            )
            self.refresh_rescue_item("novel", int(novel_id))

    def replace_fts(self, novel_id: int, title: str, caption: str, author_name: str, body: str) -> None:
        """更新FTS索引。

        必须走 rowid：novel_id 是 UNINDEXED 列，``WHERE novel_id = ?`` 只能全表扫描
        1 GB 的 FTS 索引，生产实测单次 DELETE 39 秒，而每同步一篇小说都要付一次
        （单篇 51 秒里 40 秒花在这）。rowid 是 FTS5 主键，同样的删除是 O(1)。
        INSERT 也必须显式写 rowid，否则又退回自增值，与 novel_id 重新错位。

        ✅ Bug #6 修复: 使用 transaction() 确保 DELETE 和 INSERT 的原子性。
        注意:与upsert_novel分离调用时存在漂移风险(一个成功一个失败)。
        """
        with self.transaction():
            self.conn.execute("DELETE FROM novel_fts WHERE rowid = ?", (novel_id,))
            self.conn.execute(
                "INSERT INTO novel_fts (rowid, novel_id, title, caption, author_name, body) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (novel_id, novel_id, title, caption, author_name, body),
            )

    def list_recent_novels(self, page: int = 1, page_size: int = 10, category: str = "all",
                           search: str = "", sort: str = "") -> dict[str, Any]:
        page = max(page, 1)
        page_size = max(page_size, 1)

        where_clauses: list[str] = []
        params: list[Any] = []
        empty_message = None

        if category == "series":
            where_clauses.append("n.series_id IS NOT NULL")
        elif category == "single":
            where_clauses.append("n.series_id IS NULL")
        elif category == "following":
            where_clauses.append("EXISTS (SELECT 1 FROM sources s WHERE s.novel_id = n.novel_id AND (s.source_type = 'following_user_scan' OR s.source_type LIKE 'follow_feed_%'))")
            empty_message = '当前还没有"关注用户小说列表"数据，请后续开启关注用户小说同步链路后再查看。'

        fts_query = escape_fts_query(search) if search else ""
        if fts_query:
            # 走 rowid（== novel_id）：novel_id 是 UNINDEXED 列，SELECT novel_id 只能
            # 全表扫描 FTS 索引（生产实测 0.22 秒，走 rowid 是 0.002 秒）。
            where_clauses.append("n.novel_id IN (SELECT rowid FROM novel_fts WHERE novel_fts MATCH ?)")
            params.append(fts_query)

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        total = int(
            self.conn.execute(
                f"SELECT COUNT(*) FROM novels n LEFT JOIN users AS u ON u.user_id = n.user_id {where_sql}",
                params,
            ).fetchone()[0]
        )
        total_pages = max((total + page_size - 1) // page_size, 1)
        page = min(page, total_pages)
        offset = (page - 1) * page_size

        order_sql = "n.last_seen_at DESC, n.novel_id DESC"
        if sort == "updated_desc":
            order_sql = "n.last_seen_at DESC, n.novel_id DESC"
        elif sort == "bookmarks_desc":
            order_sql = "n.total_bookmarks DESC, n.novel_id DESC"
        elif sort == "views_desc":
            order_sql = "n.total_views DESC, n.novel_id DESC"

        rows = self.conn.execute(
            f"""
            SELECT
                n.novel_id,
                n.title,
                n.user_id,
                n.series_id,
                u.name AS author_name,
                n.cover_url,
                n.restrict_value,
                n.total_bookmarks,
                n.total_views,
                n.text_length,
                n.last_seen_at,
                n.first_seen_at,
                CASE WHEN n.series_id IS NULL THEN 'single' ELSE 'series' END AS novel_kind,
                rp.status AS reading_status,
                rp.progress AS reading_progress
            FROM novels AS n
            LEFT JOIN users AS u ON u.user_id = n.user_id
            LEFT JOIN reading_progress AS rp ON rp.novel_id = n.novel_id
            {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()
        items = [dict(row) for row in rows]
        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "category": category,
            "empty_message": empty_message,
        }

    @staticmethod
    def _load_raw_json(raw_json: str) -> dict[str, Any]:
        try:
            data = json.loads(raw_json)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    @classmethod
    def _extract_user_avatar(cls, raw: dict[str, Any]) -> str | None:
        for key in (
            "profile_image_urls",
            "image_urls",
            "profile_image_url",
            "profile_image",
            "avatar",
        ):
            value = raw.get(key)
            url = cls._pick_image_url(value)
            if url:
                return url

        user_block = raw.get("user")
        if isinstance(user_block, dict):
            for key in (
                "profile_image_urls",
                "image_urls",
                "profile_image_url",
                "profile_image",
                "avatar",
            ):
                url = cls._pick_image_url(user_block.get(key))
                if url:
                    return url
        return None

    @classmethod
    def _pick_image_url(cls, value: Any) -> str | None:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, dict):
            for key in ("medium", "main", "large", "px_170x170", "px_50x50", "square_medium"):
                item = value.get(key)
                if isinstance(item, str) and item.strip():
                    return item.strip()
            for item in value.values():
                nested = cls._pick_image_url(item)
                if nested:
                    return nested
        if isinstance(value, list):
            for item in value:
                nested = cls._pick_image_url(item)
                if nested:
                    return nested
        return None

    def get_existing_novel_ids(self, novel_ids: list[int], require_assets: bool = False) -> set[int]:
        """批量检查小说是否已完整归档，返回可安全跳过的 ID 集合。"""
        if not novel_ids:
            return set()
        result: set[int] = set()
        batch_size = 900  # Phase 5.4: 提升到900避免SQLite限制
        for i in range(0, len(novel_ids), batch_size):
            batch = novel_ids[i:i + batch_size]
            placeholders = ",".join(["?"] * len(batch))
            if require_assets:
                rows = self.conn.execute(
                    f"""
                    SELECT n.novel_id
                    FROM novels n
                    JOIN novel_texts nt ON nt.novel_id = n.novel_id
                    WHERE n.novel_id IN ({placeholders})
                      AND nt.has_content = 1
                      AND (
                            n.cover_url IS NULL
                            OR n.cover_url = ''
                            OR EXISTS (
                                SELECT 1
                                FROM assets a
                                WHERE a.novel_id = n.novel_id
                                  AND a.remote_url = n.cover_url
                                  AND a.file_hash IS NOT NULL
                                  AND a.file_hash != ''
                            )
                          )
                    """,
                    batch,
                ).fetchall()
            else:
                rows = self.conn.execute(
                    f"""
                    SELECT n.novel_id
                    FROM novels n
                    JOIN novel_texts nt ON nt.novel_id = n.novel_id
                    WHERE n.novel_id IN ({placeholders})
                      AND nt.has_content = 1
                    """,
                    batch,
                ).fetchall()
            result.update(row[0] for row in rows)
        return result

    def get_known_missing_novel_ids(self) -> set[int]:
        """返回数据库里已经标记为 deleted 的小说 ID 集合。

        给 ``_process_status_items`` 的「连续大量 deleted」熔断做去噪：Pixiv 再次确认
        一篇本来就是 deleted 的作品，是一致的结论而不是"限流伪装成不存在"的证据。
        生产实测两次误判都发生在 11911679–11961577 这段 2010 年的连号老作品上——它们
        确实全被删了且已入库为 deleted，却因为连号聚集凑满 30 连续触发熔断。

        一轮取一次（当前 693 条），比逐条查库便宜，也避开检查过程中自身写入的干扰。
        """
        rows = self.conn.execute(
            "SELECT novel_id FROM novels WHERE status = 'deleted'"
        ).fetchall()
        return {int(row[0]) for row in rows}

    def upsert_novel_status(self, novel_id: int, status: str) -> None:
        """更新小说状态（normal/deleted/restricted/private 等）。

        status 为 "unknown" 时**只刷新 last_checked_at，不改写 status**：unknown 表示
        本次检查没拿到可信结果（限流 / 网络错误 / 响应异常），用它覆盖已有状态会污染
        数据。同时刷新 last_checked_at 可以让分批轮转继续推进，不会卡在同一批。
        """
        if status == UNKNOWN_STATUS:
            self.conn.execute(
                "UPDATE novels SET last_checked_at = CURRENT_TIMESTAMP WHERE novel_id = ?",
                (novel_id,),
            )
        else:
            self.conn.execute(
                """
                UPDATE novels
                SET status = ?,
                    last_checked_at = CURRENT_TIMESTAMP
                WHERE novel_id = ?
                """,
                (status, novel_id),
            )
        self._commit_if_needed()

    def record_novel_fetch_failure(self, novel_id: int, cooldown_days: int, fail_streak: int = 3) -> None:
        """记一次抓取失败；连败达到阈值进入冷却窗口。

        失败退避的写入面：``fetch_fail_count`` 累加，满 ``fail_streak`` 次把
        ``fetch_fail_until`` 设为 now + cooldown_days。content_unavailable
        （真删/私密）由调用方单独计数，不走这里——那是终局结论，由现有语义跳过。
        """
        self.conn.execute(
            """INSERT INTO novel_fetch_attempts(novel_id,failures) VALUES(?,1)
            ON CONFLICT(novel_id) DO UPDATE SET failures=failures+1""", (novel_id,)
        )
        self.conn.execute(
            """UPDATE novel_fetch_attempts SET retry_at=datetime('now',?)
            WHERE novel_id=? AND failures>=?""", (f"+{int(cooldown_days)} days", novel_id, fail_streak)
        )
        self.conn.execute(
            """
            UPDATE novels
            SET fetch_fail_count = COALESCE(fetch_fail_count, 0) + 1
            WHERE novel_id = ?
            """,
            (novel_id,),
        )
        row = self.conn.execute(
            "SELECT fetch_fail_count FROM novels WHERE novel_id = ?", (novel_id,)
        ).fetchone()
        count = int(row[0]) if row else 1
        if count >= int(fail_streak):
            self.conn.execute(
                """
                UPDATE novels
                SET fetch_fail_until = datetime('now', ?)
                WHERE novel_id = ?
                """,
                (f"+{int(cooldown_days)} days", novel_id),
            )
        self._commit_if_needed()

    def clear_novel_fetch_failures(self, novel_id: int) -> None:
        """同步成功后清零失败计数并解除冷却。"""
        self.conn.execute("DELETE FROM novel_fetch_attempts WHERE novel_id=?", (novel_id,))
        self.conn.execute(
            """
            UPDATE novels
            SET fetch_fail_count = 0, fetch_fail_until = NULL
            WHERE novel_id = ? AND (COALESCE(fetch_fail_count, 0) != 0 OR fetch_fail_until IS NOT NULL)
            """,
            (novel_id,),
        )
        self._commit_if_needed()

    def novel_in_fetch_cooldown(self, novel_id: int) -> bool:
        """该作品是否处于抓取失败冷却窗口内（调用方本轮应跳过重试）。"""
        pending = self.conn.execute(
            "SELECT 1 FROM novel_fetch_attempts WHERE novel_id=? AND retry_at>datetime('now')", (novel_id,)
        ).fetchone()
        if pending:
            return True
        row = self.conn.execute(
            "SELECT fetch_fail_until FROM novels WHERE novel_id = ?",
            (novel_id,),
        ).fetchone()
        if not row or not row[0]:
            return False
        until = str(row[0])
        current = self.conn.execute("SELECT datetime('now')").fetchone()
        return bool(current) and until > str(current[0])

    def get_novel_ids_for_status_check(self, limit: int | None = None) -> list[int]:
        """按 last_checked_at 升序返回待状态检查的小说 ID（从未检查过的排最前）。

        全量检查 6971 篇需要约 4 小时，长时间高频调用正是 Pixiv 限流的诱因。状态检查
        任务改为每轮只取一批（``limit``），多轮之间按 last_checked_at 自然轮转覆盖全库。
        ``limit`` 为 None / 非正数时返回全部 ID（与 ``get_all_novel_ids`` 同一集合）。
        """
        sql = (
            "SELECT novel_id FROM novels "
            # SQLite 升序把 NULL 排在最前，从未检查的小说自然先轮到。
            "ORDER BY last_checked_at, novel_id"
        )
        params: tuple[Any, ...] = ()
        if limit is not None and int(limit) > 0:
            sql += " LIMIT ?"
            params = (int(limit),)
        rows = self.conn.execute(sql, params).fetchall()
        return [row[0] for row in rows]

    def count_novels_pending_status_check(self, checked_before: str | None = None) -> int:
        """统计仍待状态检查的小说数：从未检查过，或上次检查早于 ``checked_before``。

        ``checked_before`` 用本轮起始时间（与 SQLite CURRENT_TIMESTAMP 同格式的 UTC
        字符串），据此可算出「整库轮转还剩多少篇」。
        """
        if checked_before is None:
            row = self.conn.execute("SELECT COUNT(*) FROM novels").fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM novels WHERE last_checked_at IS NULL OR last_checked_at < ?",
                (str(checked_before),),
            ).fetchone()
        return int(row[0] or 0) if row else 0
