"""Persistent workbook and header comparisons, independent of student grade values."""

import sqlite3
from collections.abc import Mapping, Sequence
from typing import TypeVar

from .presentation import display_dates, safe_lines, table_link
from .sheets import SheetError, detect_layout, ignored_tab, sheet_url

SheetRow = Mapping[str, object] | sqlite3.Row
RowT = TypeVar("RowT", bound=SheetRow)
TITLE_SEPARATOR = " - "
LEGACY_TITLE_SEPARATOR = " \u00b7 "



def workbook_url(url: str) -> str:
    """Return the canonical workbook URL without tab selection."""
    return sheet_url(url).split("/edit")[0]


def group_sheets(sheets: Sequence[RowT]) -> list[list[RowT]]:
    """Group sheets by stored parent, falling back to URL for legacy rows."""
    groups = {}
    for sheet in sheets:
        workbook_id = sheet["workbook_id"] if "workbook_id" in sheet.keys() else None
        key = ("id", workbook_id) if workbook_id is not None else ("url", workbook_url(sheet["url"]))
        groups.setdefault(key, []).append(sheet)
    return list(groups.values())


def sheet_group_title(sheets: Sequence[SheetRow]) -> str:
    """Find the shared prefix in a group of tab titles."""
    common = []
    for parts in zip(*(str(sheet["title"]).replace(LEGACY_TITLE_SEPARATOR, TITLE_SEPARATOR)
                       .split(TITLE_SEPARATOR)[:-1] for sheet in sheets), strict=False):
        if len(set(parts)) != 1:
            break
        common.append(parts[0])
    return TITLE_SEPARATOR.join(common)


def tab_name_from_title(title: str, workbook_title: str) -> str:
    """Remove a workbook prefix from new and historical sheet titles."""
    for separator in (TITLE_SEPARATOR, LEGACY_TITLE_SEPARATOR):
        prefix = workbook_title + separator
        if title.startswith(prefix):
            return title[len(prefix):]
    return title


def header_signature(rows: list[list[str]], header_row: int,
                     header_start: int | None = None) -> dict[str, object]:
    """Summarize layout and headers without student grade data."""
    # XLSX includes empty styled cells. CSV may omit them or pad the entire grid.
    width = 0
    for row in rows:
        for index in range(len(row) - 1, width - 1, -1):
            if row[index].strip():
                width = index + 1
                break
    start = header_start or header_row
    headers = [[display_dates(value.strip()) for value in row] for row in rows[start - 1:header_row]]

    for row in headers:
        while row and not row[-1]:
            row.pop()
    try:
        detected = detect_layout(rows)
        detected = {key: detected[key] for key in ("header_start", "header", "columns")}
        detected["columns"] = list(detected["columns"])
    except SheetError:
        detected = None
    return {"width": width, "headers": headers, "detected": detected}


def workbook_changes(old: Sequence[dict[str, str]], new: Sequence[dict[str, str]]) -> list[str]:
    """Describe added, renamed, or removed workbook tabs."""
    old = {sheet_url(tab["url"]): tab["name"] for tab in old}
    new = {sheet_url(tab["url"]): tab["name"] for tab in new}
    lines = []
    for url, name in new.items():
        if ignored_tab(name):
            continue
        if url not in old or ignored_tab(old[url]):
            lines.append("Новый лист: " + table_link(name, url))
        elif old[url] != name:
            lines.extend(safe_lines(f"Лист переименован: {old[url]} → {name}"))
    for url, name in old.items():
        if url not in new and not ignored_tab(name):
            lines.extend(safe_lines(f"Лист удалён или скрыт: {name}"))
    return lines
