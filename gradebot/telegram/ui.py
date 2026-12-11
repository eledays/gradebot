import time

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from ..messages import messages
from ..monitor import GradeReport, cache_caption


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


def menu(admin: bool = False) -> ReplyKeyboardMarkup:
    """Build the role-specific reply keyboard."""
    rows = [
        [messages.render("menu.grades"), messages.render("menu.tables")],
        [messages.render("menu.settings"), messages.render("menu.help")],
        [messages.render("menu.suggest"), messages.render("birthdays.upcoming_button")],
    ]
    if admin:
        rows.extend(
            [
                [messages.render("menu.members"), messages.render("menu.invite")],
                [messages.render("menu.add"), messages.render("menu.add_tab")],
                [messages.render("menu.birthdays")],
                [messages.render("menu.pending")],
                [messages.render("menu.refresh"), messages.render("menu.columns")],
                [messages.render("menu.remove"), messages.render("menu.remove_table")],
                [messages.render("menu.revoke")],
            ]
        )
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=text) for text in row] for row in rows],
        resize_keyboard=True,
        input_field_placeholder=messages.render("menu.placeholder"),
    )
