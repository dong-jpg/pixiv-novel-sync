"""按作品或系列读取救援备份及展示信息。"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from .rescue_chapters import SERIES_COVERAGE, readable_chapters


def _work_flags(raw_json: Any) -> dict[str, Any]:
    """从同步时存下的 app API 原始数据取「原创」「AI 生成」标记（救援卡片/正文页的标签行用）。

    原始 JSON 本身绝不外传（其中有上游的其他字段），只摘这两个布尔/整数。
    """
    try:
        raw = json.loads(str(raw_json or "{}"))
    except (TypeError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    try:
        ai_type = int(raw.get("novel_ai_type") or 0)
    except (TypeError, ValueError):
        ai_type = 0
    return {"is_original": bool(raw.get("is_original")), "ai_type": ai_type}


class RescueReaderMixin:
    def _personal_holds_item(self, item_type: str, item_id: int) -> bool:
        key = (self._validate_rescue_item_type(item_type), int(item_id))
        return self._personal_hold_batch({key}).get(key, False)

    def _personal_hold_batch(self, keys: set[tuple[str, int]]) -> dict[tuple[str, int], bool]:
        """统一查询小说收藏与系列追更状态，待确认的条目不计入本人持有。"""
        held: dict[tuple[str, int], bool] = {}
        novel_ids = sorted(novel_id for item_type, novel_id in keys if item_type == "novel")
        series_ids = sorted(
            series_id for item_type, series_id in keys if item_type == "series"
        )
        # 两条 UNION ALL 拼成一条语句：查询条数不随页里 series/novel 的构成变化
        # （拯救列表的性能契约断言「翻页与数据量都不改变 SELECT 条数」，分两条发
        # 会在「本页恰好只有小说/只有系列」时条数漂移）。
        union_parts: list[str] = []
        union_params: list[Any] = []
        if novel_ids:
            placeholders = ", ".join("?" for _ in novel_ids)
            union_parts.append(
                f"""
                SELECT 'novel' AS item_type, n.novel_id AS item_id,
                       EXISTS (SELECT 1 FROM sources s
                               WHERE s.novel_id = n.novel_id
                                 AND s.source_type LIKE 'bookmark_%') AS has_hold,
                       EXISTS (SELECT 1 FROM pending_deletions pd
                               WHERE pd.item_type = 'novel'
                                 AND pd.item_id = n.novel_id
                                 AND pd.status = 'pending') AS is_pending
                FROM novels n
                WHERE n.novel_id IN ({placeholders})
                """
            )
            union_params.extend(novel_ids)
        if series_ids:
            placeholders = ", ".join("?" for _ in series_ids)
            union_parts.append(
                f"""
                SELECT 'series' AS item_type, se.series_id AS item_id,
                       COALESCE(se.is_subscribed, 0) AS has_hold,
                       EXISTS (SELECT 1 FROM pending_deletions pd
                               WHERE pd.item_type = 'series'
                                 AND pd.item_id = se.series_id
                                 AND pd.status = 'pending') AS is_pending
                FROM series se
                WHERE se.series_id IN ({placeholders})
                """
            )
            union_params.extend(series_ids)
        if union_parts:
            rows = self.conn.execute(
                " UNION ALL ".join(union_parts),
                tuple(union_params),
            ).fetchall()
            for row in rows:
                held[(str(row["item_type"]), int(row["item_id"]))] = bool(
                    row["has_hold"] and not row["is_pending"]
                )
        return held

    def _series_summary_rows(self, series_ids: list[int]) -> list[dict[str, Any]]:
        if not series_ids:
            return []
        params = tuple(sorted({int(value) for value in series_ids}))
        placeholders = ", ".join("?" for _ in params)
        rows = self.conn.execute(
            f"""
            SELECT
                se.series_id,
                se.title,
                se.description,
                se.user_id,
                u.name AS author_name,
                COALESCE(
                    NULLIF(se.cover_url, ''),
                    (
                        SELECT n2.cover_url
                        FROM novels n2
                        WHERE n2.series_id = se.series_id
                          AND n2.cover_url IS NOT NULL
                          AND n2.cover_url != ''
                        ORDER BY n2.create_date ASC, n2.novel_id ASC
                        LIMIT 1
                    )
                ) AS cover_url,
                COALESCE(se.total_novels, 0) AS expected_count,
                {SERIES_COVERAGE},
                se.status AS remote_status,
                se.last_checked_at,
                se.last_seen_at AS updated_at,
                ro.action AS override_action,
                ro.note AS override_note,
                EXISTS (
                    SELECT 1 FROM pending_deletions pd
                    WHERE pd.item_type = 'series' AND pd.item_id = se.series_id
                      AND pd.status = 'pending'
                ) AS pending_removal
            FROM series se
            LEFT JOIN users u ON u.user_id = se.user_id
            LEFT JOIN novels n ON n.series_id = se.series_id
            LEFT JOIN novel_texts nt ON nt.novel_id = n.novel_id
            LEFT JOIN rescue_overrides chapter_override
              ON chapter_override.item_type = 'novel' AND chapter_override.item_id = n.novel_id
            LEFT JOIN rescue_overrides ro
              ON ro.item_type = 'series' AND ro.item_id = se.series_id
            WHERE se.series_id IN ({placeholders})
            GROUP BY
                se.series_id, se.title, se.description, se.user_id, u.name,
                se.cover_url, se.total_novels, se.status, se.last_checked_at,
                se.last_seen_at, ro.action, ro.note
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def _series_evaluation_payload(self, row: dict[str, Any]) -> dict[str, Any]:
        expected_count = int(row.get("expected_count") or 0)
        local_count = int(row.get("local_count") or 0)
        complete_count = int(row.get("complete_count") or 0)
        remote_status = str(row.get("remote_status") or "unknown")
        remote_unavailable = self._remote_unavailable(
            "series",
            remote_status,
            row.get("override_action"),
        )
        state = self._series_state(
            remote_unavailable,
            expected_count,
            local_count,
            complete_count,
            row.get('inventory_complete'),
        )
        return {
            "item_type": "series",
            "item_id": int(row["series_id"]),
            "series_id": int(row["series_id"]),
            "title": str(row.get("title") or f"系列 {row['series_id']}"),
            "description": str(row.get("description") or ""),
            "user_id": int(row.get("user_id") or 0),
            "author_name": str(row.get("author_name") or "未知作者"),
            "cover_url": row.get("cover_url"),
            "rescue_state": state,
            "remote_status": remote_status,
            "remote_unavailable": remote_unavailable,
            "eligibility_reason": "series_unavailable" if state else None,
            "expected_count": expected_count if expected_count > 0 else None,
            "local_count": local_count,
            "complete_count": complete_count,
            "last_checked_at": row.get("last_checked_at"),
            "updated_at": row.get("updated_at"),
            "override_action": row.get("override_action"),
            "override_note": str(row.get("override_note") or ""),
            "pending_removal": bool(row.get("pending_removal")),
        }

    def evaluate_rescue_series(self, series_id: int) -> dict[str, Any] | None:
        rows = self._series_summary_rows([int(series_id)])
        if not rows:
            return None
        return self._series_evaluation_payload(rows[0])

    def get_rescue_series(self, series_id: int, *, archived: bool = False) -> dict[str, Any] | None:
        with self.read_transaction():
            payload = self.evaluate_rescue_series(int(series_id))
            if archived and payload is not None and payload.get("complete_count") and payload.get("override_action") != "exclude":
                payload["rescue_state"] = payload.get("rescue_state") or "partial"
                payload["eligibility_reason"] = payload.get("eligibility_reason") or "archived_copy"
            if payload is None or payload["rescue_state"] is None:
                return None
            # 与 get_rescue_novel 同理：读接口不受 pending 排除约束，但要把「本人是否
            # 还在追更」带出去，供油猴脚本判断要不要渲染救援面板。
            payload["personal_hold"] = self._personal_holds_item("series", int(series_id))
            return payload

    def get_rescue_series_cards(self, series_ids: list[int]) -> dict[int, dict[str, Any]]:
        """按批读取卡片。历史章节保留在目录末尾，最新话只取核验目录中的可读章节。"""
        if not series_ids:
            return {}
        ids_tuple = tuple(int(sid) for sid in series_ids)
        placeholders = ", ".join("?" for _ in ids_tuple)
        with self.read_transaction():
            chapters_by_series = readable_chapters(self.conn, ids_tuple)
            rows = self.conn.execute(
                f"""
                SELECT
                    se.series_id,
                    se.user_id,
                    COALESCE((
                        SELECT MAX(n5.x_restrict)
                        FROM novels n5
                        WHERE n5.series_id = se.series_id
                    ), 0) AS x_restrict,
                    EXISTS (
                        SELECT 1
                        FROM novels n6
                        JOIN assets a ON a.novel_id = n6.novel_id AND a.asset_type = 'cover'
                        LEFT JOIN rescue_overrides ro ON ro.item_type = 'novel' AND ro.item_id = n6.novel_id
                        WHERE n6.series_id = se.series_id AND COALESCE(ro.action, '') != 'exclude'
                    ) AS has_cover,
                    u.raw_json AS user_raw_json
                FROM series se
                LEFT JOIN users u ON u.user_id = se.user_id
                WHERE se.series_id IN ({placeholders})
                """,
                ids_tuple,
            ).fetchall()
        result: dict[int, dict[str, Any]] = {}
        for row in rows:
            series_id = int(row["series_id"])
            chapters = chapters_by_series[series_id]
            latest = next((chapter for chapter in reversed(chapters) if not chapter['historical']), None)
            author_avatar_url: str | None = None
            try:
                user_data = json.loads(str(row["user_raw_json"] or "{}"))
                if isinstance(user_data, dict):
                    urls = user_data.get("profile_image_urls")
                    if isinstance(urls, dict):
                        medium = str(urls.get("medium") or "")
                        if medium.startswith("https://i.pximg.net/"):
                            author_avatar_url = medium
            except (TypeError, ValueError):
                pass
            result[series_id] = {
                "user_id": int(row["user_id"] or 0),
                "chapter_count": len(chapters),
                "last_create_date": latest['create_date'] if latest else None,
                "latest_novel_id": latest['novel_id'] if latest else None,
                "x_restrict": int(row["x_restrict"] or 0),
                "has_cover": bool(row["has_cover"]),
                "author_avatar_url": author_avatar_url,
            }
        return result

    @staticmethod
    def _decode_tags(value: Any) -> list[Any]:
        try:
            parsed = json.loads(str(value or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        return parsed if isinstance(parsed, list) else []

    def _novel_rescue_row(self, novel_id: int, include_text: bool = True) -> dict[str, Any] | None:
        rows = self._novel_rescue_rows([int(novel_id)], include_text=include_text)
        return rows[0] if rows else None

    def _novel_rescue_rows(
        self, novel_ids: list[int], *, include_text: bool = False
    ) -> list[dict[str, Any]]:
        if not novel_ids:
            return []
        params = tuple(sorted({int(value) for value in novel_ids}))
        placeholders = ", ".join("?" for _ in params)
        # 只有按 ID 取正文（get_rescue_novel）需要 text_raw；评估与 lookup 只看 has_content，
        # 不要为了判断「有没有正文」把整本正文读出来再丢掉
        text_column = "nt.text_raw" if include_text else "'' AS text_raw"
        rows = self.conn.execute(
            f"""
            SELECT
                n.novel_id,
                n.title,
                n.caption,
                n.user_id,
                u.name AS author_name,
                n.series_id,
                n.cover_url,
                n.tags_json,
                n.create_date,
                n.status AS remote_status,
                n.last_checked_at,
                n.last_seen_at AS updated_at,
                {text_column},
                COALESCE(nt.has_content, 0) AS has_content,
                ro.action AS override_action,
                ro.note AS override_note,
                EXISTS (
                    SELECT 1 FROM pending_deletions pd
                    WHERE pd.item_type = 'novel' AND pd.item_id = n.novel_id
                      AND pd.status = 'pending'
                ) AS pending_removal,
                EXISTS (
                    SELECT 1 FROM assets a
                    WHERE a.novel_id = n.novel_id AND a.asset_type = 'cover'
                ) AS has_cover
            FROM novels n
            LEFT JOIN users u ON u.user_id = n.user_id
            LEFT JOIN novel_texts nt ON nt.novel_id = n.novel_id
            LEFT JOIN rescue_overrides ro
              ON ro.item_type = 'novel' AND ro.item_id = n.novel_id
            WHERE n.novel_id IN ({placeholders})
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def _novel_evaluation_payload(
        self,
        data: dict[str, Any],
        parent_lookup: Callable[[int], dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        text_raw = str(data.get("text_raw") or "")
        if data.get("has_content") is None:
            body_complete = bool(text_raw.strip())
        else:
            body_complete = bool(int(data.get("has_content") or 0))

        remote_status = str(data.get("remote_status") or "unknown")
        own_unavailable = self._remote_unavailable(
            "novel",
            remote_status,
            data.get("override_action"),
        )
        parent: dict[str, Any] | None = None
        eligibility_reason: str | None = None
        rescue_state: str | None = None
        if body_complete and own_unavailable:
            eligibility_reason = "novel_unavailable"
            rescue_state = "success"
        elif body_complete and data.get('override_action') != 'exclude':
            series_id = data.get("series_id")
            if series_id is not None:
                # 批量路径传入 parent_lookup（父系列已一次性评好）；单条路径
                # 保持原行为，惰性按需评估
                parent = (
                    parent_lookup(int(series_id))
                    if parent_lookup is not None
                    else self.get_rescue_series(int(series_id))
                )
                if parent is not None:
                    eligibility_reason = "parent_series_unavailable"
                    rescue_state = str(parent["rescue_state"])

        return {
            "item_type": "novel",
            "item_id": int(data["novel_id"]),
            "novel_id": int(data["novel_id"]),
            "title": str(data.get("title") or f"小说 {data['novel_id']}"),
            "caption": str(data.get("caption") or ""),
            "user_id": int(data.get("user_id") or 0),
            "author_name": str(data.get("author_name") or "未知作者"),
            "series_id": int(data["series_id"]) if data.get("series_id") is not None else None,
            "cover_url": data.get("cover_url"),
            "tags": self._decode_tags(data.get("tags_json")),
            "create_date": data.get("create_date"),
            "text_raw": text_raw,
            "rescue_state": rescue_state,
            "remote_status": remote_status,
            "remote_unavailable": own_unavailable,
            "body_complete": body_complete,
            "eligibility_reason": eligibility_reason,
            "expected_count": parent.get("expected_count") if parent else None,
            "local_count": int(parent.get("local_count") or 0) if parent else 1,
            "complete_count": int(parent.get("complete_count") or 0) if parent else int(body_complete),
            "last_checked_at": data.get("last_checked_at"),
            "updated_at": data.get("updated_at"),
            "override_action": data.get("override_action"),
            "override_note": str(data.get("override_note") or ""),
            "pending_removal": bool(data.get("pending_removal")),
            "has_cover": bool(data.get("has_cover")),
        }

    def evaluate_rescue_novel(self, novel_id: int) -> dict[str, Any] | None:
        with self.read_transaction():
            data = self._novel_rescue_row(int(novel_id), include_text=False)
            if data is None:
                return None
            payload = self._novel_evaluation_payload(data)
        return {
            key: value
            for key, value in payload.items()
            if key not in {"text_raw", "caption", "tags"}
        }

    def get_rescue_novel(self, novel_id: int, *, archived: bool = False) -> dict[str, Any] | None:
        with self.read_transaction():
            data = self._novel_rescue_row(int(novel_id))
            if data is None:
                return None
            payload = self._novel_evaluation_payload(data)
            if archived and payload["body_complete"] and payload.get("override_action") != "exclude":
                payload["rescue_state"] = payload.get("rescue_state") or "success"
                payload["eligibility_reason"] = payload.get("eligibility_reason") or "archived_copy"
            if payload["rescue_state"] is None:
                return None
            # 读接口不受 pending 排除约束（目录决定「能浏览什么」，接口只负责按 ID 取回备份），
            # 但要把「本人是否还持有」如实带出去，让油猴脚本能自己决定要不要渲染救援面板。
            payload["personal_hold"] = self._personal_holds_item("novel", int(novel_id))
            return payload

    def get_rescue_novel_extras(self, novel_id: int, series_id: int | None, *, archived: bool = False) -> dict[str, Any]:
        """救援正文页额外展示的数据：同步时的收藏/浏览快照、原创/AI 标记、系列导航。

        系列导航（第几话、上一话/下一话）只在所属系列本身可救援时给出；章节序号
        与 list_rescue_series_chapters 同一口径（已备份章节按发布时间排序），
        这样系列页的「#N」与正文页的「上一话 #N-1」永远对得上。
        """
        with self.read_transaction():
            row = self.conn.execute(
                "SELECT total_bookmarks, total_views, x_restrict, raw_json FROM novels WHERE novel_id = ?",
                (int(novel_id),),
            ).fetchone()
            extras: dict[str, Any] = {"series_nav": None}
            if row is None:
                return extras
            extras["total_bookmarks"] = row["total_bookmarks"]
            extras["total_views"] = row["total_views"]
            extras["x_restrict"] = row["x_restrict"]
            extras.update(_work_flags(row["raw_json"]))
            if series_id is None:
                return extras
            series = self.get_rescue_series(int(series_id), archived=archived)
            if series is None:
                return extras
            chapters = readable_chapters(self.conn, [int(series_id)])[int(series_id)]
        ids = [int(chapter["novel_id"]) for chapter in chapters]
        if int(novel_id) not in ids:
            return extras
        index = ids.index(int(novel_id))

        def neighbor(at: int) -> dict[str, Any] | None:
            if at < 0 or at >= len(chapters):
                return None
            return {"novel_id": ids[at], "title": chapters[at]["title"], "chapter_number": at + 1}

        extras["series_nav"] = {
            "series_id": int(series_id),
            "series_title": series.get("title"),
            "chapter_number": index + 1,
            "chapter_total": len(ids),
            "prev": neighbor(index - 1),
            "next": neighbor(index + 1),
        }
        return extras

    def get_rescue_cover_asset(self, novel_id: int) -> dict[str, Any] | None:
        """取某篇小说的本地封面资产（救援列表卡片重建用）。

        返回 {"local_path": 相对库根路径, "restrict_value": public|private}；
        没有封面记录时返回 None。文件是否真实存在由调用方校验。
        """
        row = self.conn.execute(
            """
            SELECT a.local_path, n.restrict_value
            FROM assets a
            JOIN novels n ON n.novel_id = a.novel_id
            WHERE a.novel_id = ? AND a.asset_type = 'cover'
            ORDER BY CASE WHEN a.remote_url = NULLIF(n.cover_url, '') THEN 0 ELSE 1 END,
                     a.downloaded_at DESC, a.asset_id DESC
            LIMIT 1
            """,
            (int(novel_id),),
        ).fetchone()
        if row is None:
            return None
        return {
            "local_path": str(row["local_path"] or ""),
            "restrict_value": str(row["restrict_value"] or "public"),
        }

    def get_rescue_series_cover_asset(self, series_id: int) -> dict[str, Any] | None:
        """优先用系列中首篇有当前封面记录的小说，缺失时再选历史封面。

        返回结构与 get_rescue_cover_asset 相同；没有可用封面时返回 None。
        """
        row = self.conn.execute(
            """
            SELECT a.local_path, n.restrict_value
            FROM novels n
            JOIN assets a ON a.novel_id = n.novel_id AND a.asset_type = 'cover'
            LEFT JOIN rescue_overrides ro ON ro.item_type = 'novel' AND ro.item_id = n.novel_id
            WHERE n.series_id = ? AND COALESCE(ro.action, '') != 'exclude'
            ORDER BY CASE WHEN a.remote_url = NULLIF(n.cover_url, '') THEN 0 ELSE 1 END,
                     n.create_date ASC, n.novel_id ASC, a.downloaded_at DESC, a.asset_id DESC
            LIMIT 1
            """,
            (int(series_id),),
        ).fetchone()
        if row is None:
            return None
        return {
            "local_path": str(row["local_path"] or ""),
            "restrict_value": str(row["restrict_value"] or "public"),
        }

    def get_rescue_items_batch(
        self,
        novel_ids: list[int],
        series_ids: list[int],
    ) -> dict[str, dict[str, Any]]:
        """批量版的「按 ID 取备份」，供 /api/rescue/v1/lookup 一次请求查 ≤40 个 ID。

        逐个 get_rescue_novel/get_rescue_series 在 40 ID 时要跑 40~80 次聚合
        （小说评估还会为父系列各再查一次）。这里把行查询、父系列评估、
        personal_hold、pending_removal 全部合并成按批的 IN (...) 查询；
        语义与单条版一致：无备份/无救援状态 → 不出现在返回 map 里。
        """
        requested_series = {int(value) for value in series_ids}
        with self.read_transaction():
            novels = {
                int(row["novel_id"]): row
                for row in self._novel_rescue_rows(novel_ids)
            }
            # 显式请求的系列也必须进入父系列映射，否则混合 lookup 会漏掉正常章节。
            parent_ids = requested_series | {
                int(data["series_id"])
                for data in novels.values()
                if data.get("series_id") is not None
            }
            parent_map: dict[int, dict[str, Any]] = {}
            for row in self._series_summary_rows(list(parent_ids)):
                payload = self._series_evaluation_payload(row)
                if payload.get("rescue_state") is not None:
                    parent_map[int(row["series_id"])] = payload
            series = {
                series_id: payload for series_id, payload in parent_map.items()
                if series_id in requested_series
            }

            # pending_removal 与封面标记已随行查询取得；持有状态只做一次批量查询。
            hold_keys = {("novel", novel_id) for novel_id in novels}
            hold_keys.update(("series", series_id) for series_id in series)
            hold_map = self._personal_hold_batch(hold_keys)

            results: dict[str, dict[str, Any]] = {}
            for novel_id, data in novels.items():
                payload = self._novel_evaluation_payload(data, parent_lookup=parent_map.get)
                if payload["rescue_state"] is None:
                    continue
                payload["personal_hold"] = hold_map.get(("novel", novel_id), False)
                results[f"novel:{novel_id}"] = payload
            for series_id, payload in series.items():
                payload = dict(payload)
                payload["personal_hold"] = hold_map.get(("series", series_id), False)
                results[f"series:{series_id}"] = payload
            return results

    def list_rescue_series_chapters(
        self,
        series_id: int,
        page: int = 1,
        page_size: int = 100,
        *, archived: bool = False,
    ) -> dict[str, Any] | None:
        with self.read_transaction():
            series = self.get_rescue_series(int(series_id), archived=archived)
            if series is None:
                return None
            normalized_page = max(int(page), 1)
            normalized_size = max(int(page_size), 1)
            chapters = readable_chapters(self.conn, [int(series_id)])[int(series_id)]
            total = len(chapters)
            total_pages = max((total + normalized_size - 1) // normalized_size, 1)
            normalized_page = min(normalized_page, total_pages)
            offset = (normalized_page - 1) * normalized_size
            selected = chapters[offset:offset + normalized_size]
            rows = self.conn.execute(
                """
                SELECT
                        n.novel_id,
                        n.title,
                        n.create_date,
                        n.status AS remote_status,
                        n.text_length,
                        n.x_restrict,
                        n.total_bookmarks,
                        n.total_views,
                        n.tags_json,
                        n.raw_json,
                        EXISTS (
                            SELECT 1 FROM assets a
                            WHERE a.novel_id = n.novel_id AND a.asset_type = 'cover'
                        ) AS has_cover,
                        selected.key + ? + 1 AS chapter_number
                FROM json_each(?) selected JOIN novels n ON n.novel_id = selected.value
                WHERE n.series_id = ?
                ORDER BY selected.key
                """,
                (offset, json.dumps([chapter['novel_id'] for chapter in selected]), int(series_id)),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            # 卡片照 Pixiv 系列页：标签行（R-18/原创/标签）、字数·时长·收藏数
            item["tags"] = self._decode_tags(item.pop("tags_json"))
            item.update(_work_flags(item.pop("raw_json")))
            item["has_cover"] = bool(item["has_cover"])
            item['historical'] = chapters[item['chapter_number'] - 1]['historical']
            item["api_path"] = f"/api/rescue/v1/novels/{item['novel_id']}"
            items.append(item)
        latest = next((chapter for chapter in reversed(chapters) if not chapter['historical']), None)
        return {
            "items": items,
            "page": normalized_page,
            "page_size": normalized_size,
            "total": total,
            "total_pages": total_pages,
            "total_text_length": sum(int(chapter['text_length'] or 0) for chapter in chapters),
            "last_create_date": latest['create_date'] if latest else None,
            "rescue_state": series["rescue_state"],
            "expected_count": series["expected_count"],
            "local_count": series["local_count"],
            "complete_count": series["complete_count"],
        }
