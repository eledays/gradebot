"""Re-evaluate dormant tabs without using a different group's parsing choices."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from gradebot.db import Database
from gradebot.monitor import Monitor, RefreshBatch
from gradebot.xlsx import Export

BASE = "https://docs.google.com/spreadsheets/d/roster/edit#gid="
TABS = [{"name": name, "url": BASE + str(i)} for i, name in enumerate(
    ["Main", "Quiz", "Ответы на форму 1"])]


def register_group(path: str, name: str) -> Database:
    """Create one active sheet with another tab still dormant."""
    db = Database(path)
    db.set_leader(999)
    db.register(123, name)
    db.add_sheet("Course", TABS[0]["url"], 1, (1,), 999, "approved", tab_name="Main")
    return db


def export(name: str, value: str = "x") -> Export:
    """Return a complete synthetic snapshot, including a matching ignored form."""
    return Export("Course", {
        "Main": [["ФИО", "A"], ["Alpha Beta", ""], ["Gamma Delta", ""]],
        "Quiz": [["ФИО", "Почта", "B"], [name, "", value]],
        "Ответы на форму 1": [["ФИО", "C"], ["Alpha Beta", ""]],
    })


async def test_dormant_sheet_joins_then_tracks_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the shared XLSX, persist the baseline, and honor a subsequent explicit removal."""
    path = str(tmp_path / "roster.sqlite3")
    db = register_group(path, "Alpha Beta")
    download = AsyncMock(return_value=export("Gamma Delta"))
    monkeypatch.setattr("gradebot.monitor.discover_sheets", AsyncMock(return_value=TABS))
    monkeypatch.setattr("gradebot.monitor.download_export", download)
    csv = AsyncMock()
    monkeypatch.setattr("gradebot.monitor.fetch_sheet", csv)
    try:
        await Monitor(db, AsyncMock(), AsyncMock()).scan()
        assert db.tab_states(1) == {TABS[1]["url"]: "waiting"}
        db.close()
        db = Database(path)
        monitor = Monitor(db, AsyncMock(), AsyncMock())
        download.return_value = export("Alpha Beta")
        result = await monitor.scan()
        assert result == dict(updated=2, failed=[], notifications=0, structure_notifications=1)
        assert download.await_count == 2
        assert len(db.sheets_by_status("approved")) == 2
        assert json.loads(db.sheet(2, "approved")["parser_options"])["grade_columns"] == [3]
        assert (await monitor.inspect_user(123))[1]["grades"] == {"B": "x"}
        result = await monitor.scan()
        assert result["notifications"] == result["structure_notifications"] == 0
        download.return_value = export("Alpha Beta", "y")
        assert (await monitor.scan())["notifications"] == 1
        db.remove_approved_sheet(2)
        await monitor.scan()
        assert len(db.sheets_by_status("approved")) == 1
        assert db.tab_states(1)[TABS[1]["url"]] == "excluded"
        csv.assert_not_awaited()
    finally:
        db.close()


async def test_new_tab_shared_export_independent_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    """A newly created matching tab belongs to one group only."""
    stores = [register_group(":memory:", n) for n in ["Alpha Beta", "Gamma Delta"]]
    download = AsyncMock(return_value=export("Alpha Beta"))
    monkeypatch.setattr("gradebot.monitor.discover_sheets", AsyncMock(return_value=TABS))
    monkeypatch.setattr("gradebot.monitor.download_export", download)
    try:
        for db in stores:
            with db.conn:
                db.remember_workbook(BASE + "0", TABS[:1])
        batch = RefreshBatch()
        results = await asyncio.gather(*(Monitor(db, AsyncMock(), AsyncMock()).scan(batch=batch) for db in stores))
        assert [r["updated"] for r in results] == [2, 1]
        assert [r["structure_notifications"] for r in results] == [1, 1]
        assert [len(db.sheets_by_status("approved")) for db in stores] == [2, 1]
        download.assert_awaited_once()
    finally:
        for db in stores:
            db.close()


