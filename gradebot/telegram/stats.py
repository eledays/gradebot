"""Live statistics and registered members for global administrators."""

import time
from collections import Counter
from html import unescape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..db import Database
from ..groups import Groups
from ..messages import messages
from ..presentation import paginate

GROUPS_PER_PAGE = 8


def counts(db: Database, now: float, interval: int) -> dict[str, int]:
    """Combine registrations, resources and refresh and delivery metrics."""
    health = dict(db.health(now, interval))
    del health["latest"]
    return {**dict(db.group_stats(now)), **health}


def navigation(group: int, page: int, total: int) -> list[InlineKeyboardButton]:
    """Link to adjacent pages using only group and page IDs."""
    return [
        InlineKeyboardButton(text=label, callback_data=f"stats:{group}:{index}")
        for label, index in (("‹", page - 1), ("›", page + 1))
        if 0 <= index < total
    ]


def overview(groups: Groups, interval: int, page: int) -> tuple[str, InlineKeyboardMarkup | None]:
    """Show totals across the bot and a page of links to group rosters."""
    now = time.time()
    directory = groups.root.directory_rows()
    total_pages = max(1, (len(directory) + GROUPS_PER_PAGE - 1) // GROUPS_PER_PAGE)
    page = min(page, total_pages - 1)
    start = page * GROUPS_PER_PAGE
    visible = directory[start : start + GROUPS_PER_PAGE]
    per_group = {row["id"]: counts(groups.stores[row["id"]], now, interval) for row in directory}
    total: Counter[str] = Counter()
    for metrics in per_group.values():
        total.update(metrics)
    buttons = [
        [
            InlineKeyboardButton(
                text=unescape(
                    messages.render(
                        "stats.group_button", name=row["name"], count=per_group[row["id"]]["members"]
                    )
                ),
                callback_data=f"stats:{row['id']}:0",
            )
        ]
        for row in visible
    ]
    if turns := navigation(0, page, total_pages):
        buttons.append(turns)
    lines = [
        messages.render("stats.title", groups=len(directory), admins=len(groups.root.global_ids())),
        messages.render("stats.metrics", **total),
        messages.render("stats.choose", page=page + 1, pages=total_pages),
    ]
    return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None


def group_page(
    groups: Groups, interval: int, group: int, page: int
) -> tuple[str, InlineKeyboardMarkup]:
    """Show group metrics and one page of registered members."""
    db = groups.stores[group]
    metrics = counts(db, time.time(), interval)
    # Legacy profiles can exceed the current registration limits.
    lines = [
        messages.render(
            "groups.user",
            user=row["telegram_id"],
            name=row["name"][:150],
            username=f"@{row['username'][:32]}" if row["username"] else "—",
        ).rstrip()
        for row in db.member_rows()
    ]
    pages = paginate(lines or [messages.render("replies.members_empty")], limit=2800)
    page = min(page, len(pages) - 1)
    buttons = [[InlineKeyboardButton(text=messages.render("stats.back"), callback_data="stats:0:0")]]
    if turns := navigation(group, page, len(pages)):
        buttons.insert(0, turns)
    body = "\n\n".join(
        (
            messages.render("stats.group_title", name=groups.label(db), group=group),
            messages.render("stats.metrics", **metrics),
            messages.render("stats.roster", page=page + 1, pages=len(pages)),
            pages[page],
        )
    )
    return body, InlineKeyboardMarkup(inline_keyboard=buttons)
