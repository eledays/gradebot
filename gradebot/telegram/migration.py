"""Private, read-only migration report available on either bot."""

import math
from datetime import datetime

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..groups import Groups
from ..messages import messages

PAGE_SIZE = 20


def report(
    groups: Groups, target: int, username: str, deadline: datetime, now: datetime, page: int
) -> tuple[str, InlineKeyboardMarkup]:
    """Count active recipients once, even if they hold several roles."""
    started = groups.root.transitioned_ids(target)
    users: set[int] = set()
    rows = []
    for group in groups.root.directory_rows():
        members = groups.stores[group["id"]].transition_recipients()
        users.update(members)
        rows.append(
            messages.render(
                "migration.group", name=group["name"], done=len(started & members), total=len(members)
            )
        )
    admins = set(groups.root.global_ids()) - users
    if admins:
        rows.append(messages.render("migration.admins", done=len(started & admins), total=len(admins)))
        users.update(admins)
    total, done = len(users), len(users & started)
    percent = round(100 * done / total) if total else 0
    filled = 10 * done // total if total else 0
    page = min(max(page, 0), max(0, (len(rows) - 1) // PAGE_SIZE))
    offset = page * PAGE_SIZE
    lines = [
        messages.render(
            "migration.summary",
            username=username,
            total=total,
            done=done,
            left=total - done,
            percent=percent,
            remaining_percent=100 - percent if total else 0,
            bar="█" * filled + "░" * (10 - filled),
        ),
        *rows[offset : offset + PAGE_SIZE],
        "",
        messages.render("migration.deadline", date=deadline.strftime("%d.%m.%Y в %H:%M")),
    ]
    if deadline > now:
        days, minutes = divmod(math.ceil((deadline - now).total_seconds() / 60), 1440)
        lines.append(messages.render("migration.time", days=days, hours=minutes // 60, minutes=minutes % 60))
    else:
        lines.append(messages.render("migration.finished"))
    buttons = [
        InlineKeyboardButton(text=messages.render(f"migration.{key}"), callback_data=f"migration:{index}")
        for key, index in (("previous", page - 1), ("refresh", page), ("next", page + 1))
        if 0 <= index * PAGE_SIZE < max(1, len(rows))
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[buttons])


async def refresh(callback: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup) -> None:
    """Telegram rejects a no-op edit when counts and the countdown are unchanged."""
    await callback.answer()
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode="HTML")
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message.lower():
                raise
