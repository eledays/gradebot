import json
import sqlite3
import time
from collections.abc import Sequence
from contextlib import nullcontext

from ..logging_setup import audit
from ..messages import messages
from ..presentation import bold, table_link
from ..sheets import IndexedSheetLookup, Sheet, SheetError, ignored_tab, sheet_url
from ..structure import (
    LEGACY_TITLE_SEPARATOR,
    TITLE_SEPARATOR,
    header_signature,
    sheet_group_title,
    tab_name_from_title,
    workbook_url,
)
from .connection import Connection
from .models import (
    ConfiguredSheet,
    DuplicateTitleError,
    ExtensionWorkbook,
    RemovedSheet,
    WorkbookDraft,
    WorkbookRemoval,
    normalized_title,
)


class WorkbookStore(Connection):
    """SQLite operations for workbooks."""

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
        return int(
            self.conn.execute(
                "INSERT INTO workbooks(title,url,retain_empty) VALUES(?,?,0)", (title, base)
            ).lastrowid
        )

    def add_sheet(
        self,
        title: str,
        url: str,
        header_row: int,
        columns: Sequence[int],
        proposer: int,
        status: str,
        *,
        parsed: Sheet | None = None,
        notify: bool = False,
        workbook_id: int | None = None,
        tab_name: str | None = None,
    ) -> int:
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
                                (
                                    tab_name_from_title(str(previous["title"]), shared),
                                    workbook_id,
                                    previous["title"],
                                ),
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
                (
                    sheet_id,
                    title,
                    url,
                    header_row,
                    json.dumps(columns),
                    proposer,
                    status,
                    workbook_id,
                    tab_name,
                ),
            )
            if status == "approved":
                self.conn.execute("DELETE FROM tab_tracking WHERE workbook_id=? AND url=?", (workbook_id, url))
            if parsed is not None:
                self.conn.execute(
                    "UPDATE sheets SET parser_options=? WHERE id=?",
                    (
                        json.dumps(
                            {"header_start": parsed.header_start, "grade_columns": parsed.grade_columns}
                        ),
                        sheet_id,
                    ),
                )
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

    def update_grade_columns(
        self,
        sheet_id: int,
        columns: Sequence[int],
        *,
        expected_options: str,
        expected_signature: dict[str, object],
    ) -> None:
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
                "WHERE s.sheet_id=?",
                (sheet_id,),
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
                self.conn.execute(
                    "UPDATE snapshots SET grades=? WHERE user_id=? AND sheet_id=?",
                    (json.dumps(grades), snapshot["user_id"], sheet_id),
                )
            self.conn.execute(
                "UPDATE sheets SET parser_options=? WHERE id=?", (json.dumps(options), sheet_id)
            )

    def remember_workbook(self, url: str, tabs: list[dict[str, str]], *, replace: bool = False) -> None:
        """Record discovered tabs and refresh stored names of saved sheets."""
        base = workbook_url(url)
        if replace:
            self.conn.execute(
                "INSERT INTO workbook_watch(url,tabs) VALUES(?,?) "
                "ON CONFLICT(url) DO UPDATE SET tabs=excluded.tabs",
                (base, json.dumps(tabs)),
            )
        else:
            self.conn.execute(
                "INSERT OR IGNORE INTO workbook_watch(url,tabs) VALUES(?,?)", (base, json.dumps(tabs))
            )
        for tab in tabs:
            self.conn.execute(
                "UPDATE sheets SET tab_name=? WHERE url=? AND workbook_id IN "
                "(SELECT id FROM workbooks WHERE url=?)",
                (tab["name"], sheet_url(tab["url"]), base),
            )

    def workbook_urls(self, *, approved_only: bool = False) -> set[str]:
        """Read canonical file identifiers without loading any parsing options."""
        query = "SELECT url FROM workbooks"
        if approved_only:
            query += " WHERE EXISTS (SELECT 1 FROM sheets WHERE workbook_id=workbooks.id AND status='approved')"
        return {row["url"] for row in self.all(query)}

    def extension_workbooks(self) -> list[ExtensionWorkbook]:
        """List approved and empty workbooks that can accept new tabs."""
        return [
            self._extension_group(row)
            for row in self.all(
                "SELECT w.* FROM workbooks w WHERE EXISTS "
                "(SELECT 1 FROM sheets s WHERE s.workbook_id=w.id AND s.status='approved') "
                "OR NOT EXISTS (SELECT 1 FROM sheets s WHERE s.workbook_id=w.id) "
                "ORDER BY w.id"
            )
        ]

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
        sheets = self.all(
            "SELECT url FROM sheets WHERE workbook_id=? AND status='approved'", (workbook["id"],)
        )
        return {
            "id": int(workbook["id"]),
            "title": str(workbook["title"]),
            "url": str(workbook["url"]) + "/edit",
            "existing_urls": [sheet_url(row["url"]) for row in sheets],
        }

    def latest_cache_timestamp(self) -> float | None:
        """Return the newest approved sheet cache timestamp."""
        row = self.all(
            "SELECT MAX(c.fetched_at) AS timestamp FROM sheet_cache c "
            "JOIN sheets s ON s.id=c.sheet_id WHERE s.status='approved'"
        )[0]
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
        rows = self.all(
            "SELECT s.*,w.title AS workbook_title,c.fetched_at,COALESCE(st.invalid,0) AS invalid,"
            "r.revision AS repair_revision FROM sheets s "
            "LEFT JOIN sheet_structure st ON st.sheet_id=s.id "
            "LEFT JOIN sheet_repairs r ON r.sheet_id=s.id "
            "JOIN workbooks w ON w.id=s.workbook_id "
            "LEFT JOIN sheet_cache c ON c.sheet_id=s.id "
            "WHERE s.status='approved' ORDER BY s.id"
        )
        return [row for row in rows if not ignored_tab(row["tab_name"])]

    def cached_rows(self, sheet_id: int) -> str | None:
        """Return serialized rows for a sheet, if cached."""
        rows = self.all("SELECT rows FROM sheet_cache WHERE sheet_id=?", (sheet_id,))
        return str(rows[0]["rows"]) if rows else None

    def grade_display_title(self, title: str, url: str) -> str:
        """Show the persisted parent title and tab name for grouped sheets."""
        stored = self.all(
            "SELECT w.title AS workbook_title,s.tab_name,s.workbook_id FROM sheets s "
            "JOIN workbooks w ON w.id=s.workbook_id WHERE s.url=?",
            (sheet_url(url),),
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
        return {
            "id": int(rows[0]["id"]),
            "title": str(rows[0]["title"]),
            "sheet_ids": [int(row["id"]) for row in sheets],
        }

    def tab_states(self, workbook_id: int) -> dict[str, str]:
        """Read group-local decisions keyed by stable Google tab URL."""
        return {row["url"]: row["state"] for row in self.all(
            "SELECT url,state FROM tab_tracking WHERE workbook_id=?", (workbook_id,)
        )}

    def set_tab_state(self, workbook_id: int, url: str, state: str) -> None:
        """Persist a discovery result in the caller's transaction."""
        self.conn.execute(
            "INSERT INTO tab_tracking VALUES(?,?,?) ON CONFLICT(workbook_id,url) "
            "DO UPDATE SET state=excluded.state WHERE tab_tracking.state<>excluded.state",
            (workbook_id, sheet_url(url), state),
        )

    def remove_approved_sheet(self, sheet_id: int) -> RemovedSheet | None:
        """Remove one approved sheet and report whether its parent became empty."""
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            sheet = self.approved_sheet_with_workbook(sheet_id)
            if sheet is None:
                return None
            self.set_tab_state(sheet["workbook_id"], sheet["url"], "excluded")
            self._prune_grade_notifications([sheet_id])
            self.conn.execute("DELETE FROM sheets WHERE id=? AND status='approved'", (sheet_id,))
            empty = not self.all("SELECT 1 FROM sheets WHERE workbook_id=?", (sheet["workbook_id"],))
            if empty:
                self.conn.execute("UPDATE workbooks SET retain_empty=1 WHERE id=?", (sheet["workbook_id"],))
            return {
                "workbook_id": int(sheet["workbook_id"]),
                "workbook_title": str(sheet["workbook_title"]),
                "workbook_empty": empty,
            }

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
            self.conn.execute(
                "DELETE FROM workbook_watch WHERE url=(SELECT url FROM workbooks WHERE id=?)", (workbook_id,)
            )
            self.conn.execute("DELETE FROM workbooks WHERE id=?", (workbook_id,))
            return len(workbook["sheet_ids"])

    def parser_options(self, sheet_id: int, status: str) -> str | None:
        """Return serialized parser options for a sheet in the given state."""
        row = self.sheet(sheet_id, status)
        return str(row["parser_options"]) if row else None

    def set_parser_options(self, sheet_id: int, options: dict[str, object]) -> None:
        """Persist parser options for a sheet."""
        with nullcontext() if self.conn.in_transaction else self.conn:
            self.conn.execute(
                "UPDATE sheets SET parser_options=? WHERE id=?", (json.dumps(options), sheet_id)
            )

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
                    self.conn.execute("DELETE FROM workbook_watch WHERE url=?", (workbook_url(sheet["url"]),))
            self.queue(
                sheet["proposer"],
                [
                    bold("Таблица одобрена" if approve else "Таблица отклонена"),
                    "",
                    table_link(sheet["title"], sheet["url"]),
                ],
                kind="moderation",
            )
        return True

    def save_workbook(self, data: WorkbookDraft, admin_id: int, *, quick: bool = False) -> None:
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
                if not self.all(
                    "SELECT 1 FROM sheets WHERE workbook_id=? AND status='approved'", (workbook_id,)
                ):
                    self.conn.execute("UPDATE workbooks SET title=? WHERE id=?", (data["title"], workbook_id))
            if proposal:
                if self.sheet(int(proposal), "pending") is None:
                    raise SheetError("Предложение уже обработано")
                self.conn.execute("DELETE FROM sheets WHERE id=?", (proposal,))
            configured = data["configured"]
            for item in configured:
                parsed = Sheet(
                    item["rows"],
                    item["header"],
                    tuple(item["columns"]),
                    item["header_start"],
                    tuple(item["grade_columns"]),
                )
                sheet_id = self.add_sheet(
                    item["title"],
                    item["url"],
                    item["header"],
                    item["columns"],
                    data.get("proposer", admin_id),
                    "approved",
                    parsed=parsed,
                    workbook_id=workbook_id,
                    tab_name=item["tab_name"],
                )
                if quick:
                    lookup = IndexedSheetLookup(parsed)
                    for user in self.notification_users():
                        status, grades = lookup.lookup(user["name"])
                        if status == "found":
                            self.snapshot(user["telegram_id"], sheet_id, grades, [])
            saved = {sheet_url(item["url"]) for item in configured}
            excluded = set(data.get("excluded_urls", []))
            waiting = set(data.get("waiting_urls", []))
            for tab in data["tabs"]:
                if sheet_url(tab["url"]) in saved or ignored_tab(tab["name"]):
                    continue
                if tab["url"] in excluded:
                    self.set_tab_state(workbook_id, tab["url"], "excluded")
                elif tab["url"] in waiting:
                    self.set_tab_state(workbook_id, tab["url"], "waiting")
            all_tabs = data.get("all_tabs", data["tabs"])
            self.remember_workbook(all_tabs[0]["url"], all_tabs, replace=bool(extension))
            self.broadcast_sheets([(item["title"], item["url"]) for item in configured],
                                  skip=admin_id if quick else None)
            if quick:
                self.queue(admin_id, [
                    messages.render("onboarding.connected", title=data["title"], count=len(configured),
                                    total=len(data["tabs"]), id=workbook_id),
                    *(table_link(item["tab_name"], item["url"]) for item in configured),
                ], kind="structure", admin=True)
            if proposal:
                self.queue(
                    data["proposer"],
                    [bold("Таблица одобрена"), table_link(data["title"], data["url"])],
                    kind="moderation",
                )

    def save_proposal_selection(
        self,
        sheet_id: int,
        selection: dict[str, object],
        admin_id: int,
        title: str,
        url: str,
        proposer: int,
        actions: list[list[tuple[str, str]]],
    ) -> None:
        """Store tab choices and the corresponding moderation notification atomically."""
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN")
            self.set_parser_options(sheet_id, selection)
            self.queue(
                admin_id,
                [
                    bold(f"Предложение #{sheet_id}"),
                    table_link(title, url),
                    f"От пользователя {proposer}",
                    messages.render("replies.begin_workbook_1"),
                ],
                kind="proposal",
                admin=True,
                actions=actions,
            )

    def pending_sheet_ids(self) -> set[int]:
        """Return identifiers that still need moderation."""
        return {int(row["id"]) for row in self.all("SELECT id FROM sheets WHERE status='pending'")}

    def pending_repair(self, sheet_id: int) -> sqlite3.Row | None:
        """Return the last untrusted sheet separately from the student cache."""
        rows = self.all("SELECT * FROM sheet_repairs WHERE sheet_id=?", (sheet_id,))
        return rows[0] if rows else None

    def stage_repair(self, sheet_id: int, rows: list[list[str]], revision: str) -> None:
        """Refresh the draft rows without invalidating buttons on grade-only edits."""
        self.conn.execute(
            "INSERT INTO sheet_repairs VALUES(?,?,?,?) ON CONFLICT(sheet_id) DO UPDATE SET "
            "revision=excluded.revision,rows=excluded.rows,fetched_at=excluded.fetched_at",
            (sheet_id, revision, json.dumps(rows), time.time()),
        )

    def apply_layout(self, sheet_id: int, parsed: Sheet, fetched_at: float, *, manual: bool = False) -> None:
        """Commit coordinates, cache and signature in the caller's refresh or repair transaction."""
        options = {"header_start": parsed.header_start, "grade_columns": parsed.grade_columns}
        old = self.sheet(sheet_id, "approved")
        if old is None or ignored_tab(old["tab_name"]):
            raise SheetError(messages.render("structure.stale"))
        cached = self.cached_rows(sheet_id)
        previous_labels = set()
        if cached:
            previous = Sheet(json.loads(cached), old["header_row"], tuple(json.loads(old["name_columns"])),
                             **json.loads(old["parser_options"]))
            previous_labels = set(previous.labels.values())
        # A rename or manual selection must not reannounce existing grades as new.
        if manual or previous_labels.difference(parsed.labels.values()):
            for snapshot in self.all(
                "SELECT s.user_id,s.grades,u.name FROM snapshots s JOIN users u ON s.user_id=u.id "
                "WHERE s.sheet_id=?", (sheet_id,),
            ):
                status, current = parsed.lookup(snapshot["name"])
                if status == "found":
                    prior = json.loads(snapshot["grades"])
                    baseline = {k: prior.get(k, "") if k in previous_labels else v for k, v in current.items()}
                    self.conn.execute("UPDATE snapshots SET grades=? WHERE user_id=? AND sheet_id=?",
                                      (json.dumps(baseline), snapshot["user_id"], sheet_id))
        self.conn.execute("UPDATE sheets SET header_row=?,name_columns=?,parser_options=? WHERE id=?",
                          (parsed.header_row, json.dumps(parsed.name_columns), json.dumps(options), sheet_id))
        self.cache(sheet_id, parsed, fetched_at)
        signature = header_signature(parsed.rows, parsed.header_row, parsed.header_start)
        self.conn.execute("INSERT OR REPLACE INTO sheet_structure VALUES(?,?,0)",
                          (sheet_id, json.dumps(signature)))
        self.conn.execute("DELETE FROM sheet_repairs WHERE sheet_id=?", (sheet_id,))

    def replace_reparsed_layout(self, sheet_id: int, parsed: Sheet) -> None:
        """Store the fresh layout and baseline so existing grades are not reannounced."""
        with self.conn:
            self.conn.execute("BEGIN")
            self.conn.execute("DELETE FROM snapshots WHERE sheet_id=?", (sheet_id,))
            self.apply_layout(sheet_id, parsed, time.time())
            lookup = IndexedSheetLookup(parsed)
            for user in self.notification_users():
                status, grades = lookup.lookup(user["name"])
                if status == "found":
                    self.snapshot(user["telegram_id"], sheet_id, grades, [])

    def confirm_repair(self, sheet_id: int, revision: str, draft: ConfiguredSheet) -> None:
        """Validate the button revision and apply the latest rows of that structure."""
        with self.conn:
            pending = self.pending_repair(sheet_id)
            if not pending or pending["revision"] != revision:
                raise SheetError(messages.render("structure.stale"))
            rows = json.loads(pending["rows"])
            if header_signature(rows, draft["header"], draft["header_start"]) != header_signature(
                draft["rows"], draft["header"], draft["header_start"]
            ):
                raise SheetError(messages.render("structure.stale"))
            parsed = Sheet(rows, draft["header"], tuple(draft["columns"]), draft["header_start"],
                           tuple(draft["grade_columns"]))
            self.apply_layout(sheet_id, parsed, pending["fetched_at"], manual=True)
