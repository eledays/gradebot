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


async def test_slow_group_does_not_delay_next_refresh() -> None:
    """Allow a second refresh of a fast store while another group's scan is still waiting."""
    from gradebot.db import Database
    from gradebot.monitor import GroupMonitors, Monitor

    first, second = Database(":memory:"), Database(":memory:")
    slow = Monitor(first, None, AsyncMock())
    pool = GroupMonitors(slow)
    fast = pool.get(second)
    waiting, release = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs: object) -> None:
        """Simulate a slow Google workbook."""
        waiting.set()
        await release.wait()

    slow.scan = AsyncMock(side_effect=delayed)
    fast.scan = AsyncMock()
    async with asyncio.TaskGroup() as tasks:
        pool.schedule(tasks)
        await waiting.wait()
        await asyncio.sleep(0)
        pool.schedule(tasks)
        release.set()
    assert fast.scan.await_count == 2 and slow.scan.await_count == 1
    assert fast.scan.await_args_list[0].kwargs["batch"] is slow.scan.await_args.kwargs["batch"]
    first.close()
    second.close()


async def test_shared_backoff_survives_restart(tmp_path) -> None:
    """One Telegram retry deadline pauses notifications from every group."""
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    from gradebot.db import Database
    from gradebot.monitor import GroupMonitors, Monitor

    path = str(tmp_path / "secondary.sqlite3")
    first, second = Database(":memory:"), Database(path)
    bot = AsyncMock()
    pool = GroupMonitors(Monitor(first, None, bot))
    for user, db in enumerate((first, second), 1):
        db.register(user, "Alpha Beta")
        db.queue(user, ["test"])
    bot.send_message.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=2, text="test"), message="wait", retry_after=60
    )
    await pool.get(second).deliver()
    await pool.get(first).deliver()
    bot.send_message.assert_awaited_once()
    second.close()
    second = Database(path)
    pool = GroupMonitors(Monitor(first, None, bot))
    pool.get(second)
    await pool.get(first).deliver()
    bot.send_message.assert_awaited_once()
    first.close()
    second.close()


def test_hidden_birthday_survives_reimport_and_restart(tmp_path) -> None:
    """Persist an opt-out during blocking and suppress both lookup and notifications."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    from gradebot.birthdays import Birthday
    from gradebot.db import Database

    path = str(tmp_path / "privacy.sqlite3")
    db = Database(path)
    db.register(123, "Alpha Beta")
    db.register(124, "Gamma Delta")
    assert not db.toggle_birthday_preference(123, "public")
    assert db.block(123)
    db.close()
    db = Database(path)
    try:
        db.replace_birthdays([Birthday("ALPHA BETA", 4, 1)])
        assert not db.upcoming_birthdays(124, date(2026, 4, 1))
        assert db.enqueue_birthdays(datetime(2026, 4, 1, 10, tzinfo=ZoneInfo("Europe/Moscow"))) == 0
        assert db.unblock(123)
        assert db.join(123, None, "Alpha Beta", db.create_invitation())
        assert not db.birthday_preferences(123)[0]
        assert db.toggle_birthday_preference(123, "public")
        assert db.upcoming_birthdays(124, date(2026, 4, 1))
    finally:
        db.close()


async def test_batch_release_after_last_consumer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow unrelated group must not retain the other groups' parsed sheets."""
    from gradebot.db import Database
    from gradebot.sheets import export_url
    from gradebot.structure import workbook_url
    from gradebot.xlsx import Export

    first, second = Database(":memory:"), Database(":memory:")
    url = "https://docs.google.com/spreadsheets/d/shared/edit#gid=1"
    base = workbook_url(url)
    batch = RefreshBatch()
    batch.consumers[base] = {first, second}
    batch.tabs[base] = {export_url(url): "A"}
    book = Export("Demo", {"A": [["ФИО", "A"], ["Alpha Beta", "x"]]})
    monkeypatch.setattr("gradebot.monitor.download_export", AsyncMock(return_value=book))
    try:
        first.add_sheet("Demo", url, 1, (1,), 1, "approved")
        sheet = await batch.sheet(None, first.sheet(1, "approved"))
        batch.lookup(sheet)
        batch.release(first)
        assert batch.exports and batch.indexes
        batch.release(second)
        assert not batch.exports and not batch.indexes and not batch.tasks
    finally:
        first.close()
        second.close()
