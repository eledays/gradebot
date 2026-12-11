import json
import sqlite3
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import NotRequired, TypedDict
from zoneinfo import ZoneInfo

from .birthdays import MAX_REMINDER_DAYS, MAX_REMINDER_HOURS, REMINDER_KINDS, Birthday, name_key
from .logging_setup import audit
from .messages import messages
from .presentation import bold, create_view, paginate, table_link
from .schema import initialize_database
from .sheets import Sheet, SheetError, sheet_url, tokens, valid_name
from .structure import (
    LEGACY_TITLE_SEPARATOR,
    TITLE_SEPARATOR,
    header_signature,
    sheet_group_title,
    tab_name_from_title,
    workbook_url,
)


class WorkbookTab(TypedDict):
    """A discoverable tab in a Google workbook."""

    name: str
    url: str


class ConfiguredSheet(TypedDict):
    """A validated tab selected for storage."""

    title: str
    tab_name: str
    url: str
    rows: list[list[str]]
    header: int
    header_start: int | None
    columns: list[int]
    grade_columns: list[int]


class WorkbookDraft(TypedDict):
    """Validated workbook setup persisted by the database layer."""

    configured: list[ConfiguredSheet]
    tabs: list[WorkbookTab]
    title: str
    url: NotRequired[str]
    proposer: NotRequired[int]
    proposal_id: NotRequired[int]
    extension_source: NotRequired[int]
    all_tabs: NotRequired[list[WorkbookTab]]


class ExtensionWorkbook(TypedDict):
    """An existing workbook and its tabs already stored in the database."""

    id: int
    title: str
    url: str
    existing_urls: list[str]


class WorkbookRemoval(TypedDict):
    """A workbook and the exact set of sheets awaiting deletion."""

    id: int
    title: str
    sheet_ids: list[int]


class RemovedSheet(TypedDict):
    """The parent workbook left after removing an approved sheet."""

    workbook_id: int
    workbook_title: str
    workbook_empty: bool


class DuplicateTitleError(ValueError):
    pass


def normalized_title(title: str) -> str:
    """Normalize a sheet title for duplicate detection."""
    return " ".join(title.casefold().replace("ё", "е").split())


