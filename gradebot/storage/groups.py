"""Group directory and local role operations."""

import secrets
import sqlite3

from .connection import Connection


class GroupStore(Connection):
    """Keep the directory and global grants in the original database only."""

    def bootstrap_groups(self) -> None:
        """Preserve the original group and grant its initial administrator both roles."""
        with self.conn:
            if self.conn.execute("SELECT 1 FROM groups_registry").fetchone():
                return
            owner = self.admin_id()
            if owner is None:
                raise ValueError("Missing initial administrator")
            self.conn.execute("INSERT INTO groups_registry VALUES(1,'Группа 1','')")
            self.conn.execute("INSERT INTO global_admins VALUES(?)", (owner,))

    def global_ids(self) -> list[int]:
        """List administrators independently of student membership."""
        return [r[0] for r in self.all("SELECT id FROM global_admins ORDER BY id")]

    def set_global(self, user: int, enabled: bool) -> bool:
        """Protect the last global administrator."""
        if enabled:
            return bool(self.execute("INSERT OR IGNORE INTO global_admins VALUES(?)", (user,)).rowcount)
        return bool(
            self.execute(
                "DELETE FROM global_admins WHERE id=? AND (SELECT COUNT(*) FROM global_admins)>1", (user,)
            ).rowcount
        )

    def enable_moderation_scope(self) -> None:
        """Bind numeric action IDs to a persistent, group-specific leadership term."""
        self.execute("INSERT OR IGNORE INTO settings VALUES('moderation_scope',?)", (secrets.token_hex(8),))

    def moderation_scope(self) -> str:
        """Standalone stores without a group directory use legacy unscoped buttons."""
        rows = self.all("SELECT value FROM settings WHERE key='moderation_scope'")
        return rows[0][0] if rows else ""

    def set_leader(self, user: int | None) -> None:
        """Replace the sole group administrator and invalidate pending admin views."""
        if self.admin_id() == user:
            return
        with self.conn:
            self.conn.execute(
                "UPDATE settings SET value=? WHERE key='moderation_scope'", (secrets.token_hex(8),)
            )
            self.conn.execute("DELETE FROM settings WHERE key='admin'")
            if user:
                self.conn.execute("INSERT INTO settings VALUES('admin',?)", (str(user),))
                self.discard_join_draft(user)
            self.conn.execute(
                "DELETE FROM outbox WHERE kind IN ('structure','proposal') AND status='pending'"
            )
            self.conn.execute("DELETE FROM views WHERE admin=1")
            # The new leader needs a fresh action on the next unresolved refresh.
            self.conn.execute("DELETE FROM sheet_repairs")
            self.conn.execute("DELETE FROM tab_tracking WHERE state='offered'")

    def health(self, now: float, interval: int) -> sqlite3.Row:
        """Report operational counts only, without identities, links or sheet contents."""
        return self.all(
            "SELECT COUNT(*) AS sheets, MAX(c.fetched_at) AS latest, "
            "COUNT(*) FILTER (WHERE c.fetched_at IS NULL OR c.fetched_at<?) AS stale, "
            "(SELECT COUNT(*) FROM outbox WHERE status='pending') AS pending, "
            "(SELECT COUNT(*) FROM outbox WHERE status IN ('failed','blocked') AND created_at>=?) AS failed "
            "FROM sheets s LEFT JOIN sheet_cache c ON s.id=c.sheet_id WHERE s.status='approved'",
            (now - interval * 2, now - 86400),
        )[0]

    def group_stats(self, now: float) -> sqlite3.Row:
        """Count registrations and configured resources without fetching personal data."""
        return self.all(
            "SELECT COUNT(*) AS members, COUNT(*) FILTER (WHERE u.notifications=1) AS subscribed, "
            "(SELECT COUNT(*) FROM registration_drafts d JOIN invitations i ON i.token=d.token "
            "WHERE i.expires_at>?) AS drafts, "
            "(SELECT COUNT(*) FROM invitations WHERE expires_at>?) AS invitations, "
            "(SELECT COUNT(*) FROM blocked_users) AS blocked, "
            "(SELECT COUNT(*) FROM workbooks) AS workbooks, "
            "(SELECT COUNT(*) FROM sheets WHERE status='pending') AS proposals "
            "FROM users u JOIN members m ON m.id=u.telegram_id",
            (now, now),
        )[0]

    def directory_rows(self) -> list[sqlite3.Row]:
        """Read stable group identifiers and storage keys."""
        return self.all("SELECT * FROM groups_registry ORDER BY id")

    def add_group(self, name: str, key: str) -> int:
        """Publish a fully initialized group."""
        return self.execute("INSERT INTO groups_registry(name,storage) VALUES(?,?)", (name, key)).lastrowid

    def rename_group(self, group: int, name: str) -> None:
        """Change the public label without moving files."""
        self.execute("UPDATE groups_registry SET name=? WHERE id=?", (name, group))

    def unblock(self, user: int) -> bool:
        """Allow registration through a new invitation."""
        return bool(self.execute("DELETE FROM blocked_users WHERE id=?", (user,)).rowcount)
