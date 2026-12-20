import asyncio
import json
import logging
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Coroutine
from datetime import datetime
from decimal import Decimal
from typing import Any, TypedDict, TypeVar
from zoneinfo import ZoneInfo

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import LinkPreviewOptions

from .autosetup import Roster
from .db import Database
from .logging_setup import audit
from .messages import messages
from .presentation import bold, display_dates, paginate, safe_lines, table_link, view_markup
from .repair import repair_layout, repair_summary, student_column
from .sheets import (
    IndexedSheetLookup,
    Sheet,
    SheetError,
    discover_sheets,
    export_url,
    fetch_sheet,
    grade_tabs,
    ignored_tab,
)
from .structure import (
    header_signature,
    workbook_changes,
    workbook_url,
)
from .tab_discovery import apply_observations, inspect_tabs
from .workbook_cache import Tabs, WorkbookCache
from .xlsx import Export, download_export


class CacheState(TypedDict):
    """Timestamp and freshness used by cache captions."""

    fetched_at: float | None
    stale: bool


class GradeReport(CacheState):
    """Cached grades and lookup status for one user and sheet."""

    sheet_id: int
    workbook_id: int
    title: str
    url: str
    status: str
    grades: dict[str, str]


class ScanResult(TypedDict):
    """Counters returned by a completed refresh."""

    updated: int
    failed: list[str]
    notifications: int
    structure_notifications: int


def cache_caption(report: CacheState, label: str = "Последнее обновление") -> str:
    """Format cache freshness and update time for Telegram HTML."""
    timestamp = report["fetched_at"]
    if timestamp is None:
        return "<i>Кэш ещё не загружен</i>"
    date = datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M:%S МСК")
    prefix = "Кэш устарел. " if report["stale"] else ""
    return f"<i>{prefix}{label}: {date}</i>"


def format_grades(report: GradeReport, *, limit: int | None = 3,
                  include_caption: bool = True) -> str:
    """Format one student grade report as safe Telegram HTML."""
    lines = [f"<b>{table_link(report['title'], report['url'])}</b>"]
    if report["status"] == "found":
        filled = [(label, value) for label, value in report["grades"].items() if value.strip()]
        recent = list(reversed(filled))
        visible = recent if limit is None else recent[:limit]
        if visible:
            lines.append("<pre>")
            for label, value in visible:
                lines.extend(safe_lines(f"- {display_dates(label).replace(' → ', ' — ')}: {display_dates(value)}"))
            lines.append("</pre>")
        if not filled:
            lines.append("Оценок пока нет")
        numbers = [
            Decimal(value.strip().replace(",", "."))
            for _, value in filled
            if re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?", value.strip())
        ]
        average = (
            f"{sum(numbers) / len(numbers):.2f}".rstrip("0").rstrip(".").replace(".", ",") if numbers else "—"
        )
        lines.extend(safe_lines(f"Среднее: {average}"))
        lines.append(f"Количество: {len(filled)}")
    else:
        lines.append(
            {
                "missing": "ФИО не найдено",
                "ambiguous": "Несколько совпадений ФИО",
                "unavailable": messages.render("replies.grades_sheet_unavailable"),
            }[report["status"]]
        )
    if include_caption:
        lines.extend(["", cache_caption(report)])
    return "\n".join(lines).replace("<pre>\n", "<pre>").replace("\n</pre>", "</pre>")


def subject_pages(report: GradeReport) -> list[str]:
    """Split a complete subject report into Telegram-sized pages."""
    if report["status"] != "found":
        return [format_grades(report)]
    grades = list(reversed([(k, v) for k, v in report["grades"].items() if v.strip()]))
    pages = []
    summary = format_grades(report, limit=0, include_caption=False).splitlines()[-2:]
    for offset in range(0, max(1, len(grades)), 10):
        part = {**report, "grades": dict(reversed(grades[offset:offset + 10]))}
        lines = format_grades(part, limit=None, include_caption=False).splitlines()
        lines[-2:] = summary
        pages.extend(paginate([*lines, "", cache_caption(report)]))
    return pages


T = TypeVar("T")


def comparable(value: str) -> str | Decimal:
    """Compare localized CSV numbers and dates with raw Excel values without rounding."""
    number = value.strip().replace(",", ".")
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?\s*%?", number):
        if number.endswith("%"):
            return Decimal(number[:-1].strip() + "e-2")
        return Decimal(number)
    return display_dates(value)


def changed_grades(previous: dict[str, str], grades: dict[str, str]) -> list[tuple[str, str]]:
    """Keep raw labels for delivery and avoid conflating duplicate localized labels."""
    if previous.keys() != grades.keys():
        old = {display_dates(k): v for k, v in previous.items()}
        if len(old) == len(previous) and len({display_dates(k) for k in grades}) == len(grades):
            previous = {k: old.get(display_dates(k), "") for k in grades}
    return [(k, v or "оценка удалена") for k, v in grades.items()
            if previous.get(k, "") != v and comparable(previous.get(k, "")) != comparable(v)]


