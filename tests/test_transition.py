from collections.abc import Iterator
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, User

from gradebot.db import Database
from gradebot.groups import Groups
from gradebot.transition import MOSCOW, WEEK, LocalReply, Transition


@pytest.fixture
def move() -> Iterator[Transition]:
    """Use isolated stores and Telegram doubles."""
    db = Database(":memory:")
    db.set_leader(1)
    groups = Groups(db)
    old, new = AsyncMock(id=10), AsyncMock(id=20)
    try:
        yield Transition(groups, old, new, "destination")
    finally:
        groups.close()
        db.close()


def message(text: str) -> Message:
    """Create a private update."""
    return Message(
        message_id=1,
        date=1,
        chat=Chat(id=1, type="private"),
        from_user=User(id=1, is_bot=False, first_name="test"),
        text=text,
    )


async def test_switch(move: Transition) -> None:
    """Route by recipient, protect old commands, and preserve starts across restarts."""
    handler, send = AsyncMock(), AsyncMock()
    method = SendMessage(chat_id=1, text="test")
    await move.route(send, move.new, method)
    send.assert_awaited_with(move.old, method)
    await move.guard(handler, message("/help"), {"bot": move.new})
    handler.assert_not_awaited()
    await move.guard(handler, message("/start"), {"bot": move.old})
    assert not move.switched(1)
    await move.guard(handler, message("/start payload"), {"bot": move.new})
    move.db.record_transition(20, 1, "final")
    restarted = Transition(move.groups, move.old, move.new, "destination")
    assert restarted.deadline == move.deadline
    await restarted.route(send, move.old, method)
    send.assert_awaited_with(move.new, method)
    await restarted.guard(handler, message("/help"), {"bot": move.old})
    assert handler.await_count == 2
    prompt = move.old.await_args.args[0]
    assert isinstance(prompt, LocalReply)
    await move.route(send, move.old, prompt)
    send.assert_awaited_with(move.old, prompt)


async def test_reminders(move: Transition, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cover noon, secondary groups, the last message and cutoff."""
    clock = Mock(return_value=datetime(2026, 12, 18, 12, tzinfo=MOSCOW).timestamp())
    monkeypatch.setattr("gradebot.transition.time", Mock(time=clock))
    move.deadline = clock() + WEEK
    move.groups.stores[move.groups.save("second")].set_leader(2)
    assert not move.notice(clock() - 1)
    for _ in range(2):
        await move.remind(move.notice(clock()))
    assert {call.args[0].chat_id for call in move.old.await_args_list} == {1, 2}
    assert move.old.await_count == 2
    move.db.record_transition(20, 2, "started")
    clock.return_value = move.deadline - 300
    assert move.notice(clock()) == "final"
    await move.remind("final")
    assert move.old.await_count == 3
    assert move.old.await_args.args[0].chat_id == 1
    clock.return_value = move.deadline
    assert not move.active()
    assert not move.notice(clock())
    with pytest.raises(TelegramForbiddenError):
        await move.route(AsyncMock(), move.new, SendMessage(chat_id=1, text="test"))
    send = AsyncMock()
    method = SendMessage(chat_id=2, text="test")
    await move.route(send, move.old, method)
    send.assert_awaited_with(move.new, method)


async def test_legacy_poller_stops_at_deadline(move: Transition) -> None:
    """An idle legacy poller must stop even when nobody interacts with Telegram."""
    import asyncio
    import time

    stopped = asyncio.Event()
    dispatcher = Mock()

    async def poll(*args: object, **kwargs: object) -> None:
        """Stand in for the blocking polling loop."""
        await stopped.wait()

    dispatcher.start_polling = AsyncMock(side_effect=poll)
    dispatcher.stop_polling = AsyncMock(side_effect=stopped.set)
    move.db.record_transition(20, 1, "started")
    move.deadline = time.time() + 0.05
    await asyncio.wait_for(move.run(dispatcher), timeout=2)
    dispatcher.stop_polling.assert_awaited_once()
    assert not move.active()


async def test_real_dispatch_and_session_routing(move: Transition) -> None:
    """Exercise aiogram middleware order with no Telegram network calls."""
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.types import Update

    session = AiohttpSession()
    session.make_request = AsyncMock()
    old = Bot(f"10:{'a' * 35}", session=session)
    new = Bot(f"20:{'b' * 35}", session=session)
    campaign = Transition(move.groups, old, new, "destination")
    session.middleware(campaign.route)
    dispatcher = Dispatcher()
    dispatcher.message.outer_middleware(campaign.guard)

    @dispatcher.message()
    async def reply(event: Message) -> None:
        """Reply using the normal Telegram shortcut."""
        await event.answer("ok")

    await new.send_message(1, "test")
    assert session.make_request.await_args.args[0] is old
    await dispatcher.feed_update(new, Update(update_id=1, message=message("/start")))
    assert session.make_request.await_args.args[0] is new
    await old.send_message(1, "test")
    assert session.make_request.await_args.args[0] is new
    await dispatcher.feed_update(old, Update(update_id=2, message=message("/help")))
    bot, method = session.make_request.await_args.args
    assert bot is old and isinstance(method, LocalReply)
    await session.close()


async def test_report_counts_current_users_only(move: Transition) -> None:
    """Exclude strangers and revoked members, and count administrators only once."""
    move.db.grant_members([(2, "", "test"), (3, "", "removed")])
    move.db.block(3)
    group = move.groups.save("A & B")
    move.groups.stores[group].set_leader(4)
    move.db.set_global(5, True)
    for user in (1, 3, 4, 6):
        move.db.record_transition(20, user, "started")
    for bot in (move.old, move.new):
        await move.guard(AsyncMock(), message("/migration"), {"bot": bot})
        answer = bot.await_args.args[0]
        assert isinstance(answer, LocalReply)
        assert "Всего пользователей — 4" in answer.text
        assert "Перешли — 2 (50%)" in answer.text
        assert "A &amp; B — 1/1" in answer.text
        assert "вне групп — 0/1" in answer.text
        assert answer.reply_markup.inline_keyboard[0][0].callback_data == "migration:0"


async def test_report_refresh_rechecks_access(move: Transition) -> None:
    """A stale button must not expose data after the global role is removed."""
    from aiogram.types import CallbackQuery

    request = message("/migration")
    await move.guard(AsyncMock(), request, {"bot": move.new})
    assert not move.switched(1)
    callback = CallbackQuery(
        id="test",
        from_user=request.from_user,
        chat_instance="test",
        message=request.as_(move.old),
        data="migration:0",
    ).as_(move.old)
    move.db.record_transition(20, 1, "started")
    await move.guard(AsyncMock(), callback, {"bot": move.old})
    assert "Перешли — 1 (100%)" in move.old.await_args.args[0].text
    move.db.set_global(2, True)
    move.db.set_global(1, False)
    move.old.reset_mock()
    await move.guard(AsyncMock(), callback, {"bot": move.old})
    move.old.assert_awaited_once()
    assert move.old.await_args.args[0].show_alert
    await move.guard(AsyncMock(), request, {"bot": move.old})
    assert "Перешли" not in move.old.await_args.args[0].text
