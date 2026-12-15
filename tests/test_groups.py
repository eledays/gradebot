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
    source = dict(
        url="https://docs.google.com/spreadsheets/d/abcdefghijklmno/edit#gid=1",
        header_row=1,
        name_columns="[1]",
        parser_options="{}",
    )
    batch = RefreshBatch()
    first, same, other = await asyncio.gather(
        batch.sheet(None, source),
        batch.sheet(None, source),
        batch.sheet(None, dict(source, name_columns="[2]")),
    )
    assert first is same and other is not first
    assert first.rows is other.rows
    download.assert_awaited_once()


def test_directory_restart_and_isolation(tmp_path) -> None:
    """Legacy profiles stay in place, while new groups retain independent roles and links."""
    from gradebot.db import Database
    from gradebot.groups import Groups

    path = str(tmp_path / "main.sqlite3")
    db = Database(path)
    db.set_leader(1)
    db.register(1, "Alpha Beta")
    groups = Groups(db)
    group = groups.save("БПИ261")
    other = groups.stores[group]
    groups.assign(group, 2)
    with pytest.raises(ValueError):
        groups.assign(group, 1)
    link = other.create_invitation()
    assert groups.resolve(3, link) is other and not db.invitation_valid(link)
    assert other.begin_join(3, link)
    groups.close()
    db.close()
    db = Database(path)
    groups = Groups(db)
    other = groups.stores[group]
    assert groups.resolve(3) is other
    assert other.join(3, None, "Alpha Beta", link)
    assert groups.resolve(3, db.create_invitation()) is other
    assert other.admin_id() == 2 and db.admin_id() == 1
    assert not db.authorized(3) and not other.authorized(1)
    assert not db.set_global(1, False)
    assert db.set_global(4, True) and not db.authorized(4)
    groups.assign(1, None)
    assert db.global_ids() == [1, 4] and db.admin_id() is None
    groups.close()
    db.close()


async def test_scheduled_groups_share_source_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refresh two groups from one tab, keeping recipients and birthday rosters local."""
    from gradebot.birthdays import Birthday
    from gradebot.db import Database
    from gradebot.monitor import Monitor

    download = AsyncMock(return_value=[["A", "B"], ["Alpha Beta", "x"], ["Gamma Delta", "y"]])
    discover = AsyncMock(return_value=[])
    monkeypatch.setattr("gradebot.monitor.fetch_sheet", download)
    monkeypatch.setattr("gradebot.monitor.discover_sheets", discover)
    stores = [Database(":memory:"), Database(":memory:")]
    stores[0].replace_birthdays([Birthday("Alpha Beta", 1, 1)])
    assert stores[1].birthday_count() == 0
    for uid, (db, name) in enumerate(zip(stores, ["Alpha Beta", "Gamma Delta"], strict=True), 1):
        db.register(uid, name)
        db.add_sheet(
            "Shared",
            "https://docs.google.com/spreadsheets/d/shared/edit#gid=1",
            1,
            (1,),
            uid,
            "approved",
            notify=False,
        )
    batch = RefreshBatch()
    results = await asyncio.gather(
        *(Monitor(db, AsyncMock(), AsyncMock()).scan(scheduled=True, batch=batch) for db in stores)
    )
    assert all(report["updated"] == 1 for report in results)
    download.assert_awaited_once()
    discover.assert_awaited_once()
    assert len(batch.indexes) == 1
    for uid, db in enumerate(stores, 1):
        assert [row[0] for row in db.all("SELECT user_id FROM outbox")] == [uid]
        db.close()