class Database:
    def __init__(self, path: str) -> None:
        """Open the database and apply schema migrations."""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        initialize_database(self.conn)

    def execute(self, sql: str, args: Sequence[object] = ()) -> sqlite3.Cursor:
        """Execute a statement and commit it outside an existing transaction."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            return self.conn.execute(sql, args)

    def all(self, sql: str, args: Sequence[object] = ()) -> list[sqlite3.Row]:
        """Fetch all rows for a read-only query."""
        return self.conn.execute(sql, args).fetchall()

    def admin_id(self) -> int | None:
        """Return the configured administrator ID."""
        row = self.conn.execute("SELECT value FROM settings WHERE key='admin'").fetchone()
        return int(row[0]) if row else None

    def register(self, user_id: int, name: str) -> None:
        """Internal administrator/test helper."""
        self.grant_members([(user_id, "", name)])
        self.activate(user_id)

    def register_admin(self, user_id: int, username: str | None, name: str) -> bool:
        """Create the administrator's member and active profile after name entry."""
        with self.conn:
            if user_id != self.admin_id() or self.blocked(user_id):
                return False
            self.conn.execute(
                "INSERT INTO members(id,name,username) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name,username=excluded.username",
                (user_id, name, username or ""),
            )
            self._save_name(user_id, name)
        return True

    def authorized(self, user_id: int) -> bool:
        """Check whether a user may interact with the bot."""
        return not self.blocked(user_id) and (
            user_id == self.admin_id() or bool(self.all("SELECT id FROM members WHERE id=?", (user_id,)))
        )

    def blocked(self, user_id: int) -> bool:
        """Check whether a user is denied access."""
        return bool(self.all("SELECT 1 FROM blocked_users WHERE id=?", (user_id,)))

    def create_invitation(self, lifetime: int = 86400) -> str:
        """Create an expiring shared invitation token."""
        import secrets
        token = secrets.token_urlsafe(24)
        self.execute("INSERT INTO invitations VALUES(?,?)", (token, time.time() + lifetime))
        return token

    def invitation_valid(self, token: str) -> bool:
        """Check whether an invitation is still usable."""
        return bool(self.all("SELECT 1 FROM invitations WHERE token=? AND expires_at>?", (token, time.time())))

    def begin_join(self, user_id: int, token: str) -> bool:
        """Save a pending invitation for name entry."""
        if self.blocked(user_id) or not self.invitation_valid(token):
            return False
        self.execute("INSERT INTO registration_drafts VALUES(?,?) ON CONFLICT(user_id) "
                     "DO UPDATE SET token=excluded.token", (user_id, token))
        return True

    def join(self, user_id: int, username: str | None, name: str, token: str) -> bool:
        """Activate a member after validating the invitation again."""
        with self.conn:
            if self.blocked(user_id) or not self.invitation_valid(token):
                return False
            self.conn.execute(
                "INSERT INTO members(id,name,username) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name,username=excluded.username",
                (user_id, name, username or ""),
            )
            self._save_name(user_id, name)
            self.conn.execute("DELETE FROM registration_drafts WHERE user_id=?", (user_id,))
        return True

    def change_name(self, user_id: int, name: str) -> bool:
        """Update a member name and clear stale grade comparisons."""
        with self.conn:
            result = self.conn.execute("UPDATE members SET name=? WHERE id=?", (name, user_id))
            if result.rowcount:
                self._save_name(user_id, name)
                self.conn.execute("DELETE FROM name_requests WHERE user_id=?", (user_id,))
        return bool(result.rowcount)

    def request_name(self, user_id: int, name: str) -> None:
        """Save a name change request for administrator review."""
        self.execute(
            "INSERT INTO name_requests VALUES(?,?,?) ON CONFLICT(user_id) "
            "DO UPDATE SET name=excluded.name,created_at=excluded.created_at",
            (user_id, name, time.time()),
        )

    def block(self, user_id: int) -> bool:
        """Prevent a user from joining and clear their private data."""
        if user_id == self.admin_id():
            return False
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO blocked_users VALUES(?)", (user_id,))
            self.revoke(user_id)
            self.conn.execute("DELETE FROM name_requests WHERE user_id=?", (user_id,))
            self.conn.execute("DELETE FROM registration_drafts WHERE user_id=?", (user_id,))
        return True

    def grant_members(self, entries: Iterable[tuple[int, str, str]]) -> None:
        """Grant access to the supplied members."""
        count = 0
        with self.conn:
            for user_id, username, name in entries:
                count += 1
                self.conn.execute(
                    "INSERT INTO members VALUES(?,?,?) ON CONFLICT(id) "
                    "DO UPDATE SET name=excluded.name,username=excluded.username",
                    (user_id, name, username),
                )
                if self.all("SELECT id FROM users WHERE telegram_id=?", (user_id,)):
                    self._save_name(user_id, name)
        if count:
            audit("members_granted", count=count)

    def activate(self, user_id: int) -> bool:
        """Create an active user record from a member."""
        member = self.all("SELECT name FROM members WHERE id=?", (user_id,))
        if not member:
            return False
        with self.conn:
            self._save_name(user_id, member[0]["name"])
        return True

    def _save_name(self, user_id: int, name: str) -> None:
        """Upsert an active name and invalidate stale grade state."""
        old = self.conn.execute("SELECT name FROM users WHERE telegram_id=?", (user_id,)).fetchone()
        self.conn.execute(
            "INSERT INTO users(telegram_id,name) VALUES(?,?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET name=excluded.name",
            (user_id, name),
        )
        if old and old[0] != name:
            self._discard_pending_birthdays()
            self.conn.execute("DELETE FROM snapshots WHERE user_id="
                              "(SELECT id FROM users WHERE telegram_id=?)", (user_id,))
            self.conn.execute(
                "DELETE FROM views WHERE owner=? AND admin=0 AND id NOT IN "
                "(SELECT view_id FROM outbox WHERE user_id=? AND status='pending' "
                "AND kind!='grades' AND view_id IS NOT NULL)",
                (user_id, user_id),
            )
            self.conn.execute(
                "DELETE FROM outbox WHERE user_id=? AND status='pending' AND kind='grades'", (user_id,)
            )

    def revoke(self, user_id: int) -> bool:
        """Remove a member, their active state, and queued messages."""
        with self.conn:
            result = self.conn.execute("DELETE FROM members WHERE id=?", (user_id,))
            self.conn.execute("DELETE FROM users WHERE telegram_id=?", (user_id,))
            self.conn.execute("DELETE FROM views WHERE owner=?", (user_id,))
            self.conn.execute("DELETE FROM outbox WHERE user_id=?", (user_id,))
        audit("member_revoked", count=int(bool(result.rowcount)))
        return bool(result.rowcount)

    def user_for_removal(self, local_id: int) -> sqlite3.Row | None:
        """Find an active user by local ID without exposing private data."""
        row = self.conn.execute(
            "SELECT id,telegram_id FROM users WHERE id=?", (local_id,)
        ).fetchone()
        return row

    def user_ids(self) -> list[sqlite3.Row]:
        """List local and Telegram IDs for CLI administration."""
        return self.all("SELECT id,telegram_id FROM users ORDER BY id")

    def remove_user(self, local_id: int, *, block: bool) -> bool:
        """Erase a user and related records, optionally barring another registration."""
        with self.conn:
            user = self.user_for_removal(local_id)
            if user is None or user["telegram_id"] == self.admin_id():
                return False
            telegram_id = int(user["telegram_id"])
            # A queued proposal embeds the proposer ID in rendered HTML; remove its view too.
            proposal_views = self.conn.execute(
                "SELECT view_id FROM outbox WHERE kind='proposal' AND "
                "instr(text, '<i>От пользователя ' || ? || '</i>')>0",
                (telegram_id,),
            ).fetchall()
            self.conn.execute(
                "DELETE FROM outbox WHERE kind='proposal' AND "
                "instr(text, '<i>От пользователя ' || ? || '</i>')>0",
                (telegram_id,),
            )
            for row in proposal_views:
                if row["view_id"] is not None:
                    self.conn.execute("DELETE FROM views WHERE id=?", (row["view_id"],))
            self.conn.execute(
                "DELETE FROM views WHERE owner=? AND admin=1 AND instr(pages, 'ID ' || ?)>0",
                (self.admin_id(), telegram_id),
            )
            self.conn.execute("UPDATE sheets SET proposer=0 WHERE proposer=?", (telegram_id,))
            self.conn.execute("DELETE FROM members WHERE id=?", (telegram_id,))
            self.conn.execute("DELETE FROM name_requests WHERE user_id=?", (telegram_id,))
            self.conn.execute("DELETE FROM registration_drafts WHERE user_id=?", (telegram_id,))
            self.conn.execute("DELETE FROM views WHERE owner=?", (telegram_id,))
            self.conn.execute("DELETE FROM outbox WHERE user_id=?", (telegram_id,))
            self.conn.execute("DELETE FROM users WHERE id=?", (local_id,))
            if block:
                self.conn.execute("INSERT OR IGNORE INTO blocked_users(id) VALUES(?)", (telegram_id,))
            else:
                self.conn.execute("DELETE FROM blocked_users WHERE id=?", (telegram_id,))
        audit("user_removed")
        return True

    def toggle_notifications(self, user_id: int) -> bool:
        """Toggle grade notifications and discard queued grades when disabled."""
        with self.conn:
            self.conn.execute("UPDATE users SET notifications=1-notifications WHERE telegram_id=?", (user_id,))
            enabled = self.all("SELECT notifications FROM users WHERE telegram_id=?", (user_id,))[0][0]
            if not enabled:
                self.conn.execute(
                    "DELETE FROM outbox WHERE user_id=? AND kind='grades' AND status='pending'", (user_id,)
                )
        return bool(enabled)

    def cleanup(self) -> None:
        """Remove expired invitations, views, and delivered messages."""
        cutoff = time.time() - 30 * 86400
        with self.conn:
            self.conn.execute("DELETE FROM invitations WHERE expires_at<?", (time.time(),))
            self.conn.execute("DELETE FROM registration_drafts WHERE token NOT IN (SELECT token FROM invitations)")
            self.conn.execute("DELETE FROM outbox WHERE status!='pending' AND created_at<?", (cutoff,))
            self.conn.execute(
                "DELETE FROM views WHERE created_at<? AND id NOT IN "
                "(SELECT view_id FROM outbox WHERE status='pending' AND view_id IS NOT NULL)",
                (cutoff,),
            )

    def title_exists(self, title: str) -> bool:
        """Find a sheet with the same normalized title."""
        key = normalized_title(title)
        return any(normalized_title(row["title"]) == key for row in self.all("SELECT title FROM sheets"))

    def _ensure_workbook(self, title: str, url: str) -> int:
        """Return the stored parent ID, creating it for a newly seen Google file."""
        base = workbook_url(url)
        existing = self.all("SELECT id FROM workbooks WHERE url=?", (base,))
        if existing:
            return int(existing[0]["id"])
        return int(self.conn.execute(
            "INSERT INTO workbooks(title,url,retain_empty) VALUES(?,?,0)", (title, base)
        ).lastrowid)

    def add_sheet(self, title: str, url: str, header_row: int, columns: Sequence[int],
                  proposer: int, status: str, *, parsed: Sheet | None = None, notify: bool = False,
                  workbook_id: int | None = None, tab_name: str | None = None) -> int:
        """Create a sheet and optionally queue a moderation or table message."""
        url = sheet_url(url)
        with nullcontext() if self.conn.in_transaction else self.conn:
            if self.title_exists(title):
                raise DuplicateTitleError(title)
            if workbook_id is None:
                workbook_id = self._ensure_workbook(title, url)
                group = self.all("SELECT title FROM sheets WHERE workbook_id=?", (workbook_id,))
                if group:
                    # Direct additions may arrive one tab at a time without a workbook draft.
                    shared = sheet_group_title([*group, {"title": title}])
                    if shared:
                        self.conn.execute("UPDATE workbooks SET title=? WHERE id=?", (shared, workbook_id))
                        for previous in group:
                            self.conn.execute(
                                "UPDATE sheets SET tab_name=? WHERE workbook_id=? AND title=?",
                                (tab_name_from_title(str(previous["title"]), shared), workbook_id,
                                 previous["title"]),
                            )
            workbook = self.all("SELECT title,url FROM workbooks WHERE id=?", (workbook_id,))
            if not workbook or workbook[0]["url"] != workbook_url(url):
                raise SheetError("Лист не принадлежит указанной таблице")
            if tab_name is None:
                tab_name = tab_name_from_title(title, str(workbook[0]["title"]))
            sheet_id = int(self.all("SELECT value FROM settings WHERE key='sheet_sequence'")[0][0]) + 1
            self.conn.execute("UPDATE settings SET value=? WHERE key='sheet_sequence'", (str(sheet_id),))
            self.conn.execute(
                "INSERT INTO sheets(id,title,url,header_row,name_columns,proposer,status,workbook_id,tab_name) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (sheet_id, title, url, header_row, json.dumps(columns), proposer, status, workbook_id, tab_name),
            )
            if parsed is not None:
                self.conn.execute("UPDATE sheets SET parser_options=? WHERE id=?", (
                    json.dumps({"header_start": parsed.header_start, "grade_columns": parsed.grade_columns}),
                    sheet_id,
                ))
                self.cache(sheet_id, parsed)
            if status == "approved" and notify:
                self.broadcast_table(title, url)
            if status == "pending" and notify:
                self.queue(
                    self.admin_id(),
                    [
                        bold(f"Предложение #{sheet_id}"),
                        table_link(title, url),
                        f"<i>От пользователя {proposer}</i>",
                    ],
                    kind="proposal",
                    admin=True,
                    actions=[[("Настроить", f"configure:{sheet_id}"), ("Отклонить", f"reject:{sheet_id}")]],
                )
        audit("sheet_added", sheet_id=sheet_id)
        return sheet_id

    def update_grade_columns(self, sheet_id: int, columns: Sequence[int], *,
                             expected_options: str, expected_signature: dict[str, object]) -> None:
        """Save selection and preserve comparisons for columns that remain enabled."""
        with self.conn:
            sheets = self.all("SELECT * FROM sheets WHERE id=? AND status='approved'", (sheet_id,))
            caches = self.all("SELECT rows FROM sheet_cache WHERE sheet_id=?", (sheet_id,))
            if not sheets or not caches:
                raise SheetError(messages.render("replies.columns_sheet_unavailable"))
            sheet = sheets[0]
            options = json.loads(sheet["parser_options"])
            rows = json.loads(caches[0]["rows"])
            signature = header_signature(rows, sheet["header_row"], options.get("header_start"))
            if sheet["parser_options"] != expected_options or signature != expected_signature:
                raise SheetError("Структура или настройки изменились. Открой /columns заново")
            old = Sheet(rows, sheet["header_row"], tuple(json.loads(sheet["name_columns"])), **options)
            options["grade_columns"] = sorted(columns)
            parsed = Sheet(rows, sheet["header_row"], old.name_columns, **options)
            for snapshot in self.all(
                "SELECT s.user_id,s.grades,u.name FROM snapshots s JOIN users u ON u.id=s.user_id "
                "WHERE s.sheet_id=?", (sheet_id,),
            ):
                previous = json.loads(snapshot["grades"])
                status, current = parsed.lookup(snapshot["name"])
                grades = {}
                for index, label in parsed.labels.items():
                    if index in old.labels:
                        grades[label] = previous.get(old.labels[index], "")
                    elif status == "found":
                        # Re-enabling a column starts from the current cached value.
                        grades[label] = current[label]
                self.conn.execute("UPDATE snapshots SET grades=? WHERE user_id=? AND sheet_id=?",
                                  (json.dumps(grades), snapshot["user_id"], sheet_id))
            self.conn.execute("UPDATE sheets SET parser_options=? WHERE id=?",
                              (json.dumps(options), sheet_id))

    def snapshot(self, user_id: int, sheet_id: int, grades: dict[str, str],
                 notifications: Sequence[str]) -> None:
        """Persist grades and queue detected changes."""
        with self.conn:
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

    def queue(self, user_id: int, lines: Sequence[str], *, kind: str = "grades",
              actions: object = None, admin: bool = False,
              grade_sections: dict[int, list[str]] | None = None) -> int:
        """Enqueue a notification and its view in the current transaction."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN")
            view_id, pages = create_view(self, user_id, lines, admin=admin, actions=actions)
            cursor = self.conn.execute(
                "INSERT INTO outbox(user_id,text,view_id,kind,created_at,grade_sections) "
                "VALUES(?,?,?,?,?,?)",
                (user_id, pages[0], view_id, kind, time.time(),
                 json.dumps(grade_sections) if grade_sections is not None else None),
            )
            return int(cursor.lastrowid)

    def birthday_count(self) -> int:
        """Return the optional roster size without exposing its personal data."""
        return int(self.all("SELECT COUNT(*) FROM birthdays")[0][0])

    def upcoming_birthdays(self, user_id: int, today: date) -> list[tuple[date, Birthday]]:
        """List visible birthdays in order of their next occurrence."""
        hidden = {name_key(user["name"]) for user in self.notification_users()
                  if user["telegram_id"] != user_id and not user["birthday_public"]}
        entries = [Birthday(row["name"], row["month"], row["day"])
                   for row in self.all("SELECT * FROM birthdays ORDER BY name_key") if row["name_key"] not in hidden]
        return sorted(((item.next_occurrence(today), item) for item in entries), key=lambda entry: entry[0])

    def _discard_pending_birthdays(self, recipient: int | None = None, kind: str | None = None) -> None:
        """Invalidate unsent content before a roster, identity, or privacy change."""
        where = "kind LIKE 'birthday_%' AND status='pending'"
        args: tuple[object, ...] = ()
        if recipient is not None and kind is not None:
            where += " AND user_id=? AND kind=?"
            args = (recipient, kind)
        self.conn.execute(f"DELETE FROM birthday_events WHERE outbox_id IN (SELECT id FROM outbox WHERE {where})",
                          args)
        self.conn.execute(f"DELETE FROM views WHERE id IN (SELECT view_id FROM outbox WHERE {where})", args)
        self.conn.execute(f"DELETE FROM outbox WHERE {where}", args)

    def replace_birthdays(self, entries: Sequence[Birthday]) -> None:
        """Replace the entire roster, preserving privacy settings and sent-event deduplication."""
        with self.conn:
            self._discard_pending_birthdays()
            self.conn.execute("DELETE FROM birthdays")
            self.conn.executemany("INSERT INTO birthdays VALUES(?,?,?,?)",
                                  [(name_key(item.name), item.name, item.month, item.day) for item in entries])

    def birthday_preferences(self, user_id: int) -> tuple[bool, bool] | None:
        """Read independent public reminders and private greetings preferences."""
        rows = self.all("SELECT birthday_public,birthday_greeting FROM users WHERE telegram_id=?", (user_id,))
        return (bool(rows[0][0]), bool(rows[0][1])) if rows else None

    def notification_settings(self, user_id: int) -> dict[str, bool] | None:
        """Read all notification switches for the user's settings panel."""
        rows = self.all("SELECT notifications,birthday_public,birthday_greeting FROM users WHERE telegram_id=?",
                        (user_id,))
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
            index = 0 if preference == "public" else 1
            return bool(preferences and preferences[index])

    def birthday_reminders(self, user_id: int) -> sqlite3.Row | None:
        """Read the recipient's three switches and advance intervals."""
        return self.conn.execute(
            "SELECT reminder_early,reminder_short,reminder_today,reminder_days,reminder_hours "
            "FROM users WHERE telegram_id=?", (user_id,),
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
            changed = self.conn.execute(f"UPDATE users SET reminder_{unit}=? "
                                        f"WHERE telegram_id=? AND reminder_{unit}!=?", (amount, user_id, amount))
            if changed.rowcount:
                self._discard_pending_birthdays(user_id, REMINDER_KINDS[reminder])

    def _queue_birthday_event(self, birthday: Birthday, occurrence: date, recipient: int, kind: str,
                              today: date) -> bool:
        """Queue one event if its durable recipient and occurrence key is new."""
        args = (name_key(birthday.name), occurrence.isoformat(), kind, recipient)
        if self.all("SELECT 1 FROM birthday_events WHERE name_key=? AND occurrence=? "
                    "AND kind=? AND recipient=?", args):
            return False
        text = messages.render_with_optional_fields(
            "birthdays." + kind, name=birthday.name, date=occurrence.strftime("%d.%m"))
        identifier = self.queue(recipient, [text], kind=kind)
        self.conn.execute("INSERT INTO birthday_events VALUES(?,?,?,?,?,?)", (*args, today.isoformat(), identifier))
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
            expired = self.all("SELECT e.outbox_id,o.view_id FROM birthday_events e JOIN outbox o "
                               "ON o.id=e.outbox_id WHERE o.status='pending' AND e.send_on<?",
                               (today.isoformat(),))
            for item in expired:
                self.conn.execute("DELETE FROM outbox WHERE id=?", (item["outbox_id"],))
                self.conn.execute("DELETE FROM views WHERE id=?", (item["view_id"],))
            users = self.notification_users()
            names = {user["telegram_id"]: name_key(user["name"]) for user in users}
            hidden = {names[user["telegram_id"]] for user in users if not user["birthday_public"]}
            for row in self.all("SELECT * FROM birthdays ORDER BY name_key"):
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
                            count += self._queue_birthday_event(birthday, occurrence, recipient,
                                                               "birthday_greeting", today)
                        continue
                    if row["name_key"] in hidden:
                        continue
                    if user["reminder_early"] and days_left == user["reminder_days"] and now.hour >= 9:
                        count += self._queue_birthday_event(birthday, occurrence, recipient, "birthday_soon", today)
                    if user["reminder_short"] and days_left <= (MAX_REMINDER_HOURS + 23) // 24:
                        due = birthday_at - timedelta(hours=user["reminder_hours"])
                        if due.date() == today and due <= now < birthday_at:
                            count += self._queue_birthday_event(birthday, occurrence, recipient,
                                                               "birthday_short", today)
                    if user["reminder_today"] and days_left == 0 and now >= birthday_at:
                        count += self._queue_birthday_event(birthday, occurrence, recipient, "birthday_today", today)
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
        return not own and all(user["birthday_public"] for user in users
                               if name_key(user["name"]) == event["name_key"])

    def _prune_grade_notifications(self, sheet_ids: Sequence[int]) -> None:
        """Remove deleted sheets from pending grade messages without losing other sheets' changes."""
        removed = set(sheet_ids)
        if not removed:
            return
        for item in self.all(
            "SELECT id,view_id,grade_sections FROM outbox WHERE status='pending' AND kind='grades'"
        ):
            payload = item["grade_sections"]
            if payload is None:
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
                self.conn.execute("UPDATE views SET pages=? WHERE id=?",
                                  (json.dumps(pages), item["view_id"]))

    def remember_workbook(self, url: str, tabs: list[dict[str, str]], *, replace: bool = False) -> None:
        """Record discovered tabs and refresh stored names of saved sheets."""
        base = workbook_url(url)
        if replace:
            self.conn.execute("INSERT INTO workbook_watch(url,tabs) VALUES(?,?) "
                              "ON CONFLICT(url) DO UPDATE SET tabs=excluded.tabs",
                              (base, json.dumps(tabs)))
        else:
            self.conn.execute("INSERT OR IGNORE INTO workbook_watch(url,tabs) VALUES(?,?)",
                              (base, json.dumps(tabs)))
        for tab in tabs:
            self.conn.execute(
                "UPDATE sheets SET tab_name=? WHERE url=? AND workbook_id IN "
                "(SELECT id FROM workbooks WHERE url=?)",
                (tab["name"], sheet_url(tab["url"]), base),
            )

    def extension_workbooks(self) -> list[ExtensionWorkbook]:
        """List approved and empty workbooks that can accept new tabs."""
        return [self._extension_group(row) for row in self.all(
            "SELECT w.* FROM workbooks w WHERE EXISTS "
            "(SELECT 1 FROM sheets s WHERE s.workbook_id=w.id AND s.status='approved') "
            "OR NOT EXISTS (SELECT 1 FROM sheets s WHERE s.workbook_id=w.id) "
            "ORDER BY w.id"
        )]

    def extension_source(self, workbook_id: int) -> ExtensionWorkbook | None:
        """Find an approved or empty workbook by its own ID."""
        rows = self.all(
            "SELECT w.* FROM workbooks w WHERE w.id=? AND (EXISTS "
            "(SELECT 1 FROM sheets s WHERE s.workbook_id=w.id AND s.status='approved') "
            "OR NOT EXISTS (SELECT 1 FROM sheets s WHERE s.workbook_id=w.id))",
            (workbook_id,),
        )
        return self._extension_group(rows[0]) if rows else None

    def extension_source_for_sheet(self, sheet_id: int) -> ExtensionWorkbook | None:
        """Resolve a legacy add-tab button that carried a sheet ID."""
        sheet = self.sheet(sheet_id, "approved")
        return self.extension_source(int(sheet["workbook_id"])) if sheet else None

    def _extension_group(self, workbook: sqlite3.Row) -> ExtensionWorkbook:
        """Build an extension choice from one persisted parent workbook."""
        sheets = self.all("SELECT url FROM sheets WHERE workbook_id=? AND status='approved'", (workbook["id"],))
        return {
            "id": int(workbook["id"]),
            "title": str(workbook["title"]),
            "url": str(workbook["url"]) + "/edit",
            "existing_urls": [sheet_url(row["url"]) for row in sheets],
        }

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

    def broadcast_sheets(self, sheets: Sequence[tuple[str, str]]) -> None:
        """Queue one announcement per user for all newly approved sheets."""
        if not sheets:
            return
        links = [table_link(self.grade_display_title(title, url), url) for title, url in sheets]
        key = "notifications.new_sheet" if len(sheets) == 1 else "notifications.new_sheets"
        announcement = [messages.render(key), *links]
        for user in self.notification_users():
            self.queue(user["telegram_id"], announcement, kind="table")

    def has_join_draft(self, user_id: int) -> bool:
        """Return whether a user is entering a name through an invitation."""
        return bool(self.all("SELECT 1 FROM registration_drafts WHERE user_id=?", (user_id,)))

    def join_token(self, user_id: int) -> str | None:
        """Return the pending invitation token for a user."""
        rows = self.all("SELECT token FROM registration_drafts WHERE user_id=?", (user_id,))
        return str(rows[0]["token"]) if rows else None

    def discard_join_draft(self, user_id: int) -> None:
        """Remove an unfinished invitation registration."""
        self.execute("DELETE FROM registration_drafts WHERE user_id=?", (user_id,))

    def user_name(self, user_id: int) -> str | None:
        """Return an activated user's name, if present."""
        rows = self.all("SELECT name FROM users WHERE telegram_id=?", (user_id,))
        return str(rows[0]["name"]) if rows else None

    def member_name(self, user_id: int) -> str | None:
        """Return a member's registered name, if present."""
        rows = self.all("SELECT name FROM members WHERE id=?", (user_id,))
        return str(rows[0]["name"]) if rows else None

    def name_request(self, user_id: int) -> str | None:
        """Return the requested replacement name, if present."""
        rows = self.all("SELECT name FROM name_requests WHERE user_id=?", (user_id,))
        return str(rows[0]["name"]) if rows else None

    def discard_name_request(self, user_id: int) -> None:
        """Remove a pending name request."""
        self.execute("DELETE FROM name_requests WHERE user_id=?", (user_id,))

    def latest_cache_timestamp(self) -> float | None:
        """Return the newest approved sheet cache timestamp."""
        row = self.all("SELECT MAX(c.fetched_at) AS timestamp FROM sheet_cache c "
                       "JOIN sheets s ON s.id=c.sheet_id WHERE s.status='approved'")[0]
        return row["timestamp"]

    def sheets_by_status(self, status: str) -> list[sqlite3.Row]:
        """List sheets with the requested moderation status."""
        return self.all("SELECT * FROM sheets WHERE status=?", (status,))

    def sheet(self, sheet_id: int, status: str) -> sqlite3.Row | None:
        """Return a sheet only while it has the requested status."""
        rows = self.all("SELECT * FROM sheets WHERE id=? AND status=?", (sheet_id, status))
        return rows[0] if rows else None

    def approved_sheets_with_cache_time(self) -> list[sqlite3.Row]:
        """List approved sheets and their cache timestamps in ID order."""
        return self.all("SELECT s.*,w.title AS workbook_title,c.fetched_at FROM sheets s "
                        "JOIN workbooks w ON w.id=s.workbook_id "
                        "LEFT JOIN sheet_cache c ON c.sheet_id=s.id "
                        "WHERE s.status='approved' ORDER BY s.id")

    def verify_mcp_profile(self, local_id: int, *, expected_name: str | None = None) -> bool:
        """Verify the current name and reserve its normalized identity for one account."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            user = self.conn.execute("SELECT telegram_id,name FROM users WHERE id=?", (local_id,)).fetchone()
            if (user is None or not valid_name(user["name"]) or not self.authorized(user["telegram_id"])
                    or (expected_name is not None and user["name"] != expected_name)):
                return False
            key = json.dumps(sorted(tokens(user["name"]).items()), ensure_ascii=False)
            return bool(self.conn.execute(
                "INSERT INTO mcp_profiles(user_id,name_key) VALUES(?,?) ON CONFLICT DO NOTHING",
                (local_id, key),
            ).rowcount or self.conn.execute(
                "SELECT 1 FROM mcp_profiles WHERE user_id=? AND name_key=?", (local_id, key),
            ).fetchone())

    def unverify_mcp_profile(self, local_id: int) -> bool:
        """Withdraw verification and cascade revocation of all client connections."""
        return bool(self.execute("DELETE FROM mcp_profiles WHERE user_id=?", (local_id,)).rowcount)

    def mcp_profile(self, telegram_id: int) -> sqlite3.Row | None:
        """Return a verified, active profile only while it can use the bot."""
        if not self.authorized(telegram_id):
            return None
        return self.conn.execute(
            "SELECT u.id,u.name FROM users u JOIN mcp_profiles p ON p.user_id=u.id WHERE u.telegram_id=?",
            (telegram_id,),
        ).fetchone()

    def create_mcp_request(
        self, request_id: str, bootstrap_hash: str, client_id: str, client_key: str, redirect_uri: str,
        redirect_explicit: bool, state: str | None, challenge: str, expires_at: int,
    ) -> bool:
        """Persist a bounded OAuth request, pruning expired credentials and connections."""
        now = int(time.time())
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute("DELETE FROM mcp_requests WHERE expires_at<=?", (now,))
            self.conn.execute("DELETE FROM mcp_connections WHERE expires_at<=?", (now,))
            return bool(self.conn.execute(
                "INSERT INTO mcp_requests(id,bootstrap_hash,client_id,client_key,redirect_uri,"
                "redirect_explicit,state,challenge,expires_at) SELECT ?,?,?,?,?,?,?,?,? "
                "WHERE (SELECT COUNT(*) FROM mcp_requests)<256 "
                "AND (SELECT COUNT(*) FROM mcp_requests WHERE client_id=?)<64",
                (request_id, bootstrap_hash, client_id, client_key, redirect_uri, redirect_explicit,
                 state, challenge, expires_at, client_id),
            ).rowcount)

    def open_mcp_request(self, bootstrap_hash: str, browser_hash: str, approval_hash: str) -> str | None:
        """Bind the one-time authorization handoff to a browser and a separate Telegram challenge."""
        with self.conn:
            row = self.conn.execute(
                "UPDATE mcp_requests SET bootstrap_hash=NULL,browser_hash=?,approval_hash=? "
                "WHERE bootstrap_hash=? AND expires_at>? RETURNING id",
                (browser_hash, approval_hash, bootstrap_hash, time.time()),
            ).fetchone()
            return row["id"] if row else None

    def mcp_browser_request(self, request_id: str, browser_hash: str) -> sqlite3.Row | None:
        """Read one outstanding request in the browser that opened it."""
        return self.conn.execute(
            "SELECT * FROM mcp_requests WHERE id=? AND browser_hash=? AND expires_at>? AND code_hash IS NULL",
            (request_id, browser_hash, time.time()),
        ).fetchone()

    def mcp_telegram_request(self, approval_hash: str) -> sqlite3.Row | None:
        """Find a Telegram approval that is still pending."""
        return self.conn.execute(
            "SELECT * FROM mcp_requests WHERE approval_hash=? AND expires_at>? AND user_id IS NULL",
            (approval_hash, time.time()),
        ).fetchone()

    def decide_mcp_request(self, approval_hash: str, telegram_id: int, *, allow: bool) -> bool:
        """Consume a pending approval once, using the verified sender as its owner."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            profile = self.mcp_profile(telegram_id)
            if profile is None:
                return False
            condition = "WHERE approval_hash=? AND expires_at>? AND user_id IS NULL"
            args = (approval_hash, time.time())
            if allow:
                result = self.conn.execute(
                    "UPDATE mcp_requests SET user_id=?,approval_hash=NULL " + condition,
                    (profile["id"], *args),
                )
            else:
                result = self.conn.execute("UPDATE mcp_requests SET denied=1,approval_hash=NULL " + condition, args)
            return bool(result.rowcount)

    def discard_mcp_denial(self, request_id: str, browser_hash: str) -> bool:
        """Consume a denial in its originating browser."""
        return bool(self.execute(
            "DELETE FROM mcp_requests WHERE id=? AND browser_hash=? AND denied=1 AND expires_at>?",
            (request_id, browser_hash, time.time()),
        ).rowcount)

    def issue_mcp_code(self, request_id: str, browser_hash: str, client_key: str,
                       code_hash: str, expires_at: int) -> bool:
        """Finish the authorized browser session and issue one short-lived code."""
        return bool(self.execute(
            "UPDATE mcp_requests SET code_hash=?,expires_at=?,browser_hash=NULL "
            "WHERE id=? AND browser_hash=? AND client_key=? AND expires_at>? AND user_id IS NOT NULL "
            "AND code_hash IS NULL",
            (code_hash, expires_at, request_id, browser_hash, client_key, time.time()),
        ).rowcount)

    def mcp_code(self, code_hash: str, client_key: str) -> sqlite3.Row | None:
        """Find a pending code issued to the current client configuration."""
        return self.conn.execute(
            "SELECT * FROM mcp_requests WHERE code_hash=? AND client_key=? AND expires_at>?",
            (code_hash, client_key, time.time()),
        ).fetchone()

    def exchange_mcp_code(self, code_hash: str, client_key: str, access_hash: str, refresh_hash: str,
                          access_expires: int, connection_expires: int) -> bool:
        """Consume an OAuth code and create its connection in the same transaction."""
        now = int(time.time())
        with self.conn:
            request = self.conn.execute(
                "DELETE FROM mcp_requests WHERE code_hash=? AND client_key=? AND expires_at>? "
                "RETURNING user_id,client_id",
                (code_hash, client_key, now),
            ).fetchone()
            if request is None:
                return False
            user_id = request["user_id"]
            return bool(self.conn.execute(
                "INSERT INTO mcp_connections(user_id,client_id,client_key,access_hash,access_expires,"
                "refresh_hash,expires_at,created_at) SELECT ?,?,?,?,?,?,?,? "
                "WHERE (SELECT COUNT(*) FROM mcp_connections WHERE user_id=? AND expires_at>?)<20",
                (user_id, request["client_id"], client_key, access_hash, access_expires, refresh_hash,
                 connection_expires, now, user_id, now),
            ).rowcount)

    def mcp_access(self, access_hash: str) -> sqlite3.Row | None:
        """Check expiry and return the account owning an access token."""
        return self.conn.execute(
            "SELECT c.*,u.telegram_id FROM mcp_connections c JOIN users u ON u.id=c.user_id "
            "WHERE c.access_hash=? AND c.access_expires>? AND c.expires_at>?",
            (access_hash, time.time(), time.time()),
        ).fetchone()

    def mcp_refresh(self, refresh_hash: str, client_key: str) -> sqlite3.Row | None:
        """Locate current and previously used refresh tokens for replay detection."""
        return self.conn.execute(
            "SELECT c.* FROM mcp_connections c WHERE c.client_key=? AND c.expires_at>? AND "
            "(c.refresh_hash=? OR c.id=(SELECT connection_id FROM mcp_used_refresh WHERE token_hash=?))",
            (client_key, time.time(), refresh_hash, refresh_hash),
        ).fetchone()

    def rotate_mcp_tokens(self, previous_hash: str, client_key: str, access_hash: str,
                          refresh_hash: str, access_expires: int) -> bool:
        """Rotate both tokens atomically and revoke the connection if a spent token returns."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            connection = self.mcp_refresh(previous_hash, client_key)
            if connection is None:
                return False
            connection_id = connection["id"]
            if connection["refresh_hash"] != previous_hash:
                self.conn.execute("DELETE FROM mcp_connections WHERE id=?", (connection_id,))
                return False
            self.conn.execute(
                "INSERT INTO mcp_used_refresh(token_hash,connection_id) VALUES(?,?)", (previous_hash, connection_id),
            )
            self.conn.execute(
                "UPDATE mcp_connections SET access_hash=?,refresh_hash=?,access_expires=MIN(expires_at,?) WHERE id=?",
                (access_hash, refresh_hash, access_expires, connection_id),
            )
            return True

    def mcp_connections(self, telegram_id: int) -> list[sqlite3.Row]:
        """List active connections for the Telegram account that owns them."""
        return self.all(
            "SELECT c.id,c.client_id,c.client_key,c.created_at FROM mcp_connections c "
            "JOIN users u ON u.id=c.user_id WHERE u.telegram_id=? AND c.expires_at>? ORDER BY c.id DESC",
            (telegram_id, time.time()),
        )

    def revoke_mcp_connection(self, connection_id: int, telegram_id: int) -> bool:
        """Remove both tokens only if the connection belongs to this Telegram account."""
        return bool(self.execute(
            "DELETE FROM mcp_connections WHERE id=? AND user_id=(SELECT id FROM users WHERE telegram_id=?)",
            (connection_id, telegram_id),
        ).rowcount)

    def revoke_mcp_token(self, token_hash: str, client_id: str) -> None:
        """Remove a token family for the authenticated OAuth client."""
        self.execute(
            "DELETE FROM mcp_connections WHERE client_id=? AND "
            "(access_hash=? OR refresh_hash=? OR id=(SELECT connection_id FROM mcp_used_refresh WHERE token_hash=?))",
            (client_id, token_hash, token_hash, token_hash),
        )

    def mcp_sheet_rows(self, sheet_ids: Sequence[int] | None) -> Iterator[sqlite3.Row]:
        """Stream approved sheets with their matching cache and structure status."""
        filter_ids = "" if sheet_ids is None else f" AND s.id IN ({','.join('?' for _ in sheet_ids)})"
        return iter(self.conn.execute(
            "SELECT s.*,c.fetched_at,c.rows AS cache_rows,"
            "COALESCE(st.invalid,0) AS invalid FROM sheets s "
            "LEFT JOIN sheet_cache c ON c.sheet_id=s.id LEFT JOIN sheet_structure st ON st.sheet_id=s.id "
            f"WHERE s.status='approved'{filter_ids} ORDER BY s.workbook_id,s.id",
            () if sheet_ids is None else sheet_ids,
        ))

    def cached_rows(self, sheet_id: int) -> str | None:
        """Return serialized rows for a sheet, if cached."""
        rows = self.all("SELECT rows FROM sheet_cache WHERE sheet_id=?", (sheet_id,))
        return str(rows[0]["rows"]) if rows else None

    def grade_display_title(self, title: str, url: str) -> str:
        """Show the persisted parent title and tab name for grouped sheets."""
        stored = self.all(
            "SELECT w.title AS workbook_title,s.tab_name,s.workbook_id FROM sheets s "
            "JOIN workbooks w ON w.id=s.workbook_id WHERE s.url=?", (sheet_url(url),),
        )
        if stored:
            count = self.all(
                "SELECT COUNT(*) AS n FROM sheets WHERE workbook_id=? AND status='approved'",
                (stored[0]["workbook_id"],),
            )[0]["n"]
            if count > 1:
                return f"{stored[0]['workbook_title']}. {stored[0]['tab_name']}"
        if TITLE_SEPARATOR in title or LEGACY_TITLE_SEPARATOR in title:
            return title.replace(TITLE_SEPARATOR, ". ").replace(LEGACY_TITLE_SEPARATOR, ". ")
        watched = self.all("SELECT tabs FROM workbook_watch WHERE url=?", (workbook_url(url),))
        if not watched:
            return title
        tabs = json.loads(watched[0]["tabs"])
        if len(tabs) < 2:
            return title
        for tab in tabs:
            if sheet_url(tab["url"]) == sheet_url(url):
                prefix = stored[0]["workbook_title"] if stored else title
                name = stored[0]["tab_name"] if stored else tab["name"]
                return f"{prefix}. {name}"
        return title

    def view(self, view_id: str) -> sqlite3.Row | None:
        """Return a saved pagination view."""
        rows = self.all("SELECT * FROM views WHERE id=?", (view_id,))
        return rows[0] if rows else None

    def member_rows(self) -> list[sqlite3.Row]:
        """List active members with their local user IDs for the admin screen."""
        return self.all(
            "SELECT u.id AS local_id,u.telegram_id,m.name,m.username FROM users u "
            "JOIN members m ON m.id=u.telegram_id ORDER BY m.name,u.id"
        )

    def member_by_local_id(self, local_id: int) -> sqlite3.Row | None:
        """Resolve a displayed local user ID to its member and Telegram ID."""
        rows = self.all(
            "SELECT u.telegram_id,m.name FROM users u "
            "JOIN members m ON m.id=u.telegram_id WHERE u.id=?", (local_id,)
        )
        return rows[0] if rows else None

    def has_other_members(self) -> bool:
        """Return whether any listed non-admin users can be revoked."""
        return bool(self.all("SELECT 1 FROM users u JOIN members m ON m.id=u.telegram_id "
                             "WHERE u.telegram_id!=?", (self.admin_id(),)))

    def approved_sheet_with_workbook(self, sheet_id: int) -> sqlite3.Row | None:
        """Return one approved sheet with its parent title for confirmation."""
        rows = self.all(
            "SELECT s.*,w.title AS workbook_title FROM sheets s "
            "JOIN workbooks w ON w.id=s.workbook_id WHERE s.id=? AND s.status='approved'",
            (sheet_id,),
        )
        return rows[0] if rows else None

    def workbooks_for_removal(self) -> list[sqlite3.Row]:
        """List all stored workbooks, including empty ones."""
        return self.all("SELECT id,title FROM workbooks ORDER BY id")

    def workbook_for_removal(self, workbook_id: int) -> WorkbookRemoval | None:
        """Read a workbook and the precise set of its saved sheet IDs."""
        rows = self.all("SELECT id,title FROM workbooks WHERE id=?", (workbook_id,))
        if not rows:
            return None
        sheets = self.all("SELECT id FROM sheets WHERE workbook_id=? ORDER BY id", (workbook_id,))
        return {"id": int(rows[0]["id"]), "title": str(rows[0]["title"]),
                "sheet_ids": [int(row["id"]) for row in sheets]}

    def remove_approved_sheet(self, sheet_id: int) -> RemovedSheet | None:
        """Remove one approved sheet and report whether its parent became empty."""
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            sheet = self.approved_sheet_with_workbook(sheet_id)
            if sheet is None:
                return None
            self._prune_grade_notifications([sheet_id])
            self.conn.execute("DELETE FROM sheets WHERE id=? AND status='approved'", (sheet_id,))
            empty = not self.all("SELECT 1 FROM sheets WHERE workbook_id=?", (sheet["workbook_id"],))
            if empty:
                self.conn.execute("UPDATE workbooks SET retain_empty=1 WHERE id=?", (sheet["workbook_id"],))
            return {"workbook_id": int(sheet["workbook_id"]),
                    "workbook_title": str(sheet["workbook_title"]), "workbook_empty": empty}

    def remove_workbook(self, workbook_id: int, expected_sheet_ids: Sequence[int]) -> int | None:
        """Delete a workbook and all its sheets only if its contents are unchanged."""
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            workbook = self.workbook_for_removal(workbook_id)
            if workbook is None or workbook["sheet_ids"] != list(expected_sheet_ids):
                return None
            self._prune_grade_notifications(workbook["sheet_ids"])
            self.conn.execute("DELETE FROM sheets WHERE workbook_id=?", (workbook_id,))
            self.conn.execute("DELETE FROM workbook_watch WHERE url=(SELECT url FROM workbooks WHERE id=?)",
                              (workbook_id,))
            self.conn.execute("DELETE FROM workbooks WHERE id=?", (workbook_id,))
            return len(workbook["sheet_ids"])

    def parser_options(self, sheet_id: int, status: str) -> str | None:
        """Return serialized parser options for a sheet in the given state."""
        row = self.sheet(sheet_id, status)
        return str(row["parser_options"]) if row else None

    def set_parser_options(self, sheet_id: int, options: dict[str, object]) -> None:
        """Persist parser options for a sheet."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            self.conn.execute("UPDATE sheets SET parser_options=? WHERE id=?", (json.dumps(options), sheet_id))

    def moderate_sheet(self, sheet_id: int, approve: bool, parsed: Sheet | None) -> bool:
        """Apply a moderation decision and queue resulting notifications atomically."""
        with self.conn:
            sheet = self.sheet(sheet_id, "pending")
            if sheet is None:
                return False
            if approve:
                if parsed is None:
                    raise ValueError("An approved sheet needs parsed data")
                self.conn.execute("UPDATE sheets SET status='approved' WHERE id=?", (sheet_id,))
                self.cache(sheet_id, parsed)
                self.broadcast_table(sheet["title"], sheet["url"])
            else:
                self.conn.execute("DELETE FROM sheets WHERE id=?", (sheet_id,))
                removed_parent = self.conn.execute(
                    "DELETE FROM workbooks WHERE id=? AND retain_empty=0 "
                    "AND NOT EXISTS (SELECT 1 FROM sheets WHERE workbook_id=?)",
                    (sheet["workbook_id"], sheet["workbook_id"]),
                )
                if removed_parent.rowcount:
                    self.conn.execute("DELETE FROM workbook_watch WHERE url=?",
                                      (workbook_url(sheet["url"]),))
            self.queue(sheet["proposer"], [bold("Таблица одобрена" if approve else "Таблица отклонена"),
                       "", table_link(sheet["title"], sheet["url"])], kind="moderation")
        return True

    def save_workbook(self, data: WorkbookDraft, admin_id: int) -> None:
        """Save configured tabs and resolve their proposal in one transaction."""
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN")
            proposal = data.get("proposal_id")
            extension = data.get("extension_source")
            if extension:
                source = self.extension_source(extension)
                if source is None or workbook_url(source["url"]) != workbook_url(data["all_tabs"][0]["url"]):
                    raise SheetError("Исходная таблица больше недоступна")
                if any(sheet_url(item["url"]) in source["existing_urls"] for item in data["configured"]):
                    raise SheetError("Один из листов уже добавлен")
                workbook_id = source["id"]
                self.conn.execute("UPDATE workbooks SET title=? WHERE id=?", (data["title"], workbook_id))
            else:
                workbook_url_input = data.get("url") or data.get("all_tabs", data["tabs"])[0]["url"]
                workbook_id = self._ensure_workbook(data["title"], workbook_url_input)
                if not self.all("SELECT 1 FROM sheets WHERE workbook_id=? AND status='approved'", (workbook_id,)):
                    self.conn.execute("UPDATE workbooks SET title=? WHERE id=?", (data["title"], workbook_id))
            if proposal:
                if self.sheet(int(proposal), "pending") is None:
                    raise SheetError("Предложение уже обработано")
                self.conn.execute("DELETE FROM sheets WHERE id=?", (proposal,))
            configured = data["configured"]
            for item in configured:
                parsed = Sheet(item["rows"], item["header"], tuple(item["columns"]),
                               item["header_start"], tuple(item["grade_columns"]))
                self.add_sheet(item["title"], item["url"], item["header"], item["columns"],
                               data.get("proposer", admin_id), "approved", parsed=parsed,
                               workbook_id=workbook_id, tab_name=item["tab_name"])
            all_tabs = data.get("all_tabs", data["tabs"])
            self.remember_workbook(all_tabs[0]["url"], all_tabs, replace=bool(extension))
            self.broadcast_sheets([(item["title"], item["url"]) for item in configured])
            if proposal:
                self.queue(data["proposer"], [bold("Таблица одобрена"),
                           table_link(data["title"], data["url"])], kind="moderation")

    def save_proposal_selection(self, sheet_id: int, selection: dict[str, object],
                                admin_id: int, title: str, url: str, proposer: int,
                                actions: list[list[tuple[str, str]]]) -> None:
        """Store tab choices and the corresponding moderation notification atomically."""
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN")
            self.set_parser_options(sheet_id, selection)
            self.queue(admin_id, [bold(f"Предложение #{sheet_id}"), table_link(title, url),
                     f"От пользователя {proposer}",
                     messages.render("replies.begin_workbook_1")],
                     kind="proposal", admin=True, actions=actions)

    def store_view(self, view_id: str, owner: int, pages: list[str], admin: bool,
                   actions: object) -> None:
        """Persist pages and buttons for an owner-scoped message view."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            self.conn.execute("INSERT INTO views(id,owner,pages,admin,actions,created_at) VALUES(?,?,?,?,?,?)",
                              (view_id, owner, json.dumps(pages), int(admin), json.dumps(actions), time.time()))

    def pending_sheet_ids(self) -> set[int]:
        """Return identifiers that still need moderation."""
        return {int(row["id"]) for row in self.all("SELECT id FROM sheets WHERE status='pending'")}

    def close(self) -> None:
        """Close the SQLite connection."""
        self.conn.close()
