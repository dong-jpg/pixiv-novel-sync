from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any


SERIES_COVERAGE = """
    COUNT(n.novel_id) AS local_count,
    COUNT(CASE WHEN nt.has_content = 1 AND COALESCE(chapter_override.action, '') != 'exclude'
          THEN 1 END) AS complete_count,
    (
        SELECT json_array_length(inventory.novel_ids_json) = se.total_novels AND NOT EXISTS (
            SELECT 1 FROM json_each(inventory.novel_ids_json) AS chapter
            LEFT JOIN novels observed ON observed.novel_id = chapter.value AND observed.series_id = se.series_id
            LEFT JOIN novel_texts body ON body.novel_id = observed.novel_id
            LEFT JOIN rescue_overrides correction ON correction.item_type = 'novel' AND correction.item_id = observed.novel_id
            WHERE COALESCE(body.has_content, 0) = 0 OR correction.action = 'exclude'
        )
        FROM series_inventory inventory WHERE inventory.series_id = se.series_id
    ) AS inventory_complete
"""


def readable_chapters(conn: sqlite3.Connection, series_ids: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    identifiers = {int(value) for value in series_ids}
    result: dict[int, list[dict[str, Any]]] = {value: [] for value in identifiers}
    if not identifiers:
        return result
    params = (json.dumps(sorted(identifiers)),)
    positions = {
        series_id: {identity: index for index, identity in enumerate(json.loads(raw_ids))}
        for series_id, raw_ids in conn.execute(
            "SELECT series_id, novel_ids_json FROM series_inventory WHERE series_id IN (SELECT value FROM json_each(?))",
            params,
        )
    }
    rows = conn.execute(
        """SELECT n.series_id, n.novel_id, n.title, n.create_date, n.text_length
           FROM novels n JOIN novel_texts nt ON nt.novel_id = n.novel_id
           LEFT JOIN rescue_overrides ro ON ro.item_type = 'novel' AND ro.item_id = n.novel_id
           WHERE n.series_id IN (SELECT value FROM json_each(?)) AND nt.has_content = 1
             AND COALESCE(ro.action, '') != 'exclude'
           ORDER BY n.series_id, n.create_date, n.novel_id""",
        params,
    )
    for row in rows:
        series_id = row['series_id']
        order = positions.get(series_id)
        result[series_id].append({**row, 'historical': order is not None and row['novel_id'] not in order})
    for series_id, order in positions.items():
        result[series_id].sort(key=lambda row: order.get(row['novel_id'], len(order)))
    return result
