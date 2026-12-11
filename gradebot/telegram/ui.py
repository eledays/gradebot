import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from ..db import Database
from ..logging_setup import audit
from ..messages import messages
from ..monitor import GradeReport, cache_caption
from ..sheets import (
    SheetError,
    export_url,
)


def given_name(full_name: str) -> str:
    """Return the given name from a surname-first Russian full name."""
    parts = full_name.split()
    return parts[1] if len(parts) >= 2 else parts[0] if parts else ""


def help_message(
    interval: int,
    contact_username: str,
    *,
    admin: bool = False,
    name: str | None = None,
    fetched_at: float | None = None,
    mcp_enabled: bool = False,
) -> str:
    """Render the user help page from editable HTML templates."""
    if interval % 3600 == 0:
        period = f"{interval // 3600} ч"
    elif interval % 60 == 0:
        period = f"{interval // 60} мин"
    else:
        period = f"{interval} сек"
    greeting = (
        messages.render("help.greeting", person=given_name(name))
        if name
        else messages.render("help.greeting_anonymous")
    )
    parts = [greeting, messages.render("help.body", period=period)]
    if mcp_enabled:
        parts.append(messages.render("mcp.help"))
    if admin:
        parts.append(messages.render("help.admin"))
    contact = contact_username.strip().lstrip("@")
    if contact:
        parts.append(messages.render("help.contact", username=contact))
    parts.append(
        cache_caption(
            {
                "fetched_at": fetched_at,
                "stale": fetched_at is None or time.time() - fetched_at > interval * 2,
            },
            label="Последнее обновление кэша",
        )
    )
    return "\n\n".join(parts)


class Dialog(StatesGroup):
    reminder_interval = State()
    birthday_file = State()
    birthday_review = State()
    admin_name = State()
    requested_name = State()
    revoke = State()
    revoke_confirm = State()
    remove_confirm = State()
    remove_table_confirm = State()
    title = State()
    link = State()
    sheet_selection = State()
    sheet_layout = State()
    sheet_columns = State()
    sheet_retry = State()
    workbook_confirm = State()
    edit_columns = State()
    columns_id = State()
    subject_id = State()
    addtab_id = State()
    remove = State()
    remove_table_id = State()


def registration_summary(reports: list[GradeReport]) -> str:
    """Summarize missing, ambiguous, and unavailable grade reports."""
    if not reports:
        return messages.render("replies.no_sheets")
    missing = [r["title"] for r in reports if r["status"] == "missing"]
    ambiguous = [r["title"] for r in reports if r["status"] == "ambiguous"]
    unavailable = [r["title"] for r in reports if r["status"] == "unavailable"]
    if not missing and not ambiguous and not unavailable:
        return ""
    lines = []
    if missing or ambiguous:
        lines.append(messages.render("replies.registration_missing_sheets"))
        lines.extend(f"- {title}" for title in missing)
        lines.extend(f"- {title} — несколько совпадений ФИО" for title in ambiguous)
    if unavailable:
        lines.append(messages.render("replies.registration_unavailable_sheets"))
        lines.extend(f"• {title}" for title in unavailable)
    return "\n".join(lines)


def parse_spec(text: str) -> tuple[str, str, int, tuple[int, ...]]:
    """Parse a manually entered sheet specification."""
    pieces = [part.strip() for part in text.split("|")]
    if len(pieces) not in (2, 3, 4) or not pieces[0] or len(pieces[0]) > 200:
        raise SheetError("Формат: Название таблицы | ссылка | строка заголовков | столбцы ФИО")
    url = export_url(pieces[1])
    try:
        header = int(pieces[2]) if len(pieces) > 2 else 1
        columns = tuple(int(v.strip()) for v in pieces[3].split(",")) if len(pieces) > 3 else (1,)
    except ValueError as exc:
        raise SheetError("Строка и столбцы должны быть числами") from exc
    if not 1 <= header <= 100 or not columns or min(columns) < 1 or len(set(columns)) != len(columns):
        raise SheetError("Проверьте номера строки и столбцов (начинаются с 1)")
    return pieces[0], url, header, columns


def confirmation(action: str, token: str, label: str) -> InlineKeyboardMarkup:
    """Build a confirmation keyboard with a scoped token."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=label, callback_data=f"{action}:{token}"),
                InlineKeyboardButton(text="Отмена", callback_data=f"dismiss:{token}"),
            ]
        ]
    )


def menu(admin: bool = False) -> ReplyKeyboardMarkup:
    """Build the role-specific reply keyboard."""
    rows = [
        ["Мои оценки", "Таблицы"],
        ["Настройки", "Помощь"],
        ["Предложить таблицу", messages.render("birthdays.upcoming_button")],
    ]
    if admin:
        rows.extend(
            [
                ["Пользователи", "Создать ссылку"],
                ["Добавить таблицу", "Добавить лист"],
                ["Дни рождения"],
                ["Предложения"],
                ["Обновить", "Столбцы"],
                ["Удалить лист", "Удалить таблицу"],
                ["Заблокировать"],
            ]
        )
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=text) for text in row] for row in rows],
        resize_keyboard=True,
        input_field_placeholder="Выбери действие",
    )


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
        start = (
            isinstance(event, Message) and bool(event.text) and event.text.split(maxsplit=1)[0] == "/start"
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
        if isinstance(event, CallbackQuery) and isinstance(event.message, Message):
            if event.message.chat.type != "private":
                await event.answer(messages.render("access.private"), show_alert=True)
                return
        try:
            return await handler(event, data)
        except Exception as exc:
            audit("handler_failed", level=logging.ERROR, error=exc)
            raise