async def test_existing_match_requires_review_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never silently override a potential manual choice from before the migration."""
    db = register_group(":memory:", "Alpha Beta")
    monitor = Monitor(db, AsyncMock(), AsyncMock())
    monkeypatch.setattr("gradebot.monitor.discover_sheets", AsyncMock(return_value=TABS))
    monkeypatch.setattr("gradebot.monitor.download_export", AsyncMock(return_value=export("Alpha Beta")))
    try:
        assert (await monitor.scan())["structure_notifications"] == 1
        assert (await monitor.scan())["structure_notifications"] == 0
        assert db.tab_states(1)[TABS[1]["url"]] == "offered"
        assert len(db.sheets_by_status("approved")) == 1
    finally:
        db.close()


async def test_missing_export_cannot_reuse_old_roster_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """An outage cannot promote a dormant tab from old cached data."""
    from gradebot.sheets import SheetError

    db = register_group(":memory:", "Alpha Beta")
    monitor = Monitor(db, AsyncMock(), AsyncMock())
    with db.conn:
        db.set_tab_state(1, TABS[1]["url"], "waiting")
    monitor.workbook_cache.put(BASE + "0", TABS, export("Alpha Beta"))
    monkeypatch.setattr("gradebot.monitor.discover_sheets", AsyncMock(return_value=TABS))
    monkeypatch.setattr("gradebot.monitor.download_export", AsyncMock(side_effect=SheetError()))
    csv = AsyncMock(return_value=export("Alpha Beta").sheets["Main"])
    monkeypatch.setattr("gradebot.monitor.fetch_sheet", csv)
    try:
        assert (await monitor.scan())["updated"] == 1
        assert len(db.sheets_by_status("approved")) == 1
        assert db.tab_states(1)[TABS[1]["url"]] == "waiting"
        csv.assert_awaited_once()
    finally:
        db.close()


async def test_atomic_arrivals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry a failed announcement without leaving unannounced sheets behind."""
    db = register_group(":memory:", "Alpha Beta")
    db.register_admin(999, None, "Gamma Delta")
    tabs = [*TABS, {"name": "Final", "url": BASE + "8"}]
    book = export("Alpha Beta")
    book.sheets["Final"] = book.sheets["Quiz"]
    monkeypatch.setattr("gradebot.monitor.discover_sheets", AsyncMock(return_value=tabs))
    monkeypatch.setattr("gradebot.monitor.download_export", AsyncMock(return_value=book))
    monitor = Monitor(db, AsyncMock(), AsyncMock())
    try:
        db.remember_workbook(BASE + "0", TABS[:1])
        db.conn.commit()
        with monkeypatch.context() as patch:
            def fail(*args: object, **kwargs: object) -> None:
                """Simulate a failed outbox write."""
                raise RuntimeError("write failed")

            patch.setattr(db, "queue", fail)
            with pytest.raises(RuntimeError):
                await monitor.scan()
        assert len(db.sheets_by_status("approved")) == 1
        await monitor.scan()
        assert len(db.sheets_by_status("approved")) == 3
        assert len(db.all("SELECT id FROM outbox WHERE user_id=999")) == 1
        assert len(db.all("SELECT id FROM outbox WHERE kind='table' AND user_id=123")) == 1
    finally:
        db.close()


async def test_legacy_tabs_share_one_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two legacy matches in one workbook should give one selection prompt."""
    db = register_group(":memory:", "Alpha Beta")
    book = export("Alpha Beta")
    book.sheets["Final"] = book.sheets["Quiz"]
    tabs = [*TABS, {"name": "Final", "url": BASE + "8"}]
    monkeypatch.setattr("gradebot.monitor.discover_sheets", AsyncMock(return_value=tabs))
    monkeypatch.setattr("gradebot.monitor.download_export", AsyncMock(return_value=book))
    try:
        result = await Monitor(db, AsyncMock(), AsyncMock()).scan()
        assert result["structure_notifications"] == 1
        alerts = db.all("SELECT text FROM outbox WHERE kind='structure'")
        assert len(alerts) == 1
        assert "Quiz" in alerts[0]["text"] and "Final" in alerts[0]["text"]
    finally:
        db.close()
