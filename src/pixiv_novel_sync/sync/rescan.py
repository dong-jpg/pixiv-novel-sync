"""Bounded bookmark sweeps coexist with frequent newest-page checks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def migrate_rescans(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS archive_refreshes(
        novel_id INTEGER PRIMARY KEY REFERENCES novels(novel_id) ON DELETE CASCADE,
        checked_at TEXT NOT NULL)"""
    )


class BookmarkSweep:
    def __init__(self, db, user_id, restrict, days, page_limit, *, now=None):
        self.db, self.initial = db, {"user_id": user_id, "restrict": restrict}
        self.key = f"bookmark_sweep_v1:{user_id}:{restrict}"
        self.now = now or datetime.now(timezone.utc)
        saved = db.get_watermark(self.key)
        self.state = saved if isinstance(saved, dict) else {}
        self.current = dict(self.initial)
        self.page_limit = page_limit
        self.head_only = False
        self.checking_head = False
        self.unchanged_pages = 0
        try:
            baseline = datetime.fromisoformat(self.state.get("completed_at") or self.state["baseline_at"])
            if baseline.tzinfo is None:
                raise ValueError
        except (KeyError, ValueError, TypeError):
            baseline = self.now
            self.state = {"baseline_at": self.now.isoformat()}
        self.state.setdefault("baseline_at", baseline.isoformat())
        self.active = days > 0 and bool(self.state.get("started_at") or self.now >= baseline + timedelta(days=days))
        self.backfill = not self.state.get("completed_at") or bool(self.state.get("cursor"))
        if self.active:
            self.state.setdefault("started_at", self.now.isoformat())
        if self.active or self.backfill:
            for name in ("cursor", "retry_cursor", "head_cursor"):
                if name == "cursor" or name in self.state:
                    if not self._valid_cursor(self.state.get(name)):
                        self.state[name] = dict(self.initial)
            if page_limit == 1 and self.has_cursor():
                self.head_only = not self.state.get("head_only", False)
                self.state["head_only"] = self.head_only
            self.save()

    def _valid_cursor(self, cursor):
        if not isinstance(cursor, dict) or any(cursor.get(key) != value for key, value in self.initial.items()):
            return False
        extra = set(cursor) - set(self.initial)
        return extra in (set(), {"offset"}, {"max_bookmark_id"}) and all(
            type(cursor[key]) is int and 0 <= cursor[key] <= 2**63 - 1 for key in extra
        )

    def save(self):
        self.db.update_watermark(self.key, self.state)

    def has_cursor(self):
        return any(self.state.get("cursor", {}).get(key, 0) for key in ("offset", "max_bookmark_id"))

    def initial_query(self):
        if (self.active or self.backfill) and self.page_limit == 1 and not self.head_only:
            self.current = dict(self.state["cursor"])
        return self.current

    def needs_refresh(self, novel_id, archived=None):
        if not self.active or self.head_only:
            return False
        if archived is not None:
            return not archived["archive_checked_at"] or archived["archive_checked_at"] < self.state["started_at"]
        row = self.db.conn.execute(
            "SELECT checked_at FROM archive_refreshes WHERE novel_id=?", (novel_id,)
        ).fetchone()
        return row is None or row[0] < self.state["started_at"]

    def can_stop_incremental(self, page_number, *, page_unchanged):
        self.unchanged_pages = self.unchanged_pages + 1 if page_unchanged else 0
        if (self.active or not self.state.get("completed_at") or self.unchanged_pages < 2
                or self.state.get("retry_cursor") or self.checking_head):
            return False
        if self.backfill:
            self.state.pop("cursor", None)
            self.state.pop("head_only", None)
            self.save()
        return True

    def defer_page(self):
        if not self.head_only and (self.active or self.backfill) and not self.state.get("retry_cursor"):
            self.state["retry_cursor"] = dict(self.current)
            self.save()

    def next_query(self, parsed, page_number, *, page_ok, page_all_new=False):
        if not (self.active or self.backfill) and parsed and page_all_new:
            self.backfill = True
            self.state["cursor"] = dict(self.current)
        if not (self.active or self.backfill) or self.head_only:
            self.current = parsed
            return parsed
        if not page_ok:
            self.defer_page()
        if parsed and self.page_limit > 1 and self.has_cursor() and (page_number == 1 or self.checking_head):
            if page_all_new:
                self.state["head_cursor"] = parsed
                self.save()
            elif self.checking_head:
                self.state.pop("head_cursor", None)
                self.save()
            self.checking_head = "head_cursor" in self.state
            self.current = dict(self.state.get("head_cursor") or self.state["cursor"])
            return self.current
        if not page_ok and parsed and page_number == 1:
            self.current = parsed
            return parsed
        if parsed is None and self.state.get("retry_cursor"):
            self.state["cursor"] = self.state.pop("retry_cursor")
            self.state.pop("head_cursor", None)
        elif parsed is None:
            completed = self.now.isoformat() if self.active else self.state.get("completed_at") or self.now.isoformat()
            self.state = {"baseline_at": self.state["baseline_at"], "completed_at": completed}
        else:
            field = "max_bookmark_id" if "max_bookmark_id" in parsed else "offset"
            offset = parsed.get(field)
            if isinstance(offset, str) and offset.isdecimal():
                offset = int(offset)
            if type(offset) is not int or offset < 0:
                return parsed  # Unknown cursor shape cannot become a durable remote target.
            self.state["cursor"] = {**self.initial, field: offset}
        self.save()
        self.current = parsed
        return parsed


def record_refresh(db, novel_id):
    db.conn.execute(
        "INSERT INTO archive_refreshes(novel_id,checked_at) VALUES(?,?) "
        "ON CONFLICT(novel_id) DO UPDATE SET checked_at=excluded.checked_at",
        (novel_id, datetime.now(timezone.utc).isoformat()),
    )
