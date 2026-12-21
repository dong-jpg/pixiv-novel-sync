"""救援判定、人工纠错与只读服务配置。"""
from __future__ import annotations

from typing import Any

from .rescue_catalog import RescueCatalogMixin
from .rescue_listing import CatalogNotReadyError, list_rescues_snapshot
from .rescue_reader import RescueReaderMixin

__all__ = ["CatalogNotReadyError", "RescueMixin"]


class RescueMixin(RescueCatalogMixin, RescueReaderMixin):
    """目录快照与按 ID 读取共用同一套救援判定。"""

    _RESCUE_ITEM_TABLES = {"novel": "novels", "series": "series"}
    _RESCUE_ACTIONS = {"include", "exclude"}

    @classmethod
    def _validate_rescue_item_type(cls, item_type: str) -> str:
        normalized = str(item_type or "").strip().lower()
        if normalized not in cls._RESCUE_ITEM_TABLES:
            raise ValueError("item_type 必须是 novel 或 series")
        return normalized

    @classmethod
    def _validate_rescue_action(cls, action: str) -> str:
        normalized = str(action or "").strip().lower()
        if normalized not in cls._RESCUE_ACTIONS:
            raise ValueError("action 必须是 include 或 exclude")
        return normalized

    def _rescue_item_exists(self, item_type: str, item_id: int) -> bool:
        table = self._RESCUE_ITEM_TABLES[item_type]
        id_column = "novel_id" if item_type == "novel" else "series_id"
        row = self.conn.execute(
            f"SELECT 1 FROM {table} WHERE {id_column} = ? LIMIT 1",
            (item_id,),
        ).fetchone()
        return row is not None

    def get_rescue_override(
        self,
        item_type: str,
        item_id: int,
    ) -> dict[str, Any] | None:
        normalized_type = self._validate_rescue_item_type(item_type)
        row = self.conn.execute(
            """
            SELECT item_type, item_id, action, note, created_at, updated_at
            FROM rescue_overrides
            WHERE item_type = ? AND item_id = ?
            """,
            (normalized_type, int(item_id)),
        ).fetchone()
        return dict(row) if row else None

    def set_rescue_override(
        self,
        item_type: str,
        item_id: int,
        action: str,
        note: str = "",
    ) -> dict[str, Any]:
        normalized_type = self._validate_rescue_item_type(item_type)
        normalized_action = self._validate_rescue_action(action)
        normalized_note = str(note or "").strip()
        if len(normalized_note) > 500:
            raise ValueError("note 不能超过 500 个字符")
        normalized_id = int(item_id)
        if not self._rescue_item_exists(normalized_type, normalized_id):
            raise ValueError("救援对象不存在")

        self.conn.execute(
            """
            INSERT INTO rescue_overrides (
                item_type, item_id, action, note, created_at, updated_at
            ) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            ON CONFLICT(item_type, item_id) DO UPDATE SET
                action = excluded.action,
                note = excluded.note,
                updated_at = CURRENT_TIMESTAMP
            """,
            (normalized_type, normalized_id, normalized_action, normalized_note),
        )
        self._commit_if_needed()
        return self.get_rescue_override(normalized_type, normalized_id) or {}

    def delete_rescue_override(self, item_type: str, item_id: int) -> bool:
        normalized_type = self._validate_rescue_item_type(item_type)
        cursor = self.conn.execute(
            "DELETE FROM rescue_overrides WHERE item_type = ? AND item_id = ?",
            (normalized_type, int(item_id)),
        )
        self._commit_if_needed()
        return bool(cursor.rowcount)

    @staticmethod
    def _remote_unavailable(
        item_type: str,
        remote_status: str,
        override_action: str | None,
    ) -> bool:
        if override_action == "exclude":
            return False
        if override_action == "include":
            return True
        if item_type == "novel":
            return remote_status in {"deleted", "restricted"}
        return remote_status == "deleted"

    @staticmethod
    def _series_state(
        remote_unavailable: bool,
        expected_count: int,
        local_count: int,
        complete_count: int,
        inventory_complete: int | None,
    ) -> str | None:
        if not remote_unavailable or complete_count == 0:
            return None
        if inventory_complete is not None:
            return 'success' if expected_count > 0 and inventory_complete else 'partial'
        if (
            expected_count > 0
            and local_count >= expected_count
            and complete_count == local_count
        ):
            return "success"
        return "partial"

    def list_rescues(
        self,
        page: int = 1,
        page_size: int = 12,
        state: str = "all",
        item_type: str = "all",
        search: str = "",
        sort: str = "checked_desc",
        content_kind: str = "all",
        source_kind: str = "all",
    ) -> dict[str, Any]:
        with self.read_transaction():
            return list_rescues_snapshot(
                self,
                page=page,
                page_size=page_size,
                state=state,
                item_type=item_type,
                search=search,
                sort=sort,
                content_kind=content_kind,
                source_kind=source_kind,
            )

    def get_rescue_token_record(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT token_hash, token_prefix, rotated_at
            FROM rescue_api_token
            WHERE singleton_id = 1
            """
        ).fetchone()
        return dict(row) if row else None

    def save_rescue_token_record(
        self,
        token_hash: str,
        token_prefix: str,
    ) -> dict[str, Any]:
        self.conn.execute(
            """
            INSERT INTO rescue_api_token (
                singleton_id, token_hash, token_prefix, rotated_at
            ) VALUES (1, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(singleton_id) DO UPDATE SET
                token_hash = excluded.token_hash,
                token_prefix = excluded.token_prefix,
                rotated_at = CURRENT_TIMESTAMP
            """,
            (str(token_hash), str(token_prefix)),
        )
        self._commit_if_needed()
        return self.get_rescue_token_record() or {}

    def clear_rescue_token_record(self) -> None:
        self.conn.execute("DELETE FROM rescue_api_token WHERE singleton_id = 1")
        self._commit_if_needed()
