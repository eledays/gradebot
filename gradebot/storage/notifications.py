import json
import sqlite3
import time
from collections.abc import Sequence
from contextlib import nullcontext

from ..messages import messages
from ..presentation import bold, create_view, paginate, table_link
from ..sheets import Sheet
from .connection import Connection


class NotificationStore(Connection):
    """SQLite operations for notifications."""

    def due_notification_ids(self, now: float) -> list[int]:
        """Select the next batch without retaining stale message bodies."""
        return [row["id"] for row in self.all(
            "SELECT id FROM outbox WHERE status='pending' AND next_attempt<=? "
            "ORDER BY next_attempt,id LIMIT 100", (now,),
        )]

    def due_notification(self, notification_id: int, now: float) -> sqlite3.Row | None:
        """Read current content and eligibility immediately before delivery."""
        return self.conn.execute(
            "SELECT * FROM outbox WHERE id=? AND status='pending' AND next_attempt<=?",
            (notification_id, now),
        ).fetchone()

    def snapshot(
        self, user_id: int, sheet_id: int, grades: dict[str, str], notifications: Sequence[str]
    ) -> None:
        """Persist grades and queue detected changes within an enclosing scan if present."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            self.conn.execute(
                "INSERT INTO snapshots(user_id,sheet_id,grades) "
                "VALUES((SELECT id FROM users WHERE telegram_id=?),?,?) ON CONFLICT(user_id,sheet_id) "
                "DO UPDATE SET grades=excluded.grades",
                (user_id, sheet_id, json.dumps(grades)),
            )
            for text in notifications:
                self.queue(user_id, text.splitlines(), kind="grades")

    def cache(self, sheet_id: int, parsed: Sheet, fetched_at: float | None = None) -> None:
        """Persist the latest successfully parsed sheet rows."""
        self.conn.execute(
            "INSERT INTO sheet_cache VALUES(?,?,?) ON CONFLICT(sheet_id) "
            "DO UPDATE SET rows=excluded.rows,fetched_at=excluded.fetched_at",
            (sheet_id, json.dumps(parsed.rows), time.time() if fetched_at is None else fetched_at),
        )

    def touch_cache(self, sheet_id: int, fetched_at: float) -> None:
        """Refresh a cache timestamp when the parsed rows have not changed."""
        self.conn.execute("UPDATE sheet_cache SET fetched_at=? WHERE sheet_id=?", (fetched_at, sheet_id))

    def queue(
        self,
        user_id: int,
        lines: Sequence[str],
        *,
        kind: str = "grades",
        actions: object = None,
        admin: bool = False,
        grade_sections: dict[int, list[str]] | None = None,
    ) -> int:
        """Enqueue a notification and its view in the current transaction."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN")
            view_id, pages = create_view(self, user_id, lines, admin=admin, actions=actions)
            cursor = self.conn.execute(
                "INSERT INTO outbox(user_id,text,view_id,kind,created_at,grade_sections) VALUES(?,?,?,?,?,?)",
                (
                    user_id,
                    pages[0],
                    view_id,
                    kind,
                    time.time(),
                    json.dumps(grade_sections) if grade_sections is not None else None,
                ),
            )
            return int(cursor.lastrowid)

    def _prune_grade_notifications(self, sheet_ids: Sequence[int], *, keep_unidentified: bool = False) -> None:
        """Remove deleted sheets from pending grade messages without losing other sheets' changes."""
        removed = set(sheet_ids)
        if not removed:
            return
        for item in self.all(
            "SELECT id,view_id,grade_sections FROM outbox WHERE status='pending' AND kind='grades'"
        ):
            payload = item["grade_sections"]
            if payload is None:
                if keep_unidentified:
                    continue
                # Old queued messages have no sheet identity, so their freshness cannot be checked.
                self.conn.execute("DELETE FROM outbox WHERE id=?", (item["id"],))
                if item["view_id"]:
                    self.conn.execute("DELETE FROM views WHERE id=?", (item["view_id"],))
                continue
            sections = json.loads(payload)
            kept = {key: lines for key, lines in sections.items() if int(key) not in removed}
            if len(kept) == len(sections):
                continue
            if not kept:
                self.conn.execute("DELETE FROM outbox WHERE id=?", (item["id"],))
                if item["view_id"]:
                    self.conn.execute("DELETE FROM views WHERE id=?", (item["view_id"],))
                continue
            lines = [bold("Найдены новые оценки"), ""]
            for section_lines in kept.values():
                lines.extend(section_lines)
            pages = paginate(lines)
            self.conn.execute(
                "UPDATE outbox SET text=?,grade_sections=? WHERE id=?",
                (pages[0], json.dumps(kept), item["id"]),
            )
            if item["view_id"]:
                self.conn.execute("UPDATE views SET pages=? WHERE id=?", (json.dumps(pages), item["view_id"]))

    def notification_users(self) -> list[sqlite3.Row]:
        """Activated users with access, including an administrator outside the member list."""
        return self.all(
            "SELECT u.* FROM users u WHERE (u.telegram_id=? "
            "OR EXISTS (SELECT 1 FROM members m WHERE m.id=u.telegram_id)) "
            "AND NOT EXISTS (SELECT 1 FROM blocked_users b WHERE b.id=u.telegram_id)",
            (self.admin_id(),),
        )

    def broadcast_table(self, title: str, url: str) -> None:
        """Queue a new-sheet announcement for active users."""
        self.broadcast_sheets([(title, url)])

    def broadcast_sheets(self, sheets: Sequence[tuple[str, str]], *, skip: int | None = None) -> None:
        """Queue one announcement per user for all newly approved sheets."""
        if not sheets:
            return
        links = [table_link(self.grade_display_title(title, url), url) for title, url in sheets]
        key = "notifications.new_sheet" if len(sheets) == 1 else "notifications.new_sheets"
        announcement = [messages.render(key), *links]
        for user in self.notification_users():
            if user["telegram_id"] != skip:
                self.queue(user["telegram_id"], announcement, kind="table")

    def view(self, view_id: str) -> sqlite3.Row | None:
        """Return a saved pagination view."""
        rows = self.all("SELECT * FROM views WHERE id=?", (view_id,))
        return rows[0] if rows else None

    def store_view(self, view_id: str, owner: int, pages: list[str], admin: bool, actions: object) -> None:
        """Persist pages and buttons for an owner-scoped message view."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            self.conn.execute(
                "INSERT INTO views(id,owner,pages,admin,actions,created_at) VALUES(?,?,?,?,?,?)",
                (view_id, owner, json.dumps(pages), int(admin), json.dumps(actions), time.time()),
            )
