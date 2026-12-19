"""Coordinate two Telegram identities while retaining a single database owner."""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage, TelegramMethod
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .groups import Groups
from .messages import messages
from .telegram import migration

MOSCOW = ZoneInfo("Europe/Moscow")
WEEK = 7 * 86400


class LocalReply(SendMessage):
    """A migration prompt always belongs to the chat that triggered it."""


class Transition:
    """Route private updates and outgoing messages by Telegram account."""

    def __init__(self, groups: Groups, old: Bot, new: Bot, username: str) -> None:
        """Bind the handover to stable bot IDs, even across service restarts."""
        self.groups, self.old, self.new, self.username = groups, old, new, username
        self.db = groups.root
        self.deadline = self.db.transition_deadline(new.id, old.id, time.time() + WEEK)
        self.keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=messages.render("transition.button"), url=f"https://t.me/{username}"
                    )
                ]
            ]
        )

    def switched(self, user: int) -> bool:
        """Only an explicit private start on the destination switches the route."""
        return self.db.transition_status(self.new.id, user) == "started"

    async def route(
        self, make_request: Callable[..., Awaitable[Any]], bot: Bot, method: TelegramMethod[Any]
    ) -> Any:
        """Select the recipient's bot for notifications and cross-user replies."""
        if isinstance(method, SendMessage) and not isinstance(method, LocalReply):
            if isinstance(method.chat_id, int) and method.chat_id > 0:
                if self.switched(method.chat_id):
                    bot = self.new
                elif time.time() < self.deadline:
                    bot = self.old
                else:
                    # Telegram won't accept delivery before the user's first /start.
                    raise TelegramForbiddenError(method=method, message="Awaiting migration")
        return await make_request(bot, method)

    async def guard(
        self, handler: Callable[..., Awaitable[Any]], event: Message | CallbackQuery, data: dict[str, Any]
    ) -> Any:
        """Run before group selection so obsolete buttons cannot change any state."""
        bot = data["bot"]
        user = event.from_user
        if not user:
            return None
        private = isinstance(event, Message) and event.chat.type == "private"
        if bot.id == self.old.id and not self.active():
            return None
        # This read-only admin command is the sole exception to personal routing.
        command = (event.text or "").split(maxsplit=1) if private else []
        callback = isinstance(event, CallbackQuery) and re.fullmatch(r"migration:(\d{1,8})", event.data or "")
        if callback or (command and command[0].lower().partition("@")[0] == "/migration"):
            chat = event.message if callback else event
            if (
                not isinstance(chat, Message)
                or chat.chat.type != "private"
                or chat.chat.id != user.id
                or user.id not in self.db.global_ids()
            ):
                if callback:
                    await event.answer(messages.render("access.denied"), show_alert=True)
                elif private:
                    await bot(LocalReply(chat_id=user.id, text=messages.render("access.denied")))
                return None
            text, keyboard = migration.report(
                self.groups,
                self.new.id,
                self.username,
                datetime.fromtimestamp(self.deadline, MOSCOW),
                datetime.fromtimestamp(time.time(), MOSCOW),
                int(callback[1]) if callback else 0,
            )
            if callback:
                await migration.refresh(event, text, keyboard)
            else:
                await bot(LocalReply(chat_id=user.id, text=text, reply_markup=keyboard, parse_mode="HTML"))
            return None
        if bot.id == self.new.id:
            if command and command[0].lower() in ("/start", f"/start@{self.username.lower()}"):
                self.db.record_transition(self.new.id, user.id, "started")
            if self.switched(user.id):
                return await handler(event, data)
            text = messages.render("transition.start")
            keyboard = None
        else:
            if not self.switched(user.id):
                return await handler(event, data)
            text = messages.render("transition.moved", username=self.username)
            keyboard = self.keyboard
        if isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=True)
        elif private:
            await bot(LocalReply(chat_id=user.id, text=text, reply_markup=keyboard))
        return None

    def notice(self, now: float) -> str:
        """Reserve the last ten minutes for the farewell broadcast."""
        if now >= self.deadline:
            return ""
        if self.deadline - now <= 600:
            return "final"
        local = datetime.fromtimestamp(now, MOSCOW)
        if local.hour < 12 or self.deadline - now < 3600:
            return ""
        return local.date().isoformat()

    async def remind(self, key: str) -> None:
        """Retry transient failures on the next pass and avoid repeat broadcasts."""
        users = set(self.db.global_ids())
        for store in self.groups.stores.values():
            users.update(store.transition_recipients())
        text = messages.render(
            "transition.final" if key == "final" else "transition.daily",
            username=self.username,
            deadline=datetime.fromtimestamp(self.deadline, MOSCOW).strftime("%d.%m в %H:%M"),
        )
        for user in sorted(users):
            if key != self.notice(time.time()):
                break
            if self.db.transition_status(self.new.id, user) in ("started", key):
                continue
            if not self.groups.membership(user) and user not in self.db.global_ids():
                continue
            try:
                await self.old(LocalReply(chat_id=user, text=text, reply_markup=self.keyboard))
            except (TelegramForbiddenError, TelegramBadRequest):
                pass
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after)
                return
            except TelegramAPIError:
                continue
            self.db.record_transition(self.new.id, user, key)
            await asyncio.sleep(0.1)

    def active(self) -> bool:
        """Never restart the legacy poller after the deadline."""
        return time.time() < self.deadline

    async def run(self, dispatcher: Dispatcher) -> None:
        """Cancel reminders on normal shutdown or failure of the old poller."""
        async with asyncio.TaskGroup() as tasks:
            timer = tasks.create_task(self.schedule(dispatcher))
            try:
                await dispatcher.start_polling(self.old, handle_signals=False, close_bot_session=False)
            finally:
                timer.cancel()

    async def schedule(self, dispatcher: Dispatcher) -> None:
        """Stop dual polling at the persisted deadline even during a slow broadcast."""
        try:
            async with asyncio.timeout(max(0, self.deadline - time.time())):
                while time.time() < self.deadline:
                    if key := self.notice(time.time()):
                        await self.remind(key)
                    await asyncio.sleep(30)
        except TimeoutError:
            pass
        await dispatcher.stop_polling()
