import hashlib
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from zoneinfo import ZoneInfo

from ..birthdays import MAX_REMINDER_DAYS, MAX_REMINDER_HOURS, REMINDER_KINDS, Birthday, name_key
from ..messages import messages
from .connection import Connection


class BirthdayStore(Connection):
    """SQLite operations for birthdays."""

    def _birthday_digest(self, key: str) -> bytes:
        """Match a roster name without storing a second copy of an erased identity."""
        salt = self.conn.execute("SELECT value FROM settings WHERE key='birthday_salt'").fetchone()[0]
        return hashlib.sha256((salt + key).encode()).digest()

    def preserve_birthday_privacy(self, user_id: int) -> None:
        """Keep an opt-out when a profile disappears or changes its roster name."""
        row = self.conn.execute(
            "SELECT name FROM users WHERE telegram_id=? AND birthday_public=0", (user_id,)
        ).fetchone()
        if row:
            self.conn.execute(
                "INSERT OR IGNORE INTO private_birthdays VALUES(?)",
                (self._birthday_digest(name_key(row["name"])),),
            )
            self._discard_pending_birthdays()

    def birthday_suppressed(self, key: str) -> bool:
        """Check detached opt-outs, including after an Excel replacement."""
        return bool(self.all("SELECT 1 FROM private_birthdays WHERE digest=?", (self._birthday_digest(key),)))

    def birthday_count(self) -> int:
        """Return the optional roster size without exposing its personal data."""
        return int(self.all("SELECT COUNT(*) FROM birthdays")[0][0])

    def upcoming_birthdays(self, user_id: int, today: date) -> list[tuple[date, Birthday]]:
        """List visible birthdays in order of their next occurrence."""
        hidden = {
            name_key(user["name"])
            for user in self.notification_users()
            if user["telegram_id"] != user_id and not user["birthday_public"]
        }
        own = self.user_name(user_id)
        own_key = name_key(own) if own else None
        entries = [
            Birthday(row["name"], row["month"], row["day"])
            for row in self.all("SELECT * FROM birthdays ORDER BY name_key")
            if row["name_key"] not in hidden
            and (row["name_key"] == own_key or not self.birthday_suppressed(row["name_key"]))
        ]
        return sorted(((item.next_occurrence(today), item) for item in entries), key=lambda entry: entry[0])

    def _discard_pending_birthdays(self, recipient: int | None = None, kind: str | None = None) -> None:
        """Invalidate unsent content before a roster, identity, or privacy change."""
        where = "kind LIKE 'birthday_%' AND status='pending'"
        args: tuple[object, ...] = ()
        if recipient is not None and kind is not None:
            where += " AND user_id=? AND kind=?"
            args = (recipient, kind)
        self.conn.execute(
            f"DELETE FROM birthday_events WHERE outbox_id IN (SELECT id FROM outbox WHERE {where})", args
        )
        self.conn.execute(f"DELETE FROM views WHERE id IN (SELECT view_id FROM outbox WHERE {where})", args)
        self.conn.execute(f"DELETE FROM outbox WHERE {where}", args)

    def replace_birthdays(self, entries: Sequence[Birthday]) -> None:
        """Replace the entire roster, preserving privacy settings and sent-event deduplication."""
        with self.conn:
            self._discard_pending_birthdays()
            self.conn.execute("DELETE FROM birthdays")
            self.conn.executemany(
                "INSERT INTO birthdays VALUES(?,?,?,?)",
                [(name_key(item.name), item.name, item.month, item.day) for item in entries],
            )

    def birthday_preferences(self, user_id: int) -> tuple[bool, bool] | None:
        """Read independent public reminders and private greetings preferences."""
        rows = self.all("SELECT birthday_public,birthday_greeting FROM users WHERE telegram_id=?", (user_id,))
        return (bool(rows[0][0]), bool(rows[0][1])) if rows else None

    def notification_settings(self, user_id: int) -> dict[str, bool] | None:
        """Read all notification switches for the user's settings panel."""
        rows = self.all(
            "SELECT notifications,birthday_public,birthday_greeting FROM users WHERE telegram_id=?",
            (user_id,),
        )
        if not rows:
            return None
        return {"grades": bool(rows[0][0]), "public": bool(rows[0][1]), "greeting": bool(rows[0][2])}

    def toggle_birthday_preference(self, user_id: int, preference: str) -> bool:
        """Change a privacy choice and discard unsent content that could contradict it."""
        if preference not in {"public", "greeting"}:
            raise ValueError("Unknown birthday preference")
        column = "birthday_" + preference
        with self.conn:
            self._discard_pending_birthdays()
            self.conn.execute(f"UPDATE users SET {column}=1-{column} WHERE telegram_id=?", (user_id,))
            preferences = self.birthday_preferences(user_id)
            if preference == "public" and preferences and preferences[0]:
                key = name_key(self.user_name(user_id))
                self.conn.execute(
                    "DELETE FROM private_birthdays WHERE digest=?", (self._birthday_digest(key),)
                )
            index = 0 if preference == "public" else 1
            return bool(preferences and preferences[index])

    def birthday_reminders(self, user_id: int) -> sqlite3.Row | None:
        """Read the recipient's three switches and advance intervals."""
        return self.conn.execute(
            "SELECT reminder_early,reminder_short,reminder_today,reminder_days,reminder_hours "
            "FROM users WHERE telegram_id=?",
            (user_id,),
        ).fetchone()

    def toggle_birthday_reminder(self, user_id: int, reminder: str) -> None:
        """Toggle an incoming reminder and rebuild only that type's pending notices."""
        kind = REMINDER_KINDS[reminder]
        column = f"reminder_{reminder}"
        with self.conn:
            self._discard_pending_birthdays(user_id, kind)
            self.conn.execute(f"UPDATE users SET {column}=1-{column} WHERE telegram_id=?", (user_id,))

    def set_birthday_reminder_interval(self, user_id: int, unit: str, amount: int) -> None:
        """Save a lead time and invalidate pending notices based on the old interval."""
        limits = {"days": (MAX_REMINDER_DAYS, "early"), "hours": (MAX_REMINDER_HOURS, "short")}
        maximum, reminder = limits[unit]
        if not 1 <= amount <= maximum:
            raise ValueError("Invalid birthday reminder interval")
        with self.conn:
            changed = self.conn.execute(
                f"UPDATE users SET reminder_{unit}=? WHERE telegram_id=? AND reminder_{unit}!=?",
                (amount, user_id, amount),
            )
            if changed.rowcount:
                self._discard_pending_birthdays(user_id, REMINDER_KINDS[reminder])

    def _queue_birthday_event(
        self, birthday: Birthday, occurrence: date, recipient: int, kind: str, today: date
    ) -> bool:
        """Queue one event if its durable recipient and occurrence key is new."""
        args = (name_key(birthday.name), occurrence.isoformat(), kind, recipient)
        if self.all(
            "SELECT 1 FROM birthday_events WHERE name_key=? AND occurrence=? AND kind=? AND recipient=?", args
        ):
            return False
        text = messages.render_with_optional_fields(
            "birthdays." + kind, name=birthday.name, date=occurrence.strftime("%d.%m")
        )
        identifier = self.queue(recipient, [text], kind=kind)
        self.conn.execute(
            "INSERT INTO birthday_events VALUES(?,?,?,?,?,?)", (*args, today.isoformat(), identifier)
        )
        return True

    def enqueue_birthdays(self, now: datetime | None = None) -> int:
        """Queue due Moscow-time events atomically, once per recipient, type and birthday."""
        now = (now or datetime.now(ZoneInfo("Europe/Moscow"))).astimezone(ZoneInfo("Europe/Moscow"))
        today = now.date()
        count = 0
        with self.conn:
            # queue() must join this transaction: the outbox and deduplication ledger commit together.
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN")
            # Never deliver a delayed reminder or congratulations on a later calendar day.
            expired = self.all(
                "SELECT e.outbox_id,o.view_id FROM birthday_events e JOIN outbox o "
                "ON o.id=e.outbox_id WHERE o.status='pending' AND e.send_on<?",
                (today.isoformat(),),
            )
            for item in expired:
                self.conn.execute("DELETE FROM outbox WHERE id=?", (item["outbox_id"],))
                self.conn.execute("DELETE FROM views WHERE id=?", (item["view_id"],))
            users = self.notification_users()
            names = {user["telegram_id"]: name_key(user["name"]) for user in users}
            hidden = {names[user["telegram_id"]] for user in users if not user["birthday_public"]}
            for row in self.all("SELECT * FROM birthdays ORDER BY name_key"):
                if self.birthday_suppressed(row["name_key"]):
                    hidden.add(row["name_key"])
                birthday = Birthday(row["name"], row["month"], row["day"])
                occurrence = birthday.next_occurrence(today)
                days_left = (occurrence - today).days
                if days_left > MAX_REMINDER_DAYS:
                    continue
                birthday_at = datetime.combine(occurrence, clock_time(9), now.tzinfo)
                for user in users:
                    recipient = user["telegram_id"]
                    if names[recipient] == row["name_key"]:
                        if days_left == 0 and now >= birthday_at and user["birthday_greeting"]:
                            count += self._queue_birthday_event(
                                birthday, occurrence, recipient, "birthday_greeting", today
                            )
                        continue
                    if row["name_key"] in hidden:
                        continue
                    if user["reminder_early"] and days_left == user["reminder_days"] and now.hour >= 9:
                        count += self._queue_birthday_event(
                            birthday, occurrence, recipient, "birthday_soon", today
                        )
                    if user["reminder_short"] and days_left <= (MAX_REMINDER_HOURS + 23) // 24:
                        due = birthday_at - timedelta(hours=user["reminder_hours"])
                        if due.date() == today and due <= now < birthday_at:
                            count += self._queue_birthday_event(
                                birthday, occurrence, recipient, "birthday_short", today
                            )
                    if user["reminder_today"] and days_left == 0 and now >= birthday_at:
                        count += self._queue_birthday_event(
                            birthday, occurrence, recipient, "birthday_today", today
                        )
        return count

    def birthday_delivery_allowed(self, outbox_id: int, today: date | None = None) -> bool:
        """Recheck roster, identity, privacy and date immediately before an awaited send."""
        now = datetime.now(ZoneInfo("Europe/Moscow"))
        today = today or now.date()
        events = self.all("SELECT * FROM birthday_events WHERE outbox_id=?", (outbox_id,))
        if not events:
            return False
        event = events[0]
        rows = self.all("SELECT * FROM birthdays WHERE name_key=?", (event["name_key"],))
        if not rows or event["send_on"] != today.isoformat():
            return False
        users = self.notification_users()
        recipient = next((user for user in users if user["telegram_id"] == event["recipient"]), None)
        if recipient is None:
            return False
        own = name_key(recipient["name"]) == event["name_key"]
        if event["kind"] == "birthday_greeting":
            return own and bool(recipient["birthday_greeting"])
        if event["kind"] == "birthday_short" and event["occurrence"] == today.isoformat() and now.hour >= 9:
            return False
        reminder = next(key for key, kind in REMINDER_KINDS.items() if kind == event["kind"])
        if not recipient[f"reminder_{reminder}"]:
            return False
        return (
            not own
            and not self.birthday_suppressed(event["name_key"])
            and all(user["birthday_public"] for user in users if name_key(user["name"]) == event["name_key"])
        )
