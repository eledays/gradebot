"""Bounded Google workbook exports. Google gid is independent of Excel sheetId."""

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime
from io import BytesIO
from zipfile import ZipFile

import aiohttp
from openpyxl import load_workbook

from .sheets import SheetError, _google_response, ignored_tab
from .structure import workbook_url

Rows = list[list[str]]


@dataclass
class Export:
    """One snapshot indexed by exact tab name."""

    title: str
    sheets: dict[str, Rows]
    weight: int = field(init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        """Estimate retained list and string storage once in the parser thread."""
        self.weight = sum(80 + 96 * len(row) + 4 * sum(map(len, row))
                          for rows in self.sheets.values() for row in rows)


def cell_text(value: object) -> str:
    """Convert cached Excel values to the strings used by Sheet."""
    if value is None:
        return ""
    if isinstance(value, datetime) and not value.time():
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return str(value)


def parse_export(payload: bytes, filename: str) -> Export:
    """Limit both decompression and sparse worksheet expansion before caching rows."""
    try:
        with ZipFile(BytesIO(payload)) as archive:
            entries = archive.infolist()
            if len(entries) > 1500 or sum(e.file_size for e in entries) > 40_000_000:
                raise SheetError("Слишком большая таблица")
            for entry in entries:
                if entry.filename.endswith((".xml", ".rels")):
                    content = archive.read(entry)
                    if b"<!DOCTYPE" in content or b"\0" in content:
                        raise SheetError("Неподдерживаемый XML")
        book = load_workbook(BytesIO(payload), read_only=True, data_only=True, keep_links=False)
        try:
            title = filename.removesuffix(".xlsx").strip() or book.properties.title or ""
            sheets: dict[str, Rows] = {}
            budget = 1_000_000
            chars = 10_000_000
            for tab in book.worksheets:
                if ignored_tab(tab.title):
                    continue
                # Ignore inflated dimensions from blank formatted ranges.
                tab.reset_dimensions()
                rows: Rows = []
                for row in tab.values:
                    budget -= max(1, len(row))
                    if budget < 0 or len(rows) >= 50000 or len(row) > 2000:
                        raise SheetError("Слишком много ячеек")
                    values = [cell_text(v) for v in row]
                    chars -= sum(map(len, values))
                    if chars < 0:
                        raise SheetError("Слишком много текста")
                    rows.append(values)
                while rows and not any(rows[-1]):
                    rows.pop()
                sheets[tab.title] = rows
            return Export(title, sheets)
        finally:
            book.close()
    except SheetError:
        raise
    except Exception:
        raise SheetError("Не удалось прочитать XLSX") from None


async def download_export(session: aiohttp.ClientSession, url: str) -> Export:
    """Fetch the file once, independently of the gid in the submitted URL."""
    async with _google_response(session, workbook_url(url) + "/export?format=xlsx") as response:
        if response.status != 200:
            raise SheetError("Не удалось загрузить XLSX")
        data = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            data.extend(chunk)
            if len(data) > 10_000_000:
                raise SheetError("XLSX больше 10 МБ")
        if not data.startswith(b"PK"):
            raise SheetError("Google не вернул XLSX")
        disposition = response.content_disposition
        filename = disposition.filename if disposition else None
    return await asyncio.to_thread(parse_export, bytes(data), filename or "")
