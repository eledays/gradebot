"""Suggest active workbooks without sharing another group's settings."""

import asyncio
import hashlib
import re
import sqlite3

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..db import DuplicateTitleError
from ..messages import messages
from ..sheets import SheetError, grade_tabs, tokens, valid_name
from ..workbook_cache import Snapshot
from .automatic import import_url, prepare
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
    for url, book in candidates(ctx).items():
        if book is not books.get(url) or not hits[url]:
            continue
        label = " ".join(book.book.title.split()) or messages.render("onboarding.untitled")
        buttons.append([InlineKeyboardButton(
            text=messages.render("onboarding.connect", title=label[:55]),
            callback_data=button_id(ctx, group, url),
        )])
    if buttons:
        await message.answer(messages.render("onboarding.found", group=group), parse_mode="HTML",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


async def choose(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Connect exactly one eligible workbook and ask for help only when needed."""
    user = callback.from_user.id
    if not ctx.groups or user != ctx.db.admin_id() or not isinstance(callback.message, Message):
        await callback.answer(messages.render("onboarding.expired"), show_alert=True)
        return
    if await state.get_state():
        await callback.answer(messages.render("onboarding.busy"), show_alert=True)
        return
    group = ctx.groups.label(ctx.db)
    name = ctx.db.member_name(user)
    books = candidates(ctx)
    url = next((u for u in books if button_id(ctx, group, u) == callback.data), None)
    if not url or not name:
        await callback.answer(messages.render("onboarding.expired"), show_alert=True)
        return
    await callback.answer()
    snapshot = books[url]
    del books
    book = snapshot.book
    names = [row["name"] for row in ctx.db.member_rows()]
    title = " ".join(book.title.split())[:200] or messages.render("onboarding.untitled")
    if not await asyncio.to_thread(match, snapshot, group, name):
        await callback.message.answer(messages.render("onboarding.expired"))
        return
    _, draft = await asyncio.to_thread(prepare, book, grade_tabs(snapshot.tabs), title, names)
    draft.update(url=url + "/edit", all_tabs=snapshot.tabs)
    async with ctx.monitor.lock:
        if (user != ctx.db.admin_id() or group != ctx.groups.label(ctx.db)
                or name != ctx.db.member_name(user) or callback.data != button_id(ctx, group, url)
                or candidates(ctx).get(url) is not snapshot
                or names != [row["name"] for row in ctx.db.member_rows()]):
            await callback.message.answer(messages.render("onboarding.expired"))
            return
        saved = False
        if draft["configured"]:
            try:
                ctx.db.save_workbook(draft, user, quick=True)
                saved = True
            except (DuplicateTitleError, sqlite3.IntegrityError, SheetError):
                # The normal dialog can resolve name conflicts and ambiguous layouts.
                pass
    if not saved:
        await import_url(callback.message, ctx, state, url + "/edit", user)
        return
    await ctx.monitor.deliver()
    markup = callback.message.reply_markup
    if markup:
        available = {button_id(ctx, group, u) for u in candidates(ctx)}
        remaining = [[b for b in row if b.callback_data in available] for row in markup.inline_keyboard]
        rows = [row for row in remaining if row]
        await callback.message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
