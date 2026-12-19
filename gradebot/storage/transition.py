"""Bot handover state lives in the root store, independently of group membership."""

from .connection import Connection


class TransitionStore(Connection):
    """Persist a campaign keyed by the destination Telegram bot ID."""

    def transition_deadline(self, target: int, source: int, deadline: float) -> float:
        """Never extend the week on restart or silently change the source."""
        self.execute("INSERT OR IGNORE INTO bot_transitions VALUES(?,?,?)", (target, source, deadline))
        row = self.all("SELECT * FROM bot_transitions WHERE target=?", (target,))[0]
        if row["source"] != source:
            raise ValueError("Unexpected source bot")
        return row["deadline"]

    def transition_status(self, target: int, user: int) -> str:
        """Return the last reminder key or the permanent start marker."""
        rows = self.all("SELECT status FROM bot_routes WHERE target=? AND user_id=?", (target, user))
        return rows[0][0] if rows else ""

    def record_transition(self, target: int, user: int, status: str) -> None:
        """A reminder completing concurrently with /start must never undo the switch."""
        self.execute(
            "INSERT INTO bot_routes VALUES(?,?,?) ON CONFLICT(target,user_id) "
            "DO UPDATE SET status=excluded.status WHERE status!='started'",
            (target, user, status),
        )

    def transition_recipients(self) -> set[int]:
        """Select active members and the local leader without reading personal profiles."""
        users = {row[0] for row in self.all("SELECT id FROM members")}
        if leader := self.admin_id():
            users.add(leader)
        return users

    def transitioned_ids(self, target: int) -> set[int]:
        """Read all starts in one query for intersection with current membership."""
        return {
            row[0]
            for row in self.all(
                "SELECT user_id FROM bot_routes WHERE target=? AND status='started'", (target,)
            )
        }
