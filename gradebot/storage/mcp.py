import sqlite3
import time
from collections.abc import Iterator, Sequence

from ..sheets import ignored_tab
from .connection import Connection


class McpStore(Connection):
    """SQLite operations for mcp."""

    def mcp_profile(self, telegram_id: int) -> sqlite3.Row | None:
        """Return an active profile only while it can use the bot."""
        if not self.authorized(telegram_id):
            return None
        return self.conn.execute(
            "SELECT id,name FROM users WHERE telegram_id=?",
            (telegram_id,),
        ).fetchone()

    def create_mcp_request(
        self,
        request_id: str,
        bootstrap_hash: str,
        client_id: str,
        client_key: str,
        redirect_uri: str,
        redirect_explicit: bool,
        state: str | None,
        challenge: str,
        expires_at: int,
    ) -> bool:
        """Persist a bounded OAuth request, pruning expired credentials and connections."""
        now = int(time.time())
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute("DELETE FROM mcp_requests WHERE expires_at<=?", (now,))
            self.conn.execute("DELETE FROM mcp_connections WHERE expires_at<=?", (now,))
            return bool(
                self.conn.execute(
                    "INSERT INTO mcp_requests(id,bootstrap_hash,client_id,client_key,redirect_uri,"
                    "redirect_explicit,state,challenge,expires_at) SELECT ?,?,?,?,?,?,?,?,? "
                    "WHERE (SELECT COUNT(*) FROM mcp_requests)<256 "
                    "AND (SELECT COUNT(*) FROM mcp_requests WHERE client_id=?)<64",
                    (
                        request_id,
                        bootstrap_hash,
                        client_id,
                        client_key,
                        redirect_uri,
                        redirect_explicit,
                        state,
                        challenge,
                        expires_at,
                        client_id,
                    ),
                ).rowcount
            )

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

    def transfer_request(self, approval_hash: str, destination: "McpStore") -> bool:
        """Move an unbound request once, before resolving the group's local user ID."""
        if destination is self:
            return True
        # Consume first. A crash between databases forces fresh consent, never two grants.
        with self.conn:
            row = self.conn.execute(
                "DELETE FROM mcp_requests WHERE approval_hash=? AND expires_at>? "
                "AND user_id IS NULL RETURNING *", (approval_hash, time.time())
            ).fetchone()
        if row is None:
            return False
        with destination.conn:
            destination.conn.execute("DELETE FROM mcp_requests WHERE expires_at<=?", (time.time(),))
            destination.conn.execute("DELETE FROM mcp_connections WHERE expires_at<=?", (time.time(),))
            placeholders = ",".join("?" for _ in row)
            destination.conn.execute(f"INSERT INTO mcp_requests VALUES({placeholders})", tuple(row))
        return True

    def decide_mcp_request(self, approval_hash: str, telegram_id: int, *, allow: bool) -> bool:
        """Consume a pending approval once, using the authorized sender as its owner."""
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
                result = self.conn.execute(
                    "UPDATE mcp_requests SET denied=1,approval_hash=NULL " + condition, args
                )
            return bool(result.rowcount)

    def discard_mcp_denial(self, request_id: str, browser_hash: str) -> bool:
        """Consume a denial in its originating browser."""
        return bool(
            self.execute(
                "DELETE FROM mcp_requests WHERE id=? AND browser_hash=? AND denied=1 AND expires_at>?",
                (request_id, browser_hash, time.time()),
            ).rowcount
        )

    def issue_mcp_code(
        self, request_id: str, browser_hash: str, client_key: str, code_hash: str, expires_at: int
    ) -> bool:
        """Finish the authorized browser session and issue one short-lived code."""
        return bool(
            self.execute(
                "UPDATE mcp_requests SET code_hash=?,expires_at=?,browser_hash=NULL "
                "WHERE id=? AND browser_hash=? AND client_key=? AND expires_at>? AND user_id IS NOT NULL "
                "AND code_hash IS NULL",
                (code_hash, expires_at, request_id, browser_hash, client_key, time.time()),
            ).rowcount
        )

    def mcp_code(self, code_hash: str, client_key: str) -> sqlite3.Row | None:
        """Find a pending code issued to the current client configuration."""
        return self.conn.execute(
            "SELECT * FROM mcp_requests WHERE code_hash=? AND client_key=? AND expires_at>?",
            (code_hash, client_key, time.time()),
        ).fetchone()

    def exchange_mcp_code(
        self,
        code_hash: str,
        client_key: str,
        access_hash: str,
        refresh_hash: str,
        access_expires: int,
        connection_expires: int,
    ) -> bool:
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
            return bool(
                self.conn.execute(
                    "INSERT INTO mcp_connections(user_id,client_id,client_key,access_hash,access_expires,"
                    "refresh_hash,expires_at,created_at) SELECT ?,?,?,?,?,?,?,? "
                    "WHERE (SELECT COUNT(*) FROM mcp_connections WHERE user_id=? AND expires_at>?)<20",
                    (
                        user_id,
                        request["client_id"],
                        client_key,
                        access_hash,
                        access_expires,
                        refresh_hash,
                        connection_expires,
                        now,
                        user_id,
                        now,
                    ),
                ).rowcount
            )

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

    def rotate_mcp_tokens(
        self, previous_hash: str, client_key: str, access_hash: str, refresh_hash: str, access_expires: int
    ) -> bool:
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
                "INSERT INTO mcp_used_refresh(token_hash,connection_id) VALUES(?,?)",
                (previous_hash, connection_id),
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
        return bool(
            self.execute(
                "DELETE FROM mcp_connections WHERE id=? AND user_id=(SELECT id FROM users WHERE telegram_id=?)",
                (connection_id, telegram_id),
            ).rowcount
        )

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
        return (
            row for row in self.conn.execute(
                "SELECT s.*,c.fetched_at,c.rows AS cache_rows,"
                "COALESCE(st.invalid,0) AS invalid FROM sheets s "
                "LEFT JOIN sheet_cache c ON c.sheet_id=s.id LEFT JOIN sheet_structure st ON st.sheet_id=s.id "
                f"WHERE s.status='approved'{filter_ids} ORDER BY s.workbook_id,s.id",
                () if sheet_ids is None else sheet_ids,
            ) if not ignored_tab(row["tab_name"])
        )
