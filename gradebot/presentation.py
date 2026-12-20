"""HTML messages and persistent, owner-scoped pagination."""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Sequence
from datetime import datetime
from html import escape
from typing import TYPE_CHECKING

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message

if TYPE_CHECKING:
    from .db import Database


_ISO_DATE = re.compile(r"(?<!\w)\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?![\w:+])")


def display_dates(text: str) -> str:
    """Localize ISO dates for Telegram only, preserving meaningful time and raw comparison keys."""
    def replace(match: re.Match[str]) -> str:
        """Leave malformed date-like labels untouched."""
        try:
            value = datetime.fromisoformat(match[0])
        except ValueError:
            return match[0]
        result = value.strftime("%d.%m.%Y")
        if value.time() != datetime.min.time():
            result += " " + value.time().isoformat(timespec="auto" if value.second or value.microsecond else "minutes")
        return result

    return _ISO_DATE.sub(replace, text)


def bold(value: object) -> str:
    """Escape and wrap a value in a Telegram bold tag."""
    return f"<b>{escape(str(value))}</b>"


def table_link(title: str, url: str) -> str:
    """Build a safely escaped Telegram HTML link to a sheet."""
    title = " ".join(title.split())
    return f'<a href="{escape(url, quote=True)}">{escape(title)}</a>'


def safe_lines(value: object) -> list[str]:
    # Split before escaping so HTML entities and Telegram tags remain intact.
    """Escape and split untrusted text into short lines."""
    return [
        escape(line[offset : offset + 400])
        for line in str(value).split("\n")
        for offset in range(0, max(len(line), 1), 400)
    ]


def paginate(lines: Sequence[str], limit: int = 3500) -> list[str]:
    """Split HTML lines into pages within the Telegram message limit."""
    pages, current = [], []
    in_pre = False
    for line in lines:
        next_in_pre = False if line.endswith("</pre>") else True if line.startswith("<pre>") else in_pre
        suffix = "\n</pre>" if next_in_pre else ""
        if len(line) + len(suffix) > limit:
            raise ValueError("Message line exceeds page size")
        if current and len("\n".join([*current, line])) + len(suffix) > limit:
            if in_pre:
                current.append("</pre>")
            pages.append("\n".join(current).replace("<pre>\n", "<pre>").replace("\n</pre>", "</pre>"))
            current = ["<pre>"] if in_pre else []
        current.append(line)
        in_pre = next_in_pre
    if current:
        pages.append("\n".join(current).replace("<pre>\n", "<pre>").replace("\n</pre>", "</pre>"))
    return pages or ["Нет данных"]


def create_view(db: Database, owner: int, lines: Sequence[str], *, admin: bool = False,
                actions: list[list[tuple[str, str]]] | dict[str, list[tuple[str, str]]] | None = None,
                pages: list[str] | None = None) -> tuple[str, list[str]]:
    """Create an owner-scoped persistent pagination view."""
    pages = pages if pages is not None else paginate(lines)
    view_id = secrets.token_hex(8)
    if isinstance(actions, dict):
        actions = {
            str(index): [
                row
                for anchor, row in actions.items()
                if any(line.startswith(anchor + " ") for line in page.splitlines())
            ]
            for index, page in enumerate(pages)
        }
    db.store_view(view_id, owner, pages, admin, actions or [])
    return view_id, pages


def keyboard(view_id: str, page: int, total: int,
             actions: Sequence[Sequence[tuple[str, str]]] = ()) -> InlineKeyboardMarkup | None:
    """Build navigation and action buttons for a page."""
    rows = [[InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in actions]
    if total > 1:
        navigation = []
        if page:
            navigation.append(InlineKeyboardButton(text="‹", callback_data=f"page:{view_id}:{page - 1}"))
        navigation.append(
            InlineKeyboardButton(text=f"{page + 1}/{total}", callback_data=f"page:{view_id}:{page}")
        )
        if page + 1 < total:
            navigation.append(InlineKeyboardButton(text="›", callback_data=f"page:{view_id}:{page + 1}"))
        rows.append(navigation)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


MODERATION_ACTIONS = ("extend:", "repair:", "approve:", "reject:", "configure:", "ptabs:", "ppage:")


def scope_keyboard(markup: InlineKeyboardMarkup | None, scope: str) -> InlineKeyboardMarkup | None:
    """Scope only numeric moderation callbacks, leaving paginated views unchanged."""
    if markup and scope:
        for row in markup.inline_keyboard:
            for button in row:
                if (button.callback_data or "").startswith(MODERATION_ACTIONS):
                    button.callback_data = f"{button.callback_data}:{scope}"
    return markup


def view_markup(db: Database, view_id: str, page: int = 0) -> InlineKeyboardMarkup | None:
    """Load a view keyboard while hiding obsolete moderation actions."""
    row = db.view(view_id)
    if row is None:
        return None
    actions = json.loads(row["actions"])
    if isinstance(actions, dict):
        actions = actions.get(str(page), [])
    pending = db.pending_sheet_ids()
    actions = [
        [
            (label, data)
            for label, data in buttons
            if not data.startswith(("approve:", "reject:", "configure:")) or int(data.split(":")[1]) in pending
        ]
        for buttons in actions
    ]
    markup = keyboard(view_id, page, len(json.loads(row["pages"])), [buttons for buttons in actions if buttons])
    return scope_keyboard(markup, db.moderation_scope())


async def send_view(message: Message, db: Database, lines: Sequence[str], *, admin: bool = False,
                    actions: list[list[tuple[str, str]]] | dict[str, list[tuple[str, str]]] | None = None) -> None:
    """Persist and send a paginated HTML message."""
    view_id, pages = create_view(db, message.from_user.id, lines, admin=admin, actions=actions)
    await message.answer(
        pages[0],
        parse_mode="HTML",
        reply_markup=view_markup(db, view_id),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
