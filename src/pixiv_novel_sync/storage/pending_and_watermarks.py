"""Pending deletions and sync watermarks management."""
from __future__ import annotations

import json
import logging
from typing import Any

from ..utils_hashing import sha256_text, stable_json_dumps

logger = logging.getLogger(__name__)


def removal_revision(impact: list[dict[str, Any]]) -> str:
    return sha256_text(stable_json_dumps(impact))


class PendingAndWatermarksMixin:
    """待删除项和同步水位线管理 mixin。

    提供待确认删除记录和同步水位线的 CRUD 操作。
    """

    def get_watermark(self, sync_type: str, key: str = "_") -> dict | None:
        """获取水位线，返回 value_json 解析后的 dict，不存在返回 None"""
        row = self.conn.execute(
            "SELECT value_json FROM sync_watermarks WHERE sync_type = ? AND key = ?",
            (sync_type, key),
        ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            return None

    def update_watermark(self, sync_type: str, value: dict, key: str = "_") -> None:
        """写入/更新水位线"""
        self.conn.execute(
            """
            INSERT INTO sync_watermarks (sync_type, key, value_json, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(sync_type, key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (sync_type, key, json.dumps(value, ensure_ascii=False)),
        )
        self._commit_if_needed()

    def add_pending_deletion(self, item_type: str, item_id: int, reason: str,
                             title: str, author_name: str, cover_url: str,
                             source_type: str | None = None, source_key: str | None = None) -> bool:
        with self.transaction() as connection:
            connection.execute(
                "DELETE FROM pending_deletions WHERE item_type = ? AND item_id = ? "
                "AND status IN ('confirmed', 'restored') AND keep_local=0",
                (item_type, item_id),
            )
            created = connection.execute(
                """INSERT OR IGNORE INTO pending_deletions
                   (item_type, item_id, reason, title, author_name, cover_url, source_type, source_key)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (item_type, item_id, reason, title, author_name, cover_url, source_type, source_key),
            )
            return bool(created.rowcount)

    def pending_removal_impact(self, deletion_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        if not deletion_ids:
            return {}
        rows = self.conn.execute(
            """SELECT pd.id, n.novel_id, n.text_length, n.meta_hash, nt.text_hash, n.archive_dir,
                      pd.source_type, pd.source_key,
                      (SELECT json_group_array(json_array(source_type,source_key)) FROM (
                         SELECT source_type,source_key FROM sources WHERE novel_id=n.novel_id
                         ORDER BY source_type,source_key)) AS sources,
                      CASE WHEN pd.item_type='novel' THEN
                        n.series_id IS NOT NULL OR EXISTS (
                            SELECT 1 FROM sources s WHERE s.novel_id=n.novel_id
                            AND (s.source_type NOT IN ('bookmark_public','bookmark_private')
                                 OR (pd.source_type IS NOT NULL AND s.source_type!=pd.source_type)
                                 OR (pd.source_key IS NOT NULL AND pd.source_key!='' AND s.source_key!=pd.source_key)))
                        OR ((pd.source_key IS NULL OR pd.source_key='') AND (SELECT count(*) FROM sources s
                            WHERE s.novel_id=n.novel_id AND s.source_type IN ('bookmark_public','bookmark_private')
                            AND (pd.source_type IS NULL OR s.source_type=pd.source_type))>1)
                      ELSE
                        EXISTS (SELECT 1 FROM sources s WHERE s.novel_id=n.novel_id
                                AND (s.source_type!='subscribed_series' OR s.source_key!=CAST(pd.item_id AS TEXT)))
                        OR EXISTS (SELECT 1 FROM pending_deletions other WHERE other.item_type='novel'
                                   AND other.item_id=n.novel_id AND (other.keep_local=1 OR other.status='pending'))
                      END AS protected
               FROM pending_deletions pd JOIN novels n ON
                   (pd.item_type='novel' AND n.novel_id=pd.item_id) OR
                   (pd.item_type='series' AND n.series_id=pd.item_id)
               LEFT JOIN novel_texts nt ON nt.novel_id=n.novel_id
               WHERE pd.status='pending' AND pd.id IN (SELECT value FROM json_each(?))
               ORDER BY pd.id,n.novel_id""", (json.dumps(deletion_ids),),
        )
        impact: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            impact.setdefault(row['id'], []).append(dict(row))
        return impact

    def list_pending_deletions(self, page: int = 1, page_size: int = 20,
                               item_type: str | None = None) -> dict[str, Any]:
        """分页查询 pending 状态的待确认删除记录"""
        page = max(page, 1)
        page_size = max(page_size, 1)
        where_clauses = ["status = 'pending'"]
        params: list[Any] = []
        if item_type in ("novel", "series"):
            where_clauses.append("item_type = ?")
            params.append(item_type)
        where_sql = f"WHERE {' AND '.join(where_clauses)}"
        total = int(self.conn.execute(f"SELECT COUNT(*) FROM pending_deletions {where_sql}", params).fetchone()[0])
        total_pages = max((total + page_size - 1) // page_size, 1)
        page = min(page, total_pages)
        offset = (page - 1) * page_size
        rows = self.conn.execute(
            f"SELECT * FROM pending_deletions {where_sql} ORDER BY detected_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, page_size, offset],
        ).fetchall()
        items = [dict(row) for row in rows]
        for item in items:
            item.pop('source_key', None)
        impact = self.pending_removal_impact([item['id'] for item in items])
        for item in items:
            novels = impact.get(item['id'], [])
            protected = sum(row['protected'] for row in novels)
            item.update(total_novels=len(novels), protected_count=protected, impact_revision=removal_revision(novels),
                        remove_count=len(novels) - protected,
                        text_length=sum(row['text_length'] or 0 for row in novels))
        return {
            "items": items,
            "page": page, "page_size": page_size,
            "total": total, "total_pages": total_pages,
        }

    def confirm_pending_deletion(self, deletion_id: int) -> dict[str, Any] | None:
        """确认删除，返回记录详情，更新状态为 confirmed"""
        row = self.conn.execute(
            "SELECT * FROM pending_deletions WHERE id = ? AND status = 'pending'", (deletion_id,)
        ).fetchone()
        if row is None:
            return None
        self.conn.execute(
            "UPDATE pending_deletions SET status = 'confirmed', confirmed_at = CURRENT_TIMESTAMP WHERE id = ?",
            (deletion_id,),
        )
        self._commit_if_needed()
        return dict(row)

    def restore_pending_deletion_atomic(
        self,
        deletion_id: int,
        *,
        bookmark_source_key: str | None = None,
    ) -> dict[str, Any] | None:
        """单事务恢复：状态回写 + 来源补录 + 系列订阅恢复一并提交。

        - novel 且带 source_type 时补录 sources 记录（source_key 用 bookmark_source_key）；
        - series 时恢复 is_subscribed = 1。
        任一步失败则整体回滚，避免出现"已 restored 但来源/订阅未恢复"的中间态。

        提交后刷新拯救目录：目录成员资格按「有没有 pending 行」判定，恢复之后条目该
        回到目录里，不刷就要等下一个同步任务顺手重建。刷新刻意放在事务外——放进去
        会让目录刷新失败连带回滚掉已经生效的恢复。
        """
        record: dict[str, Any] | None = None
        with self.transaction():
            row = self.conn.execute(
                "SELECT * FROM pending_deletions WHERE id = ? AND status = 'pending'",
                (deletion_id,),
            ).fetchone()
            if row is None:
                return None
            record = dict(row)
            self.conn.execute(
                "UPDATE pending_deletions SET status = 'restored', keep_local=1, restored_at = CURRENT_TIMESTAMP WHERE id = ?",
                (deletion_id,),
            )
            item_type = record["item_type"]
            item_id = record["item_id"]
            source_type = record.get("source_type")
            if item_type == "novel" and source_type and record.get('source_key') not in (None, ''):
                bookmark_source_key = record['source_key']
            if item_type == "novel" and source_type and bookmark_source_key is not None:
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO sources (novel_id, source_type, source_key)
                    VALUES (?, ?, ?)
                    """,
                    (item_id, source_type, bookmark_source_key),
                )
            elif item_type == "series":
                self.conn.execute(
                    "UPDATE series SET is_subscribed = 1 WHERE series_id = ?",
                    (item_id,),
                )

        # 事务已提交。目录刷新失败不能把恢复回滚掉，接口仍告诉调用方已经恢复。
        try:
            self.refresh_rescue_item(str(record["item_type"]), int(record["item_id"]))
        except Exception:
            logger.exception("恢复已生效，但救援目录刷新失败 id=%s", deletion_id)
            record["refresh_failed"] = True
        record["restored"] = True
        return record

    def get_pending_deletion_count(self) -> int:
        """获取 pending 状态的记录总数"""
        return int(self.conn.execute("SELECT COUNT(*) FROM pending_deletions WHERE status = 'pending'").fetchone()[0])

    def cleanup_stale_pending(
        self,
        remote_ids: set[int],
        item_type: str,
        *,
        source_key: str | None = None,
        source_types: tuple[str, ...] | None = None,
    ) -> int:
        """重新收藏或追更后撤销旧候选，并批量刷新受影响的救援目录。"""
        if not remote_ids:
            return 0
        with self.transaction() as connection:
            clauses = [
                "item_type=?",
                "item_id IN (SELECT value FROM json_each(?))",
                "(status='pending' OR keep_local=1)",
            ]
            params: list[Any] = [item_type, json.dumps(list(remote_ids))]
            if source_key is not None:
                clauses.append(
                    "(source_key=? OR (source_key IS NULL AND item_type='novel' "
                    "AND EXISTS (SELECT 1 FROM sources s WHERE s.novel_id=pending_deletions.item_id "
                    "AND s.source_key=? AND s.source_type IN (SELECT value FROM json_each(?)))))"
                )
                params.extend((source_key, source_key, json.dumps(list(source_types or ("bookmark_public", "bookmark_private")))))
            matches = connection.execute(
                "SELECT id,item_id FROM pending_deletions WHERE " + " AND ".join(clauses), params
            ).fetchall()
            if not matches:
                return 0
            result = connection.execute(
                """UPDATE pending_deletions SET status='restored', keep_local=0, restored_at=CURRENT_TIMESTAMP
                   WHERE id IN (SELECT value FROM json_each(?)) AND (status='pending' OR keep_local=1)""",
                (json.dumps([row['id'] for row in matches]),),
            )
            if result.rowcount:
                affected = {row['item_id'] for row in matches}
                if item_type == 'series':
                    self.refresh_rescue_scope(series_ids=affected)
                else:
                    self.refresh_rescue_scope(novel_ids=affected)
            return result.rowcount

    def cleanup_old_pending_deletions(self, cleanup_confirmed_days: int = 7) -> dict[str, int]:
        """清理已确认/已恢复的历史记录。

        pending 记录必须由用户手动确认或恢复；这里不再按时间自动确认。
        """
        auto_confirmed = 0

        # 清理过期的已确认/已恢复记录
        cleaned_up = self.conn.execute(
            """
            DELETE FROM pending_deletions
            WHERE status IN ('confirmed', 'restored') AND keep_local=0
            AND (
                (status = 'confirmed' AND datetime(confirmed_at) < datetime('now', '-' || ? || ' days'))
                OR (status = 'restored' AND datetime(restored_at) < datetime('now', '-' || ? || ' days'))
            )
            """,
            (cleanup_confirmed_days, cleanup_confirmed_days)
        ).rowcount

        self._commit_if_needed()
        return {"auto_confirmed": auto_confirmed, "cleaned_up": cleaned_up}
