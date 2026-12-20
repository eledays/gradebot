"""Leader recommendations using isolated stores and synthetic cached data."""

from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message

from gradebot.db import Database
from gradebot.groups import Groups
from gradebot.monitor import Monitor
from gradebot.telegram.context import BotContext
from gradebot.telegram.onboarding import choose, match, welcome_leader
from gradebot.workbook_cache import Snapshot
from gradebot.xlsx import Export

URL = "https://docs.google.com/spreadsheets/d/example/edit#gid=8"
TABS = [{"name": "Main", "url": URL}]


@pytest.mark.parametrize(("cell", "expected"), [
    (["Для БПИ-261"], "group"), (["БПИ2610"], ""), (["АБПИ261"], ""),
    (["Beta", "Alpha"], "name"), (["Alpha"], ""), (["Beta Alpha"], "name"),
])
def test_match(cell: list[str], expected: str) -> None:
    """Ignore form responses, partial names and neighboring group identifiers."""
    tabs = [*TABS, {"name": "Ответы на форму БПИ261", "url": URL}]
    book = Export("Demo", {"Main": [cell]})
    assert match(Snapshot(tabs, book, 0), "БПИ261", "Alpha Beta") == expected


@pytest.mark.parametrize("title", ["Demo", "Demo БПИ261"])
async def test_leader_connect(title: str) -> None:
    """Only a current leader can connect a still-active, fresh recommendation."""
    db = Database(":memory:")
    db.set_leader(1)
    groups = Groups(db)
    try:
        target = groups.save("БПИ261")
        groups.assign(target, 20)
        other = groups.stores[target]
        other.register_admin(20, None, "Alpha Beta")
        monitor = Monitor(other, AsyncMock(), AsyncMock())
        ctx = BotContext(other, monitor, "", None, groups)
        db.add_sheet("Source", URL, 1, (1,), 1, "approved", tab_name="Main")
        book = Export(title, {"Main": [["ФИО", "A"], ["Alpha Beta", "x"]]})
        monitor.workbook_cache.put(URL, TABS, book)
        msg = AsyncMock()
        msg.from_user.id = 20
        await welcome_leader(msg, ctx)
        assert msg.answer.await_count == 2
        button = msg.answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
        callback = AsyncMock()
        callback.message = Mock(spec=Message)
        callback.message.answer = AsyncMock()
        callback.message.reply_markup = msg.answer.call_args.kwargs["reply_markup"]
        callback.message.edit_reply_markup = AsyncMock()
        monitor.deliver = AsyncMock()
        callback.data = button.callback_data
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=20, user_id=20))
        callback.from_user.id = 99
        await choose(callback, ctx, state)
        assert not await state.get_state()
        callback.from_user.id = 20
        monitor.workbook_cache.invalidate(URL)
        await choose(callback, ctx, state)
        assert not other.workbook_urls()
        monitor.workbook_cache.put(URL, TABS, book)
        db.remove_approved_sheet(1)
        await choose(callback, ctx, state)
        assert not other.workbook_urls()
        db.add_sheet("Source", URL, 1, (1,), 1, "approved", tab_name="Main")
        await choose(callback, ctx, state)
        assert not await state.get_state()
        assert len(other.workbook_urls()) == 1
        assert len(other.all("SELECT 1 FROM snapshots")) == 1
        callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
        await choose(callback, ctx, state)
        assert len(other.all("SELECT 1 FROM outbox")) == 1
        monitor.deliver.assert_awaited_once()
    finally:
        groups.close()
        db.close()


async def test_idle_drafts() -> None:
    """Expiry and eviction clear stale selections without touching an active dialog."""
    import asyncio

    from gradebot.telegram.storage import DraftIsolation

    storage = MemoryStorage()
    isolation = DraftIsolation(storage, ttl=0.01, limit=1)
    keys = [StorageKey(bot_id=1, chat_id=i, user_id=i) for i in range(2)]
    for key in keys:
        async with isolation.lock(key):
            await storage.set_state(key, "draft")
            await storage.set_data(key, {"snapshot": Export("Demo", {"A": [["x"]]})})
    assert await storage.get_state(keys[0]) is None
    async with isolation.lock(keys[1]):
        await asyncio.sleep(0.03)
        assert await storage.get_state(keys[1]) == "draft"
    await asyncio.sleep(0.03)
    assert await storage.get_state(keys[1]) is None
    assert not isolation.idle
    await isolation.close()
