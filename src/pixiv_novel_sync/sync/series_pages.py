from __future__ import annotations

import hashlib
import json
from urllib.parse import parse_qs, urlsplit

from .pages import field, read_list_page
from .utils import positive_pixiv_id, response_is_auth_failed, response_is_rate_limited


MAX_CHAPTERS = 10000


def series_chapter_count(detail, series_id, *, expected=None):
    for key in ('id', 'series_id'):
        identity = field(detail, key)
        if identity is not None and positive_pixiv_id(identity) != series_id:
            raise ValueError('系列详情与请求不匹配')
    count = field(detail, 'content_count', expected)
    if isinstance(count, str) and count.isascii() and count.isdecimal() and len(count) <= 5:
        count = int(count)
    if type(count) is not int or not 0 <= count <= MAX_CHAPTERS:
        raise ValueError('系列声明的章节总数无效')
    if expected is not None and count != expected:
        raise ValueError('系列续页的章节总数与首页不符')
    return count


def series_cursor(url, series_id, previous):
    if url is None:
        return None
    parsed = urlsplit(url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    if (parsed.scheme != "https" or parsed.netloc != "app-api.pixiv.net" or parsed.fragment
            or parsed.path != "/v2/novel/series" or set(params) - {"series_id", "filter", "last_order"}
            or any(len(values) != 1 for values in params.values())
            or positive_pixiv_id(params.get("series_id", [series_id])[0]) != series_id
            or params.get("filter", ["for_ios"]) != ["for_ios"]):
        raise ValueError("系列续页不匹配")
    cursor = positive_pixiv_id(params.get("last_order", [None])[0])
    if cursor <= previous:
        raise ValueError("系列游标未前进")
    return cursor


class SeriesPages:
    def __init__(self, db, series_id, limit):
        self.db, self.series_id, self.limit = db, series_id, limit
        self.saved = db.get_watermark("series_pages_v1", str(series_id)) or {}
        self.ids = []
        self.complete = False
        self.reason = None
        self.first_cursor = None

    def _save(self, state):
        self.db.update_watermark("series_pages_v1", state, str(self.series_id))

    def _clear(self):
        self.db.conn.execute("DELETE FROM sync_watermarks WHERE sync_type='series_pages_v1' AND key=?",
                             (str(self.series_id),))

    def first(self, request):
        if self.limit == 1 and self.saved.get("next") and self.saved.get("first"):
            return self.saved["first"], False
        return request(), True

    def recent_inventory(self, days):
        if not days or self.saved:
            return None
        row = self.db.conn.execute(
            """SELECT inventory.novel_ids_json, json_extract(visit.value_json,'$.first_cursor')
               FROM series_inventory inventory JOIN sync_watermarks visit
                 ON visit.sync_type='subscribed_series_visit' AND visit.key=?
               JOIN series s ON s.series_id=inventory.series_id
               WHERE inventory.series_id=? AND s.status='normal' AND s.is_subscribed=1
                 AND julianday('now')-julianday(inventory.observed_at) BETWEEN 0 AND ?""",
            (str(self.series_id), self.series_id, days),
        ).fetchone()
        if row is None or row[1] is None:
            return None
        try:
            ids = json.loads(row[0])
            if (isinstance(ids, list) and 0 < len(ids) <= MAX_CHAPTERS
                    and all(type(value) is int and 0 < value < 2**63 for value in ids) and len(set(ids)) == len(ids)):
                return ids, row[1]
        except (ValueError, TypeError):
            pass
        return None

    def unchanged_head(self, data, expected, recent):
        if not recent or not field(data, 'next_url'):
            return False
        ids, previous_cursor = recent
        _, head, url = read_list_page(data, 'novels')
        cursor = series_cursor(url, self.series_id, 0)
        if len(ids) != expected or len(head) >= expected or head != ids[:len(head)] or cursor != previous_cursor:
            return False
        self.first_cursor = cursor
        return True

    def collect(self, first, fetched_head, expected, request, check_cancel):
        fresh = []
        saved = self.saved
        try:
            _, head, url = read_list_page(first, "novels")
            first_cursor = series_cursor(url, self.series_id, 0)
            self.first_cursor = first_cursor
            if not 0 <= expected <= MAX_CHAPTERS:
                raise ValueError("系列声明的章节总数无效")
            matches = (bool(saved.get("ids")) and saved.get("expected") == expected and saved.get("head") == head
                       and saved.get("first_cursor") == first_cursor)
            if not matches and saved:
                self._clear()
            prefix = list(saved["ids"]) if matches else list(head)
            if len(prefix) != len(set(prefix)) or len(prefix) > expected:
                raise ValueError("系列目录数量异常")
            fresh = list(head) if fetched_head else []
            cursor = saved.get("next") if matches else first_cursor
            remaining = self.limit - int(fetched_head)
            if matches and saved.get("verify"):
                cursor = None
            while cursor is not None and remaining:
                check_cancel()
                page = request(cursor)
                if response_is_auth_failed(page) or response_is_rate_limited(page):
                    self.reason = "auth_failed" if response_is_auth_failed(page) else "rate_limited"
                    return fresh
                series_chapter_count(field(page, 'novel_series_detail'), self.series_id, expected=expected)
                _, identifiers, next_url = read_list_page(page, "novels")
                next_cursor = series_cursor(next_url, self.series_id, cursor)
                if set(prefix).intersection(identifiers) or len(prefix) + len(identifiers) > expected:
                    raise ValueError("系列目录有重复或数量不符")
                prefix.extend(identifiers)
                fresh.extend(identifiers)
                cursor = next_cursor
                remaining -= 1
            check_cancel()
            if cursor is None and len(prefix) != expected:
                raise ValueError("系列末页与声明数量不符")
            if cursor is None and fetched_head:
                digest = hashlib.sha256(b''.join(identity.to_bytes(8, 'big') for identity in prefix)).hexdigest()
                self.ids = prefix
                self.complete = not matches or saved.get("previous_digest") == digest
                if not self.complete:
                    self._save({"previous_digest": digest})
                return prefix
            detail = field(first, "novel_series_detail") or {}
            user = field(detail, "user")
            meta = {name: field(detail, name) for name in ("title", "caption", "content_count")}
            if user:
                meta["user"] = {name: field(user, name) for name in ("id", "name", "account")}
            self._save({"expected": expected, "head": head, "first_cursor": first_cursor,
                        "ids": prefix, "next": cursor, "verify": cursor is None,
                        "previous_digest": saved.get("previous_digest"),
                        "first": {"novels": [{"id": identity} for identity in head], "next_url": url,
                                  "novel_series_detail": meta}})
        except (AttributeError, TypeError, ValueError, KeyError, OverflowError):
            self.reason = "invalid_series_page"
            if saved:
                self._clear()
        return fresh

    def publish(self):
        from .series_inventory import remember_order

        with self.db.transaction():
            if self.ids:
                if not remember_order(self.db, self.series_id, self.ids, len(self.ids)):
                    raise ValueError("系列目录不能发布")
            self._clear()