# Sheet ID, linked title, repair summary and revision-bound action.
LayoutNotice = tuple[int, str, list[str], str]


class RefreshBatch:
    """Share downloads across scheduled scans, never their snapshots or notifications."""

    def __init__(self, limit: asyncio.Semaphore | None = None) -> None:
        """Keep even failed requests until this refresh finishes."""
        self.tasks: dict[tuple, asyncio.Task[Any]] = {}
        self.limit = limit or asyncio.Semaphore(4)
        self.tabs: dict[str, dict[str, str]] = {}
        self.catalog: dict[str, Tabs] = {}
        self.exports: dict[str, Export] = {}
        self.indexes: dict[int, IndexedSheetLookup] = {}
        self.consumers: dict[str, set[Database]] = {}
        self.keys: dict[str, set[tuple]] = {}

    def release(self, db: Database) -> None:
        """Free a file once the last scheduled group using it has finished."""
        for base, users in list(self.consumers.items()):
            users.discard(db)
            if users:
                continue
            del self.consumers[base]
            self.exports.pop(base, None)
            self.catalog.pop(base, None)
            self.tabs.pop(base, None)
            for key in self.keys.pop(base, set()):
                task = self.tasks.pop(key, None)
                if task and task.done() and not task.cancelled() and task.exception() is None:
                    self.indexes.pop(id(task.result()), None)

    def lookup(self, sheet: Sheet) -> IndexedSheetLookup:
        """Build one name index per parsed layout, including shared cohort sheets."""
        # Each index keeps its sheet alive, so object IDs cannot be reused in this batch.
        if id(sheet) not in self.indexes:
            self.indexes[id(sheet)] = IndexedSheetLookup(sheet)
        return self.indexes[id(sheet)]

    async def once(self, key: tuple, load: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """Coalesce concurrent reads with the same canonical source."""
        async def read() -> T:
            """Bound simultaneous Google requests across groups."""
            async with self.limit:
                return await load()

        if key not in self.tasks:
            self.tasks[key] = asyncio.create_task(read())
        return await self.tasks[key]

    async def sheet(self, session: aiohttp.ClientSession, source: sqlite3.Row,
                    cache: WorkbookCache | None = None, *, csv_only: bool = False) -> Sheet:
        """Resolve Google gids via discovery, sharing only the export and identical reads."""
        url = source["url"]
        key = export_url(url)
        base = workbook_url(url)
        parse_key = (key, source["header_row"], source["name_columns"], source["parser_options"], csv_only)
        self.keys.setdefault(base, set()).update({("xlsx", base), ("tabs", base), (key,), parse_key})
        name = self.tabs.get(base, {}).get(key)
        rows = None
        if name and not csv_only:
            async def fresh_export() -> Export:
                """Always refresh live data, then make it available to new groups."""
                if cache is None:
                    return await download_export(session, url)
                async with cache.lock(url):
                    try:
                        async with cache.downloads:
                            result = await download_export(session, url)
                    except (SheetError, aiohttp.ClientError, TimeoutError):
                        cache.invalidate(url)
                        raise
                    cache.put(url, self.catalog[base], result)
                    return result

            try:
                book = await self.once(("xlsx", base), fresh_export)
                self.exports[base] = book
                rows = book.sheets.get(name)
                if rows and source["header_row"] <= len(rows):
                    # CSV pads the header to the data width. Openpyxl emits sparse rows.
                    # Pad only this layout's last header, never mutate a shared export.
                    last = source["header_row"] - 1
                    width = len(rows[last])
                    for row in rows[last + 1:]:
                        for index in range(len(row) - 1, width - 1, -1):
                            if row[index].strip():
                                width = index + 1
                                break
                    if len(rows[last]) < width:
                        rows = rows.copy()
                        rows[last] = rows[last] + [""] * (width - len(rows[last]))
            except (SheetError, aiohttp.ClientError, TimeoutError):
                pass
        if rows is None:
            # Missing metadata or an Excel-incompatible tab title: use the exact gid.
            rows = await self.once((key,), lambda: fetch_sheet(session, url, raw=True))

        async def parse() -> Sheet:
            """Preserve raw headers for structure alerts on invalid layouts."""
            options = json.loads(source["parser_options"])
            if options.get("grade_columns"):
                options["grade_columns"] = tuple(options["grade_columns"])
            try:
                return Sheet(rows, source["header_row"], tuple(json.loads(source["name_columns"])), **options)
            except SheetError as exc:
                exc.rows = rows
                raise

        return await self.once(parse_key, parse)


class DeliveryPacer:
    """Share notification capacity and Telegram backoff across this bot's groups."""

    def __init__(self, deadline: float) -> None:
        """Reserve headroom for interactive commands by spacing background sends."""
        self.paused_until = deadline
        self.next_slot = 0.0
        self.lock = asyncio.Lock()

    async def acquire(self) -> bool:
        """Wait before reading sensitive payloads, then recheck any newly reported backoff."""
        async with self.lock:
            if time.time() < self.paused_until:
                return False
            delay = self.next_slot - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            if time.time() < self.paused_until:
                return False
            self.next_slot = time.monotonic() + 0.05
            return True


class Monitor:
    def __init__(self, db: Database, session: aiohttp.ClientSession | None,
                 bot: Bot, interval: int = 60) -> None:
        """Initialize this component and its state."""
        self.db, self.session, self.bot = db, session, bot
        self.workbook_cache = WorkbookCache()
        self.interval = interval
        self.lock = asyncio.Lock()
        self.delivery_lock = asyncio.Lock()
        self._drain_lock = asyncio.Lock()
        self.pacer: DeliveryPacer | None = None
        self.scan_lock = asyncio.Lock()
        self.schedule_changed = asyncio.Event()
        self.next_refresh = 0.0
        self.next_birthday_check = 0.0
        deadline = db.all("SELECT value FROM settings WHERE key='delivery_after'")
        self.delivery_after = float(deadline[0][0]) if deadline else 0.0

    async def inspect_user(self, user_id: int, *, baseline: bool = False) -> list[GradeReport]:
        """Read persisted cache only; never wait for Google or mutate it on /grades."""
        user = self.db.all("SELECT * FROM users WHERE telegram_id=?", (user_id,))[0]
        reports = []
        for sheet in self.db.approved_sheets_with_cache_time():
            cache = self.db.all("SELECT * FROM sheet_cache WHERE sheet_id=?", (sheet["id"],))
            status, grades, fetched_at = "unavailable", {}, None
            if cache:
                fetched_at = cache[0]["fetched_at"]
                parsed = Sheet(
                    json.loads(cache[0]["rows"]),
                    sheet["header_row"],
                    tuple(json.loads(sheet["name_columns"])),
                    **json.loads(sheet["parser_options"]),
                )
                status, grades = parsed.lookup(user["name"])
                if baseline and status == "found":
                    self.db.snapshot(user_id, sheet["id"], grades, [])
            reports.append(
                {
                    "sheet_id": sheet["id"],
                    "workbook_id": sheet["workbook_id"],
                    "title": self.db.grade_display_title(sheet["title"], sheet["url"]),
                    "url": sheet["url"],
                    "status": status,
                    "grades": grades,
                    "fetched_at": fetched_at,
                    "stale": bool(sheet["invalid"]) or fetched_at is None or time.time() - fetched_at > self.interval * 2,
                }
            )
        return reports

    async def check_user(self, user_id: int, name: str | None = None) -> list[str]:
        """Inspect a user while saving the initial comparison snapshot."""
        if name is not None:
            self.db.register(user_id, name)
        return [format_grades(r) for r in await self.inspect_user(user_id, baseline=True)]

    async def fetch(self, sheet: sqlite3.Row) -> Sheet:
        """Fetch and parse an approved sheet."""
        if self.session is None:
            raise RuntimeError("Google Sheets session is not available")
        return await fetch_sheet(
            self.session, sheet["url"], sheet["header_row"], json.loads(sheet["name_columns"]),
            **json.loads(sheet["parser_options"])
        )

    async def discover(self, url: str) -> list[dict[str, str]] | None:
        """Discover tabs from a Google workbook URL."""
        if self.session is None:
            return None
        return await discover_sheets(self.session, url)

    def reconcile_structure(self, sheet: sqlite3.Row, rows: list[list[str]],
                            parsed: Sheet | None, notices: list[LayoutNotice]) -> Sheet | None:
        """Resolve changed layouts before any fresh rows reach student comparisons."""
        sheet_id = sheet["id"]
        options = json.loads(sheet["parser_options"])
        signature = header_signature(rows, sheet["header_row"], options.get("header_start"))
        prior = self.db.all("SELECT * FROM sheet_structure WHERE sheet_id=?", (sheet_id,))
        last = json.loads(prior[0]["signature"]) if prior else None
        invalid = bool(prior and prior[0]["invalid"])
        column = student_column(rows, options.get("header_start") or sheet["header_row"], sheet["header_row"])
        if parsed and column and len(parsed.name_columns) == 1 and column not in parsed.name_columns:
            # Legacy settings may point at the group number even if the headers are stable.
            parsed = None
        if parsed and last == signature and not invalid:
            return parsed
        cached = self.db.cached_rows(sheet_id)
        trusted_rows = json.loads(cached) if cached else None
        baseline = (header_signature(trusted_rows, sheet["header_row"], options.get("header_start"))
                    if trusted_rows else None)
        if parsed and not invalid and (baseline is None or baseline == signature):
            self.db.conn.execute("INSERT OR REPLACE INTO sheet_structure VALUES(?,?,0)",
                                 (sheet_id, json.dumps(signature)))
            return parsed

        previous = None
        if trusted_rows:
            previous = Sheet(trusted_rows, sheet["header_row"],
                             tuple(json.loads(sheet["name_columns"])), **options)
        # Recovery can also happen when the author restores the original header.
        repaired = parsed if parsed and baseline == signature else repair_layout(
            previous, rows, [member["name"] for member in self.db.member_rows()]
        )
        link = table_link(sheet["title"], sheet["url"])
        if repaired:
            self.db.apply_layout(sheet_id, repaired, time.time())
            notices.append((sheet_id, link, repair_summary(previous, repaired), f"pick_columns:{sheet_id}"))
        else:
            pending = self.db.pending_repair(sheet_id)
            if pending and last == signature:
                self.db.stage_repair(sheet_id, rows, pending["revision"])
                return None
            revision = secrets.token_hex(8)
            self.db.stage_repair(sheet_id, rows, revision)
            self.db.conn.execute("INSERT OR REPLACE INTO sheet_structure VALUES(?,?,1)",
                                 (sheet_id, json.dumps(signature)))
            notices.append((sheet_id, link, [], f"repair:{sheet_id}:{revision}"))
        return repaired

    def queue_layout_notices(self, notices: list[LayoutNotice]) -> int:
        """Group successful repairs and requests for help, with buttons on the corresponding pages."""
        admin = self.db.admin_id()
        if admin is None:
            return 0
        count = 0
        for paused in (True, False):
            items = [item for item in notices if item[3].startswith("repair:") == paused]
            if not items:
                continue
            if len(items) == 1:
                lines = [messages.render("structure.help" if paused else "structure.repaired")]
            else:
                lines = [messages.render("structure.paused" if paused else "structure.recovered", count=len(items))]
            if paused:
                lines.append(messages.render("structure.uncertain"))
            actions = {}
            for sheet_id, link, summary, action in items:
                anchor = f"#{sheet_id}:"
                lines.extend(["", f"{anchor} {link}", *summary])
                label = messages.render("cache.repair" if paused else "structure.check_sheet", id=sheet_id)
                actions[anchor] = [(label, action)]
            self.db.queue(admin, lines, kind="structure", admin=True, actions=actions)
            count += 1
        return count

    async def reparse_problem_sheets(self, leader: int) -> list[tuple[int, str, bool]]:
        """Rebuild layouts for quarantined sheets from fresh per-tab exports."""
        async with self.scan_lock:
            term = self.db.moderation_scope()
            if leader != self.db.admin_id():
                return []
            targets = [row for row in self.db.approved_sheets_with_cache_time()
                       if row["invalid"] or row["repair_revision"]]
            result = []
            for target in targets:
                sheet_id = target["id"]
                if leader != self.db.admin_id() or term != self.db.moderation_scope():
                    break
                names = [member["name"] for member in self.db.member_rows()]
                parsed = None
                try:
                    # Use the exact Google gid, even when the XLSX sheet name differs.
                    rows = await fetch_sheet(self.session, target["url"], raw=True)
                    layout = (await asyncio.to_thread(Roster(names).suggest, rows)).layout
                    if layout:
                        parsed = Sheet(rows, layout["header"], layout["columns"],
                                       layout["header_start"], layout["grade_columns"])
                except (SheetError, aiohttp.ClientError, TimeoutError, UnicodeError) as exc:
                    audit("cache_refresh_failed", level=logging.WARNING, sheet_id=sheet_id, error=exc)
                async with self.lock:
                    if leader != self.db.admin_id() or term != self.db.moderation_scope():
                        break
                    current = self.db.sheet(sheet_id, "approved")
                    pending = self.db.pending_repair(sheet_id)
                    revision = pending["revision"] if pending else None
                    unchanged = current is not None and all(
                        target[key] == current[key]
                        for key in ("url", "tab_name", "header_row", "name_columns", "parser_options")
                    )
                    saved = (parsed is not None and unchanged and target["repair_revision"] == revision
                             and names == [member["name"] for member in self.db.member_rows()])
                    if saved:
                        self.db.replace_reparsed_layout(sheet_id, parsed)
                    result.append((sheet_id, target["title"], saved))
            return result

    async def scan(self, *, scheduled: bool = False, batch: RefreshBatch | None = None) -> ScanResult | None:
        """Refresh cached sheets and queue detected changes."""
        async with self.scan_lock:
            # A manual refresh may have moved the deadline while the scheduler waited.
            if scheduled and time.monotonic() < self.next_refresh:
                return None
            started = time.monotonic()
            audit("refresh_started", mode="scheduled" if scheduled else "manual")
            try:
                result = await self._scan(batch) if batch else await self._scan()
                audit(
                    "refresh_finished",
                    updated=result["updated"],
                    failed=len(result["failed"]),
                    notifications=result["notifications"],
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )
                return result
            except Exception as exc:
                audit("refresh_failed", level=logging.ERROR, error=exc)
                raise
            finally:
                # Start-to-start cadence keeps fast groups aligned even if another group is slow.
                self.next_refresh = (started if batch else time.monotonic()) + self.interval
                self.schedule_changed.set()

    async def read_refresh_rows(self, batch: RefreshBatch, sheet: sqlite3.Row) -> tuple[list[list[str]], Sheet | None]:
        """Check the original CSV layout before treating an XLSX difference as a change."""
        try:
            parsed = await batch.sheet(self.session, sheet, self.workbook_cache)
            rows = parsed.rows
        except SheetError as exc:
            if not hasattr(exc, "rows"):
                raise
            rows, parsed = exc.rows, None

        base = workbook_url(sheet["url"])
        name = batch.tabs.get(base, {}).get(export_url(sheet["url"]))
        book = batch.exports.get(base)
        if book is None or name not in book.sheets:
            return rows, parsed
        cached = self.db.cached_rows(sheet["id"])
        if not cached:
            return rows, parsed
        header = sheet["header_row"]
        start = json.loads(sheet["parser_options"]).get("header_start")
        baseline = header_signature(json.loads(cached), header, start)
        if parsed is not None and header_signature(rows, header, start) == baseline:
            return rows, parsed
        try:
            csv_sheet = await batch.sheet(self.session, sheet, csv_only=True)
        except (SheetError, aiohttp.ClientError, TimeoutError, UnicodeError):
            return rows, parsed
        if header_signature(csv_sheet.rows, header, start) == baseline:
            return csv_sheet.rows, csv_sheet
        return rows, parsed

    async def _scan(self, batch: RefreshBatch | None = None) -> ScanResult:
        """Fetch all sheets and update persistent state under the monitor lock."""
        failed, structures, workbooks = [], [], []
        notifications = 0
        sheets = self.db.all("SELECT * FROM sheets WHERE status='approved'")
        if batch is None and self.session is not None:
            batch = RefreshBatch()
        # Retain raw tab names for rename detection, but never fetch a Forms tab via CSV.
        current_names = {export_url(sheet["url"]): sheet["tab_name"] for sheet in sheets}
        # Discover each workbook once, even if many of its tabs are saved.
        for url in dict.fromkeys(workbook_url(sheet["url"]) for sheet in sheets):
            try:
                if batch:
                    tabs = await batch.once(("tabs", url), lambda url=url: self.discover(url + "/edit"))
                else:
                    tabs = await self.discover(url + "/edit")
                if tabs is not None:
                    current_names.update({export_url(tab["url"]): tab["name"] for tab in tabs})
                    eligible = grade_tabs(tabs)
                    if batch:
                        batch.catalog[url] = tabs
                        batch.tabs[url] = {export_url(tab["url"]): tab["name"] for tab in eligible}
                    cached = self.workbook_cache.get(url)
                    if cached and cached.tabs != tabs:
                        self.workbook_cache.invalidate(url)
                    workbooks.append((url, tabs))
            except Exception as exc:
                self.workbook_cache.invalidate(url)
                # A failed discovery is not evidence that tabs have disappeared.
                audit("workbook_discovery_failed", level=logging.WARNING, error=exc)
        # Fetch outside the state lock: cached commands remain immediate during network outages.
        ignored = {sheet["id"] for sheet in sheets if ignored_tab(current_names[export_url(sheet["url"])])}
        for sheet in sheets:
            if sheet["id"] in ignored:
                continue
            try:
                if batch:
                    rows, parsed = await self.read_refresh_rows(batch, sheet)
                else:
                    parsed = await self.fetch(sheet)
                    rows = parsed.rows
                structures.append((sheet["id"], rows, parsed))
            except Exception as exc:
                if hasattr(exc, "rows"):
                    structures.append((sheet["id"], exc.rows, None))
                    continue
                failed.append(sheet["title"])
                audit("cache_refresh_failed", level=logging.WARNING, sheet_id=sheet["id"], error=exc)
        # Only the file is shared between groups. Name matching runs outside the write transaction.
        observations = {}
        roster_names = [row["name"] for row in self.db.member_rows()]
        if batch and batch.exports:
            roster = Roster(roster_names)
            parents = {workbook_url(sheet["url"]): sheet["workbook_id"] for sheet in sheets}
            tracked = {sheet["url"] for sheet in sheets}
            for url, tabs in workbooks:
                book = batch.exports.get(url)
                if not book or not any(tab["url"] not in tracked for tab in grade_tabs(tabs)):
                    continue
                parent = parents[url]
                excluded = {key for key, state in self.db.tab_states(parent).items() if state == "excluded"}
                observations[url] = (parent, await asyncio.to_thread(
                    inspect_tabs, roster, tabs, book, tracked | excluded
                ))
        async with self.lock:
            with self.db.conn:
                # A sqlite context alone starts no transaction until the first write.
                # Nested add_sheet must not commit before snapshots and outbox records.
                if not self.db.conn.in_transaction:
                    self.db.conn.execute("BEGIN")
                structure_notifications = 0
                attached = 0
                if observations and roster_names != [row["name"] for row in self.db.member_rows()]:
                    observations.clear()
                active = {sheet["id"]: sheet for sheet in self.db.all(
                    "SELECT * FROM sheets WHERE status='approved'")}
                bases = {workbook_url(sheet["url"]) for sheet in active.values()}
                for watch in self.db.all("SELECT url FROM workbook_watch"):
                    if watch["url"] not in bases:
                        self.db.conn.execute("DELETE FROM workbook_watch WHERE url=?", (watch["url"],))
                for url, tabs in workbooks:
                    if url not in bases:
                        continue
                    previous = self.db.all("SELECT tabs FROM workbook_watch WHERE url=?", (url,))
                    old_tabs = json.loads(previous[0]["tabs"]) if previous else None
                    handled = set()
                    if url in observations:
                        parent, candidates = observations[url]
                        if candidates:
                            known = {tab["url"] for tab in old_tabs} if old_tabs is not None else None
                            handled, added = apply_observations(self.db, parent, candidates, known)
                            structure_notifications += int(added > 0) + int(len(handled) > added)
                            attached += added
                    if old_tabs is not None:
                        changes = workbook_changes([tab for tab in old_tabs if tab["url"] not in handled],
                                                   [tab for tab in tabs if tab["url"] not in handled])
                        if changes and self.db.admin_id() is not None:
                            self.db.queue(self.db.admin_id(), [bold("Изменились листы Google-таблицы"),
                                          table_link("Открыть таблицу", url + "/edit"), *changes,
                                          messages.render("structure.new_tabs")],
                                          kind="structure", admin=True)
                            structure_notifications += 1
                    self.db.remember_workbook(url, tabs, replace=True)
                if ignored:
                    self.db._prune_grade_notifications(sorted(ignored), keep_unidentified=True)
                fetched_by_id = {}
                paused = ignored | {row["sheet_id"] for row in self.db.all("SELECT sheet_id FROM sheet_repairs")}
                original = {sheet["id"]: sheet for sheet in sheets}
                notices: list[LayoutNotice] = []
                for sheet_id, rows, parsed in structures:
                    if sheet_id not in active:
                        continue
                    sheet = active[sheet_id]
                    # A manual repair completed during the download supersedes this read.
                    if any(sheet[key] != original[sheet_id][key] for key in
                           ("header_row", "name_columns", "parser_options")):
                        continue
                    fresh = self.reconcile_structure(sheet, rows, parsed, notices)
                    if fresh is None:
                        failed.append(sheet["title"])
                        paused.add(sheet_id)
                        continue
                    paused.discard(sheet_id)
                    if fresh is not parsed:
                        active[sheet_id] = self.db.sheet(sheet_id, "approved")
                    fetched_by_id[sheet_id] = (fresh, time.time())
                structure_notifications += self.queue_layout_notices(notices)
                users = self.db.notification_users()
                changes_by_user: dict[int, dict[int, list[tuple[str, str]]]] = {}
                for sheet in sorted(active.values(), key=lambda item: item["id"]):
                    sheet_id = sheet["id"]
                    if sheet_id in paused:
                        continue
                    cache = self.db.all("SELECT rows FROM sheet_cache WHERE sheet_id=?", (sheet_id,))
                    fresh = fetched_by_id.get(sheet_id)
                    if fresh is None and not cache:
                        continue
                    if fresh is not None:
                        parsed, timestamp = fresh
                        name_columns = tuple(json.loads(sheet["name_columns"]))
                        options = json.loads(sheet["parser_options"])
                        grade_columns = options.get("grade_columns")
                        selected = tuple(grade_columns) if grade_columns is not None else None
                        if (parsed.header_row != sheet["header_row"]
                                or parsed.name_columns != name_columns
                                or parsed.header_start != options.get("header_start")
                                or parsed.grade_columns != selected):
                            parsed = Sheet(parsed.rows, sheet["header_row"], name_columns, **options)
                        rows_changed = not cache or json.loads(cache[0]["rows"]) != parsed.rows
                        if rows_changed:
                            self.db.cache(sheet_id, parsed, timestamp)
                        else:
                            self.db.touch_cache(sheet_id, timestamp)
                    else:
                        parsed = Sheet(json.loads(cache[0]["rows"]), sheet["header_row"],
                                       tuple(json.loads(sheet["name_columns"])),
                                       **json.loads(sheet["parser_options"]))
                    snapshots = {row["user_id"]: row["grades"] for row in self.db.all(
                        "SELECT user_id,grades FROM snapshots WHERE sheet_id=?", (sheet_id,)
                    )}
                    lookup = batch.lookup(parsed) if batch else IndexedSheetLookup(parsed)
                    for user in users:
                        user_id = user["id"]
                        status, grades = lookup.lookup(user["name"])
                        if status != "found":
                            continue
                        previous_json = snapshots.get(user_id)
                        previous = json.loads(previous_json) if previous_json is not None else {}
                        values = changed_grades(previous, grades)
                        if values:
                            changes_by_user.setdefault(user_id, {})[sheet_id] = values
                        if user_id not in snapshots or previous != grades:
                            self.db.conn.execute(
                                "INSERT INTO snapshots VALUES(?,?,?) "
                                "ON CONFLICT(user_id,sheet_id) DO UPDATE SET grades=excluded.grades",
                                (user_id, sheet_id, json.dumps(grades)),
                            )
                for user in users:
                    changes = changes_by_user.get(user["id"])
                    if not changes or not user["notifications"]:
                        continue
                    lines = [bold("Найдены новые оценки"), ""]
                    grade_sections: dict[int, list[str]] = {}
                    for sheet_id, values in changes.items():
                        sheet = active[sheet_id]
                        section = [bold(self.db.grade_display_title(sheet["title"], sheet["url"]))]
                        for column, value in values:
                            section.extend(safe_lines(f"- {display_dates(column)}: {display_dates(value)}"))
                        section.append("")
                        grade_sections[sheet_id] = section
                        lines.extend(section)
                    self.db.queue(user["telegram_id"], lines, grade_sections=grade_sections)
                    notifications += 1
        # In multi-group mode dedicated workers drain the outbox. A burst of notifications
        # must not keep the shared CSV batch alive or hold the refresh lock.
        if self.pacer is None:
            await self.deliver()
        return {"updated": len(fetched_by_id) + attached, "failed": failed, "notifications": notifications,
                "structure_notifications": structure_notifications}

    async def deliver(self) -> None:
        """Send pending notifications with retry and failure handling."""
        if self._drain_lock.locked() or time.time() < self.delivery_after:
            return
        async with self._drain_lock:
            await self._drain()

    async def _drain(self) -> None:
        """Reserve each delivery slot once without locking removals for the entire batch."""
        for notification_id in self.db.due_notification_ids(time.time()):
            if self.pacer and not await self.pacer.acquire():
                return
            async with self.delivery_lock:
                if time.time() < self.delivery_after or (self.pacer and time.time() < self.pacer.paused_until):
                    return
                # An earlier send yielded to handlers that can prune or reschedule this item.
                item = self.db.due_notification(notification_id, time.time())
                if item is None:
                    continue
                if not self.db.authorized(item["user_id"]):
                    self.db.execute("DELETE FROM outbox WHERE id=?", (item["id"],))
                    continue
                if item["kind"].startswith("birthday_") and not self.db.birthday_delivery_allowed(item["id"]):
                    self.db.execute("UPDATE outbox SET status='cancelled' WHERE id=?", (item["id"],))
                    continue
                if item["kind"] in {"proposal", "structure"} and item["user_id"] != self.db.admin_id():
                    self.db.execute("UPDATE outbox SET status='cancelled' WHERE id=?", (item["id"],))
                    continue
                try:
                    kwargs = {}
                    if item["view_id"]:
                        kwargs = {
                            "parse_mode": "HTML",
                            "reply_markup": view_markup(self.db, item["view_id"]),
                            "link_preview_options": LinkPreviewOptions(is_disabled=True),
                        }
                    await self.bot.send_message(item["user_id"], item["text"], **kwargs)
                except TelegramForbiddenError as exc:
                    self.db.execute(
                        "UPDATE outbox SET status='blocked' WHERE user_id=? AND status='pending'",
                        (item["user_id"],),
                    )
                    audit(
                        "notification_blocked", level=logging.WARNING, notification_id=item["id"], error=exc
                    )
                except TelegramBadRequest as exc:
                    self.db.execute("UPDATE outbox SET status='failed' WHERE id=?", (item["id"],))
                    audit("notification_invalid", level=logging.ERROR, notification_id=item["id"], error=exc)
                except TelegramRetryAfter as exc:
                    audit("delivery_throttled", level=logging.WARNING, retry_after=exc.retry_after)
                    self.delivery_after = time.time() + exc.retry_after
                    if self.pacer:
                        self.pacer.paused_until = max(self.pacer.paused_until, self.delivery_after)
                    self.db.execute(
                        "INSERT INTO settings VALUES('delivery_after',?) ON CONFLICT(key) "
                        "DO UPDATE SET value=excluded.value",
                        (str(self.delivery_after),),
                    )
                    self.db.execute(
                        "UPDATE outbox SET next_attempt=? WHERE status='pending'", (self.delivery_after,)
                    )
                    break
                except Exception as exc:
                    attempts = item["attempts"] + 1
                    self.db.execute(
                        "UPDATE outbox SET attempts=?,next_attempt=? WHERE id=?",
                        (attempts, time.time() + min(3600, 2 ** min(attempts, 12)), item["id"]),
                    )
                    audit(
                        "notification_retry",
                        level=logging.WARNING,
                        notification_id=item["id"],
                        attempt=attempts,
                        error=exc,
                    )
                else:
                    self.db.execute("UPDATE outbox SET status='sent' WHERE id=?", (item["id"],))
                    audit("notification_sent", level=logging.DEBUG, notification_id=item["id"])

    async def run_delivery(self) -> None:
        """Poll the outbox independently of sheet refreshes."""
        while True:
            try:
                if time.monotonic() >= self.next_birthday_check:
                    self.db.enqueue_birthdays()
                    self.next_birthday_check = time.monotonic() + 60
                await self.deliver()
                self.db.cleanup()
            except Exception as exc:
                audit("delivery_failed", level=logging.ERROR, error=exc)
            await asyncio.sleep(2)

    async def run(self, interval: int) -> None:
        """Schedule periodic sheet refreshes."""
        self.interval = interval
        while True:
            self.schedule_changed.clear()
            delay = max(0, self.next_refresh - time.monotonic())
            if delay:
                try:
                    await asyncio.wait_for(self.schedule_changed.wait(), timeout=delay)
                except TimeoutError:
                    pass
                else:
                    continue
            try:
                await self.scan(scheduled=True)
            except Exception as exc:
                audit("monitor_failed", level=logging.ERROR, error=exc)


class GroupMonitors:
    """Schedule a common refresh while keeping delivery and manual refresh group-local."""

    def __init__(self, first: Monitor) -> None:
        """Reuse the Telegram and Google clients for every group."""
        self.first = first
        self.monitors = {first.db: first}
        self.pacer = DeliveryPacer(first.delivery_after)
        first.pacer = self.pacer
        self.download_limit = asyncio.Semaphore(4)
        self.active: set[Database] = set()

    def get(self, db: Database) -> Monitor:
        """Create each monitor once, including for groups added during polling."""
        if db not in self.monitors:
            self.monitors[db] = Monitor(db, self.first.session, self.first.bot, self.first.interval)
            self.monitors[db].pacer = self.pacer
            self.monitors[db].workbook_cache = self.first.workbook_cache
            self.pacer.paused_until = max(self.pacer.paused_until, self.monitors[db].delivery_after)
        return self.monitors[db]

    async def _refresh(self, monitor: Monitor, batch: RefreshBatch) -> None:
        """A failed group scan is logged by Monitor and cannot stop other workers."""
        try:
            await monitor.scan(scheduled=True, batch=batch)
        except Exception:
            # Monitor.scan already recorded the failure with the sanitized audit logger.
            pass
        finally:
            batch.release(monitor.db)
            self.active.discard(monitor.db)

    def schedule(self, tasks: asyncio.TaskGroup) -> None:
        """Share a batch among due groups without waiting for other groups to finish."""
        now = time.monotonic()
        batch = RefreshBatch(self.download_limit)
        for db, monitor in self.monitors.items():
            if db in self.active or monitor.scan_lock.locked() or monitor.next_refresh > now:
                continue
            for url in db.workbook_urls(approved_only=True):
                batch.consumers.setdefault(url, set()).add(db)
            self.active.add(db)
            tasks.create_task(self._refresh(monitor, batch))

    async def run(self, stores: dict[int, Database]) -> None:
        """Start new delivery workers promptly, even during prolonged Google requests."""
        workers: set[Database] = set()
        async with asyncio.TaskGroup() as tasks:
            while True:
                for db in tuple(stores.values()):
                    if db not in workers:
                        tasks.create_task(self.get(db).run_delivery())
                        workers.add(db)
                self.schedule(tasks)
                await asyncio.sleep(1)
