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
    book.create_sheet("Ответы на форму 1")
    for tab in book:
        tab.append(["ФИО", tab.title])
        tab.append(["", 0])
    stream = BytesIO()
    book.save(stream)
    snapshot = parse_export(stream.getvalue(), "Test.xlsx")
    assert snapshot.title == "Test"
    assert set(snapshot.sheets) == {"A", "B"}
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


def test_cache_requires_complete_fresh_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """A different gid shares the file but incomplete or expired exports are ignored."""
    from gradebot.workbook_cache import WorkbookCache
    from gradebot.xlsx import Export

    cache = WorkbookCache()
    url = "https://docs.google.com/spreadsheets/d/book/edit"
    tabs = [{"name": name, "url": f"{url}#gid={i}"} for i, name in enumerate("AB")]
    book = Export("Book", {"A": [], "B": []})
    monkeypatch.setattr("gradebot.workbook_cache.time.monotonic", lambda: 10)
    cache.put(url, tabs, book)
    assert cache.get(tabs[1]["url"]).book is book
    assert cache.get(url.replace("book", "other")) is None
    cache.put(url, tabs, Export("Book", {"A": []}))
    assert cache.get(url) is None
    cache.put(url, tabs, book)
    monkeypatch.setattr("gradebot.workbook_cache.time.monotonic", lambda: 311)
    assert cache.get(url) is None


async def test_refresh_seeds_other_group_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refresh replaces old data even if the previous export is still warm."""
    from gradebot.db import Database
    from gradebot.monitor import GroupMonitors, Monitor
    from gradebot.xlsx import Export

    a, b = Database(":memory:"), Database(":memory:")
    first = Monitor(a, AsyncMock(), AsyncMock())
    other = GroupMonitors(first).get(b)
    url = "https://docs.google.com/spreadsheets/d/book/edit#gid=42"
    tabs = [{"name": "A", "url": url}]
    a.add_sheet("Custom", url, 1, (1,), 1, "approved", notify=False)
    first.discover = AsyncMock(return_value=tabs)
    book = Export("Original", {"A": [["A", "B"], ["", ""]]})
    download = AsyncMock(return_value=book)
    monkeypatch.setattr("gradebot.monitor.download_export", download)
    try:
        await first.scan()
        assert other.workbook_cache.get(url).book is book
        await first.scan()
        assert download.await_count == 2
        first.discover.side_effect = SheetError()
        monkeypatch.setattr("gradebot.monitor.fetch_sheet", AsyncMock(side_effect=SheetError()))
        await first.scan()
        assert other.workbook_cache.get(url) is None
    finally:
        a.close()
        b.close()


async def test_sparse_header_matches_rectangular_csv(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unrelated trailing notes outside a configured range and preserve shared data."""
    from gradebot.xlsx import Export

    url = "https://docs.google.com/spreadsheets/d/test/edit#gid=1"
    batch = RefreshBatch()
    batch.tabs[url.split("/edit")[0]] = {export_url(url): "Main"}
    book = Export("Test", {"Main": [["Студент", "A"], ["Alpha Beta", "", "", "note"]]})
    monkeypatch.setattr("gradebot.monitor.download_export", AsyncMock(return_value=book))
    source = dict(url=url, header_row=1, name_columns="[1]", parser_options='{"grade_columns":[2]}')
    sheet = await batch.sheet(None, source)
    assert sheet.labels == {2: "A"}
    assert book.sheets["Main"][0] == ["Студент", "A"]
