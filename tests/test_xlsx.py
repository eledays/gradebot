"""Synthetic workbook imports."""

import asyncio
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from openpyxl import Workbook

from gradebot.monitor import RefreshBatch
from gradebot.sheets import SheetError, export_url
from gradebot.xlsx import parse_export


async def test_one_export_for_two_gids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tab order must not be used as Google gid."""
    book = Workbook()
    book.active.title = "B"
    book.create_sheet("A")
    for tab in book:
        tab.append(["ФИО", tab.title])
        tab.append(["", 0])
    stream = BytesIO()
    book.save(stream)
    snapshot = parse_export(stream.getvalue(), "Test.xlsx")
    assert snapshot.title == "Test"
    download = AsyncMock(return_value=snapshot)
    monkeypatch.setattr("gradebot.monitor.download_export", download)
    batch = RefreshBatch()
    base = "https://docs.google.com/spreadsheets/d/test"
    urls = [base + "/edit#gid=91", base + "/edit#gid=3"]
    batch.tabs[base] = dict(zip(map(export_url, urls), "AB", strict=True))
    sources = [dict(url=url, header_row=1, name_columns="[1]", parser_options="{}") for url in urls]
    results = await asyncio.gather(*(batch.sheet(None, source) for source in sources))
    assert [s.labels[2] for s in results] == ["A", "B"]
    assert results[0].rows[1][1] == "0"
    download.assert_awaited_once()


def test_invalid_export() -> None:
    """Reject an HTML error page."""
    with pytest.raises(SheetError):
        parse_export(b"<html>", "")
