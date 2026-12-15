"""One process owns the directory and the isolated SQLite stores it references."""

import secrets
from contextlib import ExitStack
from pathlib import Path

from .db import Database
from .runtime import database_run_lock


class Groups:
    """Resolve Telegram accounts to exactly one group before dispatch."""

    def __init__(self, root: Database) -> None:
        """Open existing groups under their own locks while the caller holds the root lock."""
        self.root = root
        self.resources = ExitStack()
        root.bootstrap_groups()
        root.enable_moderation_scope()
        self.stores = {1: root}
        self._members: dict[int, Database] = {}
        try:
            for row in root.directory_rows():
                if row["id"] != 1:
                    self.stores[row["id"]] = self._open(row["storage"], create=False)
        except BaseException:
            self.close()
            raise

    def _open(self, key: str, *, create: bool) -> Database:
        """Never silently replace a missing group database with an empty file."""
        path = ":memory:"
        if self.root.path not in ("", ":memory:"):
            base = Path(self.root.path).resolve()
            file = base.with_name(f"{base.name}.{key}.sqlite3")
            self.resources.enter_context(database_run_lock(file))
            if create == file.exists():
                raise RuntimeError("Unexpected group database state")
            path = str(file)
        db = Database(path)
        self.resources.callback(db.close)
        db.enable_moderation_scope()
        return db

    def close(self) -> None:
        """Release secondary stores before releasing the main run lock."""
        self.resources.close()

    def save(self, name: str, group: int | None = None) -> int:
        """Create or rename a group with a unique display name."""
        name = " ".join(name.split())
        if not 1 <= len(name) <= 64 or any(
            row["name"].casefold() == name.casefold() and row["id"] != group
            for row in self.root.directory_rows()
        ):
            raise ValueError
        if group is not None:
            if group not in self.stores:
                raise ValueError
            self.root.rename_group(group, name)
            return group
        key = secrets.token_hex(16)
        db = self._open(key, create=True)
        group = self.root.add_group(name, key)
        self.stores[group] = db
        return group

    def label(self, db: Database) -> str:
        """Read the current group name, including changes made during polling."""
        return next(row["name"] for row in self.root.directory_rows() if self.stores[row["id"]] is db)

    def membership(self, user: int) -> Database | None:
        """A leader without a profile also reserves their group."""
        # Only cache positive hints. Every hit must still pass a live authorization check.
        previous = self._members.get(user)
        if previous and previous.authorized(user):
            return previous
        self._members.pop(user, None)
        for db in self.stores.values():
            if db is not previous and db.authorized(user):
                self._members[user] = db
                return db
        return None

    def assign(self, group: int, user: int | None) -> None:
        """Replace a leader without transferring accounts or lifting blocks."""
        db = self.stores[group]
        if user and (db.blocked(user) or self.membership(user) not in (None, db)):
            raise ValueError
        if user:
            self.clear_drafts(user)
        db.set_leader(user)

    def clear_drafts(self, user: int) -> None:
        """A fresh start supersedes all unfinished registrations, even for invalid links."""
        for db in self.stores.values():
            if db.has_join_draft(user):
                db.discard_join_draft(user)

    def resolve(self, user: int, invitation: str = "") -> Database:
        """Membership wins over links. Only one registration draft may be active."""
        member = self.membership(user)
        if member:
            return member
        if invitation:
            for db in self.stores.values():
                if db.invitation_valid(invitation):
                    return db
        return next((db for db in self.stores.values() if db.has_join_draft(user)), self.root)
