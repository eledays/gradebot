"""Cross-group regression tests."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from gradebot.monitor import RefreshBatch


@pytest.mark.asyncio
async def test_shared_download_separate_layouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same CSV supports different group configurations in one pass."""
    download = AsyncMock(return_value=[["A", "B", "C"], ["", "", ""]])
    monkeypatch.setattr("gradebot.monitor.fetch_sheet", download)
    source = dict(url="https://docs.google.com/spreadsheets/d/abcdefghijklmno/edit#gid=1",
                  header_row=1, name_columns="[1]", parser_options="{}")
    batch = RefreshBatch()
    first, same, other = await asyncio.gather(
        batch.sheet(None, source), batch.sheet(None, source),
        batch.sheet(None, dict(source, name_columns="[2]")),
    )
    assert first is same and other is not first
    assert first.rows is other.rows
    download.assert_awaited_once()
