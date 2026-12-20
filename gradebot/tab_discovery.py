"""Detect group arrivals on tabs in a fresh workbook export."""

from dataclasses import dataclass

from .autosetup import Roster
from .db import Database
from .messages import messages
from .presentation import table_link
from .sheets import IndexedSheetLookup, Sheet, grade_tabs, sheet_url
from .structure import TITLE_SEPARATOR
from .workbook_cache import Tabs
from .xlsx import Export


@dataclass(frozen=True)
class Observation:
    """One available tab evaluated against this group's roster only."""

    url: str
    name: str
    matches: int
    parsed: Sheet | None


def inspect_tabs(roster: Roster, tabs: Tabs, book: Export, skip: set[str]) -> list[Observation]:
    """Use only data present in this refresh, without falling back to per-tab downloads."""
    observations = []
    for tab in grade_tabs(tabs):
        url = sheet_url(tab["url"])
        rows = book.sheets.get(tab["name"])
        if url in skip or rows is None:
            continue
        suggestion = roster.suggest(rows)
        layout = suggestion.layout
        parsed = None
        if layout:
            parsed = Sheet(rows, layout["header"], layout["columns"],
                           layout["header_start"], layout["grade_columns"])
        observations.append(Observation(url, tab["name"], suggestion.matches, parsed))
    return observations


def apply_observations(db: Database, workbook_id: int, observations: list[Observation],
                       known: set[str] | None) -> tuple[set[str], int]:
    """Recheck group decisions under the scan lock and seed new baselines atomically."""
    source = db.extension_source(workbook_id)
    if not source or not source["existing_urls"]:
        return set(), 0
    states = db.tab_states(workbook_id)
    admin = db.admin_id()
    notified = set()
    added = []
    offers = []
    details = []
    actions = {}
    for item in observations:
        state = states.get(item.url)
        if state == "excluded" or db.all("SELECT 1 FROM sheets WHERE url=?", (item.url,)):
            continue
        if not item.parsed:
            if state != "waiting":
                db.set_tab_state(workbook_id, item.url, "waiting")
            continue
        if admin is None or state == "offered":
            continue
        title = source["title"] + TITLE_SEPARATOR + item.name
        link = table_link(title, item.url)
        # For legacy tabs we cannot tell whether the leader had deliberately skipped a match.
        arrived = state == "waiting" or (known is not None and item.url not in known)
        if not arrived or db.title_exists(title):
            db.set_tab_state(workbook_id, item.url, "offered")
            offers.append(messages.render("structure.found_details", matches=item.matches,
                                          tab=item.name))
        else:
            parsed = item.parsed
            sheet_id = db.add_sheet(title, item.url, parsed.header_row, parsed.name_columns, admin, "approved",
                                    parsed=parsed, workbook_id=workbook_id, tab_name=item.name)
            # Existing scores are visible immediately but must not appear as a flood of new grades.
            lookup = IndexedSheetLookup(parsed)
            for user in db.notification_users():
                status, grades = lookup.lookup(user["name"])
                if status == "found":
                    db.snapshot(user["telegram_id"], sheet_id, grades, [])
            added.append((title, item.url))
            anchor = f"#{sheet_id}"
            details.extend(["", f"{anchor} {link}", messages.render(
                "structure.joined_details", matches=item.matches, count=len(parsed.labels))])
            actions[anchor] = [(messages.render("structure.check_sheet", id=sheet_id),
                                f"pick_columns:{sheet_id}")]
        notified.add(item.url)
    if offers:
        anchor = db.all("SELECT id FROM sheets WHERE workbook_id=? AND status='approved' ORDER BY id LIMIT 1",
                        (workbook_id,))[0]["id"]
        db.queue(admin, [messages.render("structure.found", title=source["title"], count=len(offers),
                                         workbook=workbook_id), *offers],
                 kind="structure", admin=True,
                 actions=[[(messages.render("structure.open_tabs"), f"extend:{anchor}")]])
    if added:
        db.queue(admin, [messages.render("structure.joined", count=len(added)), *details],
                 kind="structure", admin=True, actions=actions)
        db.broadcast_sheets(added, skip=admin)
    return notified, len(added)
