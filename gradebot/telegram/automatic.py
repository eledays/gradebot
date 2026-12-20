"""Leader-only workbook preview. Nothing is persisted until worksave."""

import asyncio
import secrets

import aiohttp
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..autosetup import Roster, Suggestion
from ..db import WorkbookDraft
from ..messages import messages
from ..presentation import paginate
from ..sheets import SheetAccessError, SheetError, discover_sheets, grade_tabs, ignored_tab, sheet_url
from ..structure import TITLE_SEPARATOR, workbook_url
from ..xlsx import Export, download_export
from .context import BotContext, delete_step, delete_temporary
from .states import Dialog
from .tab_picker import sheet_picker


def form_summary(tabs: list[dict[str, str]]) -> list[str]:
    """Group ignored forms at the end without repeating the reason on each line."""
    forms = [messages.render("automatic.ignored", tab=tab["name"]) for tab in tabs if ignored_tab(tab["name"])]
    return [messages.render("automatic.forms", count=len(forms)), *forms] if forms else []


async def start_import(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Accept a bare link only from the current group leader."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.add_1"))
        return
    try:
        url = sheet_url(message.text.strip())
    except SheetError as exc:
        await message.answer(messages.render("replies.link_invalid", reason=str(exc)), parse_mode="HTML")
        return
    await import_url(message, ctx, state, url, message.from_user.id)


async def import_url(message: Message, ctx: BotContext, state: FSMContext, url: str, user: int) -> None:
    """Share the normal import flow with leader-only recommendation buttons."""
    if user != ctx.db.admin_id():
        return
    await state.clear()
    if any(workbook_url(w["url"]) == workbook_url(url) for w in ctx.db.extension_workbooks()):
        await message.answer(messages.render("automatic.existing"))
        return
    await state.update_data(url=url, direct=True, header=1, columns=(1,))
    busy = await message.answer(messages.render("replies.busy"))
    all_tabs = None
    try:
        session = ctx.monitor.session
        cache = ctx.monitor.workbook_cache
        async with cache.lock(url):
            cached = cache.get(url)
            if cached:
                all_tabs, book = cached.tabs, cached.book
            else:
                all_tabs = await discover_sheets(session, url)
                if not grade_tabs(all_tabs):
                    await state.clear()
                    lines = [messages.render("automatic.only_forms", total=len(all_tabs))]
                    lines.extend(form_summary(all_tabs))
                    for page in paginate(lines):
                        await message.answer(page, parse_mode="HTML")
                    return
                async with cache.downloads:
                    book = await download_export(session, url)
                cache.put(url, all_tabs, book)
    except SheetAccessError:
        await state.set_state(Dialog.link)
        await message.answer(messages.render("automatic.access"))
        return
    except (aiohttp.ClientError, TimeoutError):
        await state.set_state(Dialog.link)
        await message.answer(messages.render("automatic.network"))
        return
    except (SheetError, UnicodeError):
        if all_tabs is None:
            await state.set_state(Dialog.link)
            await message.answer(messages.render("automatic.discovery"))
            return
        await state.update_data(snapshot=None)
        await state.set_state(Dialog.title)
        await message.answer(messages.render("automatic.fallback"))
        return
    finally:
        await delete_temporary(busy)
    if user != ctx.db.admin_id():
        await state.clear()
        return
    await state.update_data(tabs=grade_tabs(all_tabs), all_tabs=all_tabs, snapshot=book)
    title = book.title.strip()
    if not title or len(title) > 200 or "\n" in title or ctx.db.title_exists(title):
        await state.set_state(Dialog.title)
        await message.answer(messages.render("automatic.title"))
        return
    await preview(message, ctx, state, title)


def prepare(book: Export, tabs: list[dict[str, str]], title: str,
            names: list[str]) -> tuple[list[Suggestion], WorkbookDraft]:
    """Build identical group-local selections for previews and one-click imports."""
    roster = Roster(names)
    suggestions = [roster.suggest(book.sheets.get(tab["name"], [])) for tab in tabs]
    configured = []
    waiting, excluded = [], []
    for index, (tab, suggestion) in enumerate(zip(tabs, suggestions, strict=True)):
        name = tab["name"]
        if suggestion.layout:
            configured.append(dict(
                index=index, tab_name=name, url=tab["url"], rows=book.sheets[name],
                title=title if len(tabs) == 1 else title + TITLE_SEPARATOR + name,
                **suggestion.layout,
            ))
            excluded.append(tab["url"])
        elif name in book.sheets:
            waiting.append(tab["url"])
    return suggestions, dict(title=title, tabs=tabs, configured=configured,
                             waiting_urls=waiting, excluded_urls=excluded)


