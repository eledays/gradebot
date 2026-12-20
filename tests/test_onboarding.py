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
from gradebot.telegram.states import Dialog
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


async def test_leader_preview() -> None:
    """Only a current leader can preview a still-active, fresh recommendation."""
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
        book = Export("Demo", {"Main": [["ФИО", "A"], ["Alpha Beta", "x"]]})
        monitor.workbook_cache.put(URL, TABS, book)
        msg = AsyncMock()
        msg.from_user.id = 20
        await welcome_leader(msg, ctx)
        assert msg.answer.await_count == 2
        assert "Demo" not in msg.answer.call_args.args[0]
        assert msg.answer.call_args.kwargs["reply_markup"] is None
        book.title = "Demo БПИ261"
        await welcome_leader(msg, ctx)
        button = msg.answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
        callback = AsyncMock()
        callback.message = Mock(spec=Message)
        callback.message.answer = AsyncMock()
        callback.data = button.callback_data
        state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=20, user_id=20))
        callback.from_user.id = 99
        await choose(callback, ctx, state)
        assert not await state.get_state()
        callback.from_user.id = 20
        await choose(callback, ctx, state)
        assert await state.get_state() == Dialog.workbook_confirm.state
        assert not other.workbook_urls()
        await state.clear()
        monitor.workbook_cache.invalidate(URL)
        await choose(callback, ctx, state)
        assert not await state.get_state()
        monitor.workbook_cache.put(URL, TABS, book)
        db.remove_approved_sheet(1)
        await choose(callback, ctx, state)
        assert not await state.get_state()
    finally:
        groups.close()
        db.close()
