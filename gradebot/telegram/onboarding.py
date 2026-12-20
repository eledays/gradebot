"""Suggest active workbooks without sharing another group's settings."""

import asyncio
import hashlib
import re

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..messages import messages
from ..sheets import grade_tabs, tokens, valid_name
from ..workbook_cache import Snapshot
from .automatic import import_url
from .context import BotContext


def candidates(ctx: BotContext) -> dict[str, Snapshot]:
    """Restrict the shared cache to fresh files still approved elsewhere."""
    if not ctx.groups or not ctx.monitor:
        return {}
    sources = set()
    for db in ctx.groups.stores.values():
        if db is not ctx.db:
            sources.update(db.workbook_urls(approved_only=True))
    cache = ctx.monitor.workbook_cache
    return {url: snap for url in sorted(sources - ctx.db.workbook_urls())
            if (snap := cache.get(url + "/edit")) is not None}


def match(snapshot: Snapshot, group: str, name: str) -> str:
    """Match complete group identifiers or exact full names, including split cells."""
    parts = re.findall(r"[^\W\d_]+|\d+", group)
    if not parts:
        return ""
    pattern = re.compile(r"(?<![^\W_])" + r"[\s-]*".join(
        re.escape(part) for part in parts
    ) + r"(?![^\W_])", re.I)
    tabs = grade_tabs(snapshot.tabs)
    if pattern.search(snapshot.book.title) or any(pattern.search(tab["name"]) for tab in tabs):
        return "group"
    # A numeric grade or a short initial is insufficient evidence of a group.
    search_cells = len("".join(parts)) >= 3 and not group.isdecimal()
    wanted = tokens(name)
    sizes = (1, sum(wanted.values()))
    found = False
    for tab in tabs:
        for row in snapshot.book.sheets[tab["name"]]:
            for i, cell in enumerate(row):
                if search_cells and pattern.search(cell):
                    return "group"
                if found or not cell or len(cell) > 150 or not cell.strip()[:1].isalpha():
                    continue
                for size in sizes:
                    value = " ".join(row[i:i + size])
                    if valid_name(value) and tokens(value) == wanted:
                        found = True
                        break
    return "name" if found else ""


def button_id(ctx: BotContext, group: str, url: str) -> str:
    """Keep URLs out of callbacks and bind the selection to this leadership term."""
    key = f"{ctx.db.moderation_scope()}:{group}:{url}"
    return "suggest:" + hashlib.sha256(key.encode()).hexdigest()[:24]


async def welcome_leader(message: Message, ctx: BotContext) -> None:
    """Send a quick start and recheck access after the potentially long scan."""
    user = message.from_user.id
    name = ctx.db.member_name(user)
    if not name or user != ctx.db.admin_id():
        return
    await message.answer(messages.render("onboarding.guide"), parse_mode="HTML")
    books = candidates(ctx)
    if not books or not ctx.groups:
        return
    group = ctx.groups.label(ctx.db)
    hits = await asyncio.to_thread(lambda: {url: match(book, group, name) for url, book in books.items()})
    if user != ctx.db.admin_id() or name != ctx.db.member_name(user) or ctx.groups.label(ctx.db) != group:
        return
    buttons = []
    by_name = False
    for url, book in candidates(ctx).items():
        if book is not books.get(url):
            continue
        if hits[url] == "group":
            label = " ".join(book.book.title.split()) or messages.render("onboarding.untitled")
            buttons.append([InlineKeyboardButton(text=label[:60], callback_data=button_id(ctx, group, url))])
        elif hits[url] == "name":
            # A self-reported name alone cannot authorize disclosure of another group's file.
            by_name = True
    lines = []
    if buttons:
        lines.append(messages.render("onboarding.found", group=group))
    if by_name:
        lines.append(messages.render("onboarding.by_name"))
    if lines:
        await message.answer("\n\n".join(lines), parse_mode="HTML",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)


async def choose(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Revalidate the current cached revision before entering the standard preview."""
    user = callback.from_user.id
    if ctx.groups and user == ctx.db.admin_id() and isinstance(callback.message, Message):
        group = ctx.groups.label(ctx.db)
        for url, book in candidates(ctx).items():
            if button_id(ctx, group, url) != callback.data:
                continue
            name = ctx.db.member_name(user)
            if not name or await asyncio.to_thread(match, book, group, name) != "group":
                break
            if await state.get_state():
                await callback.answer(messages.render("onboarding.busy"), show_alert=True)
                return
            await callback.answer()
            if (user == ctx.db.admin_id() and group == ctx.groups.label(ctx.db)
                    and callback.data == button_id(ctx, group, url) and candidates(ctx).get(url) is book):
                await import_url(callback.message, ctx, state, url + "/edit", user)
            else:
                await callback.message.answer(messages.render("onboarding.expired"))
            return
    await callback.answer(messages.render("onboarding.expired"), show_alert=True)
