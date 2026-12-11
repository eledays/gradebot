import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import (
    CallbackQuery,
    Message,
    ReplyKeyboardRemove,
)

from ..db import Database
from ..logging_setup import audit
from ..messages import messages


class AccessMiddleware(BaseMiddleware):
    def __init__(self, db: Database, contact: str) -> None:
        """Store the access repository and public contact name."""
        self.db, self.contact = db, contact.strip().lstrip("@")

    async def __call__(
        self,
        handler: Callable[[Message | CallbackQuery, dict[str, Any]], Awaitable[object]],
        event: Message | CallbackQuery,
        data: dict[str, Any],
    ) -> object:
        """Reject unauthorized updates before dispatching their handlers."""
        user = event.from_user
        if isinstance(event, Message) and event.chat.type != "private":
            if user and self.db.authorized(user.id):
                await event.answer(messages.render("access.private"))
            return
        start = (
            isinstance(event, Message) and bool(event.text) and event.text.split(maxsplit=1)[:1] == ["/start"]
        )
        pending = (
            user
            and isinstance(event, Message)
            and bool(event.text)
            and (not event.text.startswith("/") or event.text == "/cancel")
            and bool(self.db.has_join_draft(user.id))
        )
        if not user or (not self.db.authorized(user.id) and not (start or pending)):
            audit("access_denied", level=logging.DEBUG)
            text = messages.render("access.denied")
            if self.contact:
                text += f"\nДля связи: @{self.contact}"
            if isinstance(event, CallbackQuery):
                await event.answer(messages.render("access.denied"), show_alert=True)
            elif isinstance(event, Message) and event.chat.type == "private":
                await data["state"].clear()
                await event.answer(text, reply_markup=ReplyKeyboardRemove())
            return
        if isinstance(event, CallbackQuery) and (
            event.inline_message_id is not None
            or (event.message is not None and event.message.chat.type != "private")
        ):
            await event.answer(messages.render("access.private"), show_alert=True)
            return
        try:
            return await handler(event, data)
        except Exception as exc:
            audit("handler_failed", level=logging.ERROR, error=exc)
            raise
