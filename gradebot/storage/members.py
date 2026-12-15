import hashlib
import secrets
import sqlite3
import time
from collections.abc import Iterable
from contextlib import nullcontext

from ..birthdays import name_key
from ..logging_setup import audit
from .connection import Connection


class MemberStore(Connection):
    """SQLite operations for members."""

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
        token = secrets.token_urlsafe(24)
        # /start reserves this prefix for OAuth consent.
        while token.startswith("mcp_"):
            token = secrets.token_urlsafe(24)
        self.execute("INSERT INTO invitations VALUES(?,?)", (token, time.time() + lifetime))
        return token

    @staticmethod
    def invitation_id(token: str) -> str:
        """Expose a stable non-secret reference instead of embedding a link in a callback."""
        return hashlib.sha256(token.encode()).hexdigest()[:16]

    def active_invitations(self) -> list[tuple[str, float]]:
        """List reference IDs and expiry times without returning invitation secrets."""
        rows = self.all("SELECT token,expires_at FROM invitations WHERE expires_at>? ORDER BY expires_at",
                        (time.time(),))
        return [(self.invitation_id(row["token"]), row["expires_at"]) for row in rows]

    def revoke_invitation(self, reference: str) -> bool:
        """Retire a shared link and all incomplete joins, preserving existing members."""
        with self.conn:
            matches = [row["token"] for row in self.all(
                "SELECT token FROM invitations WHERE expires_at>?", (time.time(),)
            ) if self.invitation_id(row["token"]) == reference]
            if len(matches) != 1:
                return False
            self.conn.execute("DELETE FROM registration_drafts WHERE token=?", matches)
            self.conn.execute("DELETE FROM invitations WHERE token=?", matches)
        return True

    def invitation_valid(self, token: str) -> bool:
        """Check whether an invitation is still usable."""
        return bool(
            self.all("SELECT 1 FROM invitations WHERE token=? AND expires_at>?", (token, time.time()))
        )

    def begin_join(self, user_id: int, token: str) -> bool:
        """Save a pending invitation for name entry."""
        if self.blocked(user_id) or self.authorized(user_id) or not self.invitation_valid(token):
            return False
        self.execute(
            "INSERT INTO registration_drafts VALUES(?,?) ON CONFLICT(user_id) "
            "DO UPDATE SET token=excluded.token",
            (user_id, token),
        )
        return True

    def join(self, user_id: int, username: str | None, name: str, token: str) -> bool:
        """Activate a member after validating the invitation again."""
        with self.conn:
            if self.blocked(user_id) or self.authorized(user_id) or not self.invitation_valid(token):
                return False
            self.conn.execute(
                "INSERT INTO members(id,name,username) VALUES(?,?,?)",
                (user_id, name, username or ""),
            )
            self._save_name(user_id, name)
            self.conn.execute("DELETE FROM registration_drafts WHERE user_id=?", (user_id,))
        return True

    def change_name(self, user_id: int, name: str) -> bool:
        """Update a member name and clear stale grade comparisons."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            result = self.conn.execute("UPDATE members SET name=? WHERE id=?", (name, user_id))
            if result.rowcount:
                self._save_name(user_id, name)
                self.conn.execute("DELETE FROM name_requests WHERE user_id=?", (user_id,))
        return bool(result.rowcount)

    def request_name(self, user_id: int, name: str) -> str:
        """Replace the pending request and invalidate buttons for earlier names."""
        token = secrets.token_hex(12)
        self.execute(
            "INSERT INTO name_requests(user_id,name,created_at,decision_token) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name,created_at=excluded.created_at,"
            "decision_token=excluded.decision_token",
            (user_id, name, time.time(), token),
        )
        return token

    def decide_name_request(self, user_id: int, token: str, *, approve: bool) -> bool:
        """Consume only the reviewed request and apply its decision in the same transaction."""
        with self.conn:
            row = self.conn.execute(
                "DELETE FROM name_requests WHERE user_id=? AND decision_token=? RETURNING name",
                (user_id, token),
            ).fetchone()
            if row is None or not self.authorized(user_id):
                return False
            return not approve or self.change_name(user_id, row["name"])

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
                self.conn.execute("DELETE FROM registration_drafts WHERE user_id=?", (user_id,))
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
        if old and old[0] != name:
            self.preserve_birthday_privacy(user_id)
        self.conn.execute(
            "INSERT INTO users(telegram_id,name) VALUES(?,?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET name=excluded.name",
            (user_id, name),
        )
        if (not old or old[0] != name) and self.birthday_suppressed(name_key(name)):
            self.conn.execute("UPDATE users SET birthday_public=0 WHERE telegram_id=?", (user_id,))
        if old and old[0] != name:
            self._discard_pending_birthdays()
            self.conn.execute(
                "DELETE FROM snapshots WHERE user_id=(SELECT id FROM users WHERE telegram_id=?)", (user_id,)
            )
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
        with nullcontext() if self.conn.in_transaction else self.conn:
            self.preserve_birthday_privacy(user_id)
            result = self.conn.execute("DELETE FROM members WHERE id=?", (user_id,))
            self.conn.execute("DELETE FROM users WHERE telegram_id=?", (user_id,))
            self.conn.execute("DELETE FROM views WHERE owner=?", (user_id,))
            self.conn.execute("DELETE FROM outbox WHERE user_id=?", (user_id,))
        audit("member_revoked", count=int(bool(result.rowcount)))
        return bool(result.rowcount)

    def user_for_removal(self, local_id: int) -> sqlite3.Row | None:
        """Find an active user by local ID without exposing private data."""
        row = self.conn.execute("SELECT id,telegram_id FROM users WHERE id=?", (local_id,)).fetchone()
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
            self.preserve_birthday_privacy(telegram_id)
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
            self.conn.execute(
                "UPDATE users SET notifications=1-notifications WHERE telegram_id=?", (user_id,)
            )
            enabled = self.all("SELECT notifications FROM users WHERE telegram_id=?", (user_id,))[0][0]
            if not enabled:
                self.conn.execute(
                    "DELETE FROM outbox WHERE user_id=? AND kind='grades' AND status='pending'", (user_id,)
                )
        return bool(enabled)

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

    def pending_names(self) -> list[sqlite3.Row]:
        """Return current requests with live requester details for a replacement reviewer."""
        return self.all(
            "SELECT r.user_id,r.name,r.decision_token,m.username,m.name AS old_name "
            "FROM name_requests r JOIN members m ON m.id=r.user_id ORDER BY r.created_at"
        )

    def name_request(self, user_id: int) -> str | None:
        """Return the requested replacement name, if present."""
        rows = self.all("SELECT name FROM name_requests WHERE user_id=?", (user_id,))
        return str(rows[0]["name"]) if rows else None

    def discard_name_request(self, user_id: int) -> None:
        """Remove a pending name request."""
        self.execute("DELETE FROM name_requests WHERE user_id=?", (user_id,))

    def member_rows(self) -> list[sqlite3.Row]:
        """List active members with their local user IDs for the admin screen."""
        return self.all(
            "SELECT u.id AS local_id,u.telegram_id,m.name,m.username FROM users u "
            "JOIN members m ON m.id=u.telegram_id ORDER BY m.name,u.id"
        )

    def member_by_local_id(self, local_id: int) -> sqlite3.Row | None:
        """Resolve a displayed local user ID to its member and Telegram ID."""
        rows = self.all(
            "SELECT u.telegram_id,m.name FROM users u JOIN members m ON m.id=u.telegram_id WHERE u.id=?",
            (local_id,),
        )
        return rows[0] if rows else None

    def has_other_members(self) -> bool:
        """Return whether any listed non-admin users can be revoked."""
        return bool(
            self.all(
                "SELECT 1 FROM users u JOIN members m ON m.id=u.telegram_id WHERE u.telegram_id!=?",
                (self.admin_id(),),
            )
        )
