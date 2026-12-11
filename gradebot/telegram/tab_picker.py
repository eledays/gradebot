"""Tab selection keyboards for workbook setup and moderation."""

from typing import Any

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..messages import messages
from ..selection import selection_button

TABS_PER_PAGE = 15


def tab_page_count(count: int) -> int:
    """Return the number of pages used by both tab selection flows."""
    return (count + TABS_PER_PAGE - 1) // TABS_PER_PAGE


def _keyboard(
    data: dict[str, Any],
    page: int,
    select: str,
    navigate: str,
    actions: list[InlineKeyboardButton],
    icon: str | None,
) -> InlineKeyboardMarkup:
    """Render tab choices and pagination using the calling flow's callback prefixes."""
    tabs = data["tabs"]
    selected = set(data["selected"])
    start = page * TABS_PER_PAGE
    rows = [
        [selection_button(tab["name"][:50], f"{select}:{index}", index in selected, check_emoji_id=icon)]
        for index, tab in enumerate(tabs[start : start + TABS_PER_PAGE], start)
    ]
    pages = tab_page_count(len(tabs))
    if pages > 1:
        rows.append(
            [
                InlineKeyboardButton(text=str(i + 1), callback_data=f"{navigate}:{i}")
                for i in range(max(0, page - 2), min(pages, page + 3))
            ]
        )
    toggle = "actions.clear_selection" if len(selected) == len(tabs) else "actions.select_all"
    rows.append([InlineKeyboardButton(text=messages.render(toggle), callback_data=f"{select}:all")])
    rows.append(actions)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sheet_picker(
    data: dict[str, Any], page: int = 0, *, check_emoji_id: str | None = None
) -> InlineKeyboardMarkup:
    """Show the current workbook draft and its next step."""
    token = data["setup_token"]
    actions = [
        InlineKeyboardButton(text=messages.render("replies.setup_next"), callback_data=f"tabs:{token}:next")
    ]
    return _keyboard(data, page, f"tabs:{token}", f"tabpage:{token}", actions, check_emoji_id)


def proposal_picker(
    identifier: int, data: dict[str, Any], page: int = 0, *, check_emoji_id: str | None = None
) -> InlineKeyboardMarkup:
    """Show a saved proposal with the administrator's moderation actions."""
    actions = [
        InlineKeyboardButton(
            text=messages.render("replies.setup_next"), callback_data=f"configure:{identifier}"
        ),
        InlineKeyboardButton(text=messages.render("actions.reject"), callback_data=f"reject:{identifier}"),
    ]
    return _keyboard(data, page, f"ptabs:{identifier}", f"ppage:{identifier}", actions, check_emoji_id)
