"""Read-only projections of approved sheets for MCP."""

import json
import sqlite3
import time
from datetime import UTC, datetime
from typing import Literal

from typing_extensions import TypedDict

from .db import Database
from .sheets import LookupStatus, Sheet

StructureStatus = Literal["ready", "no_cache", "invalid_structure"]
GradeStatus = Literal[LookupStatus, "no_cache", "invalid_structure", "sheet_not_found"]


class SheetInfo(TypedDict):
    """A configured sheet without any source rows or direct access URL."""

    sheet_id: int
    title: str
    tab_name: str


class WorkbookInfo(TypedDict):
    """One Google Sheets file and its approved sheets."""

    workbook_id: int
    title: str
    sheets: list[SheetInfo]


class CacheInfo(TypedDict):
    """State of the most recent cached data."""

    fetched_at: str | None
    stale: bool


class SheetStatus(TypedDict):
    """Configured layout and aggregate cache diagnostics."""

    sheet_id: int
    workbook_id: int
    title: str
    status: StructureStatus
    cache: CacheInfo
    header_start: int
    header_row: int
    name_columns: list[int]
    grade_columns: list[int] | None
    column_count: int | None
    record_count: int | None


class GradeValue(TypedDict):
    """A configured assessment and the caller's value."""

    label: str
    value: str | None


class GradeResult(TypedDict):
    """One sheet's grades or an explanation for their absence."""

    sheet_id: int
    workbook_id: int | None
    title: str | None
    status: GradeStatus
    cache: CacheInfo | None
    grades: list[GradeValue]


class GradeData:
    """Expose only the data needed by the three read tools."""

    def __init__(self, db: Database, interval: int) -> None:
        """Use the bot's cache and freshness interval."""
        self.db, self.interval = db, interval

    def list_sheets(self) -> list[WorkbookInfo]:
        """Group configured, approved sheets by their Google Sheets file."""
        groups: dict[int, WorkbookInfo] = {}
        for row in self.db.approved_sheets_with_cache_time():
            group = groups.setdefault(row["workbook_id"], {
                "workbook_id": row["workbook_id"], "title": row["workbook_title"], "sheets": [],
            })
            group["sheets"].append({"sheet_id": row["id"], "title": row["title"], "tab_name": row["tab_name"]})
        return [groups[workbook_id] for workbook_id in sorted(groups)]

    def _cache(self, row: sqlite3.Row) -> CacheInfo:
        """Report freshness of the last successful fetch in UTC."""
        timestamp = row["fetched_at"]
        return {
            "fetched_at": None if timestamp is None else datetime.fromtimestamp(timestamp, UTC).isoformat(),
            "stale": timestamp is None or time.time() - timestamp > self.interval * 2 or bool(row["invalid"]),
        }

    def sheet_status(self, sheet_id: int) -> SheetStatus | None:
        """Describe one approved sheet, counting rows with a populated name cell."""
        row = next(self.db.mcp_sheet_rows([sheet_id]), None)
        if row is None:
            return None
        status, parsed = _parse_cache(row)
        options = json.loads(row["parser_options"])
        name_columns = json.loads(row["name_columns"])
        header_start = options.get("header_start") or row["header_row"]
        count = None if parsed is None else sum(
            any(column <= len(record) and record[column - 1].strip() for column in name_columns)
            for record in parsed.rows[parsed.header_row:]
        )
        return {
            "sheet_id": sheet_id, "workbook_id": row["workbook_id"], "title": row["title"],
            "status": status, "cache": self._cache(row), "header_start": header_start,
            "header_row": row["header_row"], "name_columns": name_columns,
            "grade_columns": list(parsed.labels) if parsed else options.get("grade_columns"),
            "column_count": max(len(header) for header in parsed.rows[header_start - 1:parsed.header_row])
            if parsed else None,
            "record_count": count,
        }

    def my_grades(self, telegram_id: int, sheet_ids: list[int] | None) -> list[GradeResult]:
        """Read only the exact, unique row of an authorized caller on each requested sheet."""
        profile = self.db.mcp_profile(telegram_id)
        if profile is None:
            raise PermissionError("An active Gradebot profile is required")
        reports: dict[int, GradeResult] = {}
        for row in self.db.mcp_sheet_rows(sheet_ids):
            structure, parsed = _parse_cache(row)
            status: GradeStatus
            grades = {}
            if parsed is not None and structure == "ready":
                status, grades = parsed.lookup(profile["name"], exact=True)
            else:
                status = "no_cache" if structure == "no_cache" else "invalid_structure"
            reports[row["id"]] = {
                "sheet_id": row["id"], "workbook_id": row["workbook_id"], "title": row["title"],
                "status": status, "cache": self._cache(row),
                "grades": [{"label": label, "value": value or None} for label, value in grades.items()],
            }
        if sheet_ids is None:
            return list(reports.values())
        return [
            reports.get(sheet_id, {
                "sheet_id": sheet_id, "workbook_id": None, "title": None,
                "status": "sheet_not_found", "cache": None, "grades": [],
            })
            for sheet_id in dict.fromkeys(sheet_ids)
        ]


def _parse_cache(row: sqlite3.Row) -> tuple[StructureStatus, Sheet | None]:
    """Parse the last successful cache and withhold grades when the live layout is invalid."""
    invalid = bool(row["invalid"])
    if row["cache_rows"] is None:
        return ("invalid_structure" if invalid else "no_cache"), None
    try:
        sheet = Sheet(
            json.loads(row["cache_rows"]), row["header_row"],
            tuple(json.loads(row["name_columns"])), **json.loads(row["parser_options"]),
        )
    except (ValueError, TypeError, IndexError):
        return "invalid_structure", None
    return ("invalid_structure" if invalid else "ready"), sheet
