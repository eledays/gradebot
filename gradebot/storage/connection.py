import sqlite3
import time
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path

from ..schema import initialize_database


class Connection:
    """SQLite operations for connection."""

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

    def cleanup(self) -> None:
        """Remove expired invitations, views, and delivered messages."""
        cutoff = time.time() - 30 * 86400
        with self.conn:
            self.conn.execute("DELETE FROM invitations WHERE expires_at<?", (time.time(),))
            self.conn.execute(
                "DELETE FROM registration_drafts WHERE token NOT IN (SELECT token FROM invitations)"
            )
            self.conn.execute("DELETE FROM outbox WHERE status!='pending' AND created_at<?", (cutoff,))
            self.conn.execute(
                "DELETE FROM views WHERE created_at<? AND id NOT IN "
                "(SELECT view_id FROM outbox WHERE status='pending' AND view_id IS NOT NULL)",
                (cutoff,),
            )

    def close(self) -> None:
        """Close the SQLite connection."""
        self.conn.close()
