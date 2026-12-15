import time
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from ..messages import messages
from ..monitor import GradeReport


def given_name(full_name: str) -> str:
    """Return the given name from a surname-first Russian full name."""
    parts = full_name.split()
    return parts[1] if len(parts) >= 2 else parts[0] if parts else ""


def help_message(
    interval: int,
    contact_username: str,
    *,
    name: str | None = None,
    fetched_at: float | None = None,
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
    if fetched_at is None:
        status = messages.render("help.empty")
    else:
        date = datetime.fromtimestamp(fetched_at, ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M")
        key = "help.stale" if time.time() - fetched_at > interval * 2 else "help.fresh"
        status = messages.render(key, date=date)
    parts = [
        greeting,
        messages.render("help.body"),
        messages.render("help.period", period=period) + "\n" + status,
    ]
    contact = contact_username.strip().lstrip("@")
    if contact:
        parts.append(messages.render("help.contact", username=contact))
    return "\n\n".join(parts)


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


def confirmation(action: str, token: str, label: str) -> InlineKeyboardMarkup:
    """Build a confirmation keyboard with a scoped token."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=label, callback_data=f"{action}:{token}"),
                InlineKeyboardButton(
                    text=messages.render("actions.cancel"), callback_data=f"dismiss:{token}"
                ),
            ]
        ]
    )


def menu(admin: bool = False, section: str = "main") -> ReplyKeyboardMarkup:
    """Keep the main keyboard to four rows, with a way back from each submenu."""
    if admin and section == "students":
        keys = [("members", "invite"), ("birthdays", "revoke"), ("main",)]
    elif admin and section == "sheets":
        keys = [
            ("add", "add_tab"),
            ("pending", "refresh"),
            ("columns",),
            ("remove", "remove_table"),
            ("main",),
        ]
    else:
        keys = [("grades", "tables"), ("settings", "help"), ("suggest", "upcoming")]
        if admin:
            keys.append(("staff_students", "staff_sheets"))
    rows = [
        [messages.render("birthdays.upcoming_button" if key == "upcoming" else f"menu.{key}") for key in row]
        for row in keys
    ]
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=text) for text in row] for row in rows],
        resize_keyboard=True,
        input_field_placeholder=messages.render("menu.placeholder"),
    )