async def preview(message: Message, ctx: BotContext, state: FSMContext, title: str) -> None:
    """Build a fresh, group-specific draft, keeping unknown tabs opt-in."""
    data = await state.get_data()
    book: Export = data["snapshot"]
    tabs = data["tabs"]
    names = [row["name"] for row in ctx.db.member_rows()]
    suggestions, draft = await asyncio.to_thread(prepare, book, tabs, title, names)
    configured = draft["configured"]
    # Group only the displayed rows. Selection callbacks still use the original eligible indices.
    matches = {s.matches for s in suggestions if s.layout}
    ready, skipped, review = [], [], []
    for index, (tab, suggestion) in enumerate(zip(tabs, suggestions, strict=True)):
        name = tab["name"]
        if suggestion.layout:
            line = messages.render("automatic.compact", tab=name, count=len(suggestion.layout["grade_columns"]))
            if suggestion.excluded:
                line += messages.render("automatic.excluded", count=suggestion.excluded)
            if len(matches) > 1:
                line += messages.render("automatic.matches", matches=suggestion.matches, members=len(names))
            ready.append(line)
        elif not names or suggestion.review or name not in book.sheets:
            review.append(index)
        else:
            skipped.append(messages.render("automatic.skip", tab=name))
    token = secrets.token_hex(8)
    await state.update_data(**draft, selected=[item["index"] for item in configured],
                            setup_token=token, tab_page=0, review=review,
                            suggestions=[s.layout for s in suggestions])
    lines = [messages.render("automatic.summary", title=title, count=len(ready), total=len(data["all_tabs"]))]
    if len(matches) == 1:
        lines.append(messages.render("automatic.common", matches=next(iter(matches)), members=len(names)))
    if ready:
        lines.extend([messages.render("automatic.columns"), *ready])
    if review:
        lines.append(messages.render("automatic.review_heading", count=len(review)))
        lines.extend(messages.render("automatic.check", tab=tabs[i]["name"]) for i in review)
    if skipped:
        lines.extend([messages.render("automatic.skip_heading", count=len(skipped)), *skipped])
    lines.extend(form_summary(data["all_tabs"]))
    if not configured:
        await choose(message, state, "automatic.none" if names else "automatic.empty", lines)
        return
    await state.set_state(Dialog.workbook_confirm)
    if review:
        lines.append(messages.render("automatic.help"))
    buttons = [[InlineKeyboardButton(text=messages.render(key), callback_data=f"{action}:{token}")]
               for key, action in [("actions.save", "worksave"), ("automatic.edit", "autoedit"),
                                   ("automatic.rename", "autorename"), ("automatic.cancel", "autocancel")]]
    if review:
        buttons.insert(0, [InlineKeyboardButton(text=messages.render("automatic.review"),
                                                callback_data=f"autoreview:{token}")])
    pages = paginate(lines)
    for page in pages[:-1]:
        await message.answer(page, parse_mode="HTML")
    await message.answer(pages[-1], parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


async def choose(message: Message, state: FSMContext, prompt: str, lines: list[str] | None = None) -> None:
    """Keep proposed selections but validate every manually selected tab again."""
    data = await state.update_data(configured=[], setup_token=secrets.token_hex(8))
    await state.set_state(Dialog.sheet_selection)
    pages = paginate([*(lines or []), messages.render(prompt)])
    for page in pages[:-1]:
        await message.answer(page, parse_mode="HTML")
    await message.answer(pages[-1], parse_mode="HTML", reply_markup=sheet_picker(data))


async def change(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Reject expired buttons and invalidate the previous save action."""
    action, token = callback.data.split(":")
    data = await state.get_data()
    if (callback.from_user.id != ctx.db.admin_id() or not isinstance(callback.message, Message)
            or await state.get_state() != Dialog.workbook_confirm.state
            or token != data.get("setup_token") or not data.get("snapshot")):
        await callback.answer(messages.render("replies.save_workbook_2"))
        return
    await callback.answer()
    await delete_step(callback.message)
    if action == "autoedit":
        await choose(callback.message, state, "replies.begin_workbook_1")
    elif action == "autorename":
        await state.set_state(Dialog.title)
        await callback.message.answer(messages.render("replies.save_link_valid"))
    else:
        await state.clear()
        await callback.message.answer(messages.render("automatic.cancelled"))
