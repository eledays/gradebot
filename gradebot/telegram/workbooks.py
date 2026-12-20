import json
import logging
import secrets
import sqlite3
from typing import cast

import aiohttp
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..db import DuplicateTitleError, ExtensionWorkbook, WorkbookDraft
from ..logging_setup import audit
from ..messages import messages
from ..presentation import paginate
from ..sheets import (
    SheetError,
    detect_layout,
    discover_sheets,
    fetch_sheet,
    grade_tabs,
    ignored_tab,
    sheet_url,
)
from ..structure import LEGACY_TITLE_SEPARATOR, TITLE_SEPARATOR
from ..xlsx import download_export
from . import automatic
from .context import BotContext, delete_step, delete_temporary
from .layout import parse_layout
from .setup_views import request_layout, show_columns
from .states import Dialog
from .tab_picker import proposal_picker, sheet_picker, tab_page_count
from .ui import menu


async def add(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the add interaction."""
    user_id = message.from_user.id
    direct = message.text == messages.render("menu.add") or message.text.split()[0].split("@")[0] == "/add"
    if direct and user_id != ctx.db.admin_id():
        await message.answer(messages.render("replies.add_1"))
        return
    if not ctx.registered(user_id) and user_id != ctx.db.admin_id():
        await message.answer(messages.render("replies.add_2"))
        return
    await state.clear()
    await state.update_data(direct=direct, header=1, columns=(1,))
    await state.set_state(Dialog.link)
    await message.answer(messages.render("replies.add_3"))


async def add_tab(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Ask for a sheet ID to add new tabs to its workbook."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.add_1"))
        return
    await state.clear()
    workbooks = ctx.db.extension_workbooks()
    if not workbooks:
        await message.answer(messages.render("replies.add_tab_empty"))
        return
    await state.set_state(Dialog.addtab_id)
    await ctx.show_workbook_id_prompt(message, workbooks, "replies.add_tab_prompt")


async def add_tab_id(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Load the workbook identified by its own ID."""
    if message.from_user.id != ctx.db.admin_id():
        await state.clear()
        await message.answer(messages.render("replies.add_1"))
        return
    try:
        workbook_id = int(message.text.strip())
        if not 0 < workbook_id < 2**63:
            raise ValueError
    except ValueError:
        await message.answer(messages.render("replies.add_tab_id_invalid"))
        return
    source = ctx.db.extension_source(workbook_id)
    if source is None:
        await message.answer(messages.render("replies.add_tab_id_missing"))
        return
    await begin_extension(ctx, message, state, source)


async def begin_extension(
    ctx: BotContext, message: Message, state: FSMContext, source: ExtensionWorkbook
) -> None:
    """Start discovering tabs of an existing approved workbook."""
    await state.clear()
    await state.update_data(title=source["title"], direct=True, extension_source=source["id"])
    busy = await message.answer(messages.render("replies.busy"))
    try:
        await begin_workbook(
            ctx, message, state, source["url"], existing_urls=set(source["existing_urls"]), busy=busy
        )
        busy = None
    except (SheetError, aiohttp.ClientError, UnicodeError, TimeoutError) as exc:
        await state.clear()
        await delete_temporary(busy)
        busy = None
        await message.answer(messages.render("replies.add_tab_failed", reason=str(exc)))
    finally:
        if busy is not None:
            await delete_temporary(busy)


async def extend_workbook(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Discover unregistered tabs in the selected approved workbook."""
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.add_1"), show_alert=True)
        return
    source = ctx.db.extension_source_for_sheet(int(callback.data.split(":")[1]))
    if source is None:
        await callback.answer(messages.render("replies.add_tab_missing"), show_alert=True)
        return
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    await begin_extension(ctx, callback.message, state, source)


async def layout(message: Message, state: FSMContext) -> None:
    # Optional advanced configuration; the normal flow only asks for title and link.
    """Handle the layout interaction."""
    if await state.get_state() != Dialog.title.state:
        await message.answer(messages.render("replies.layout_1"))
        return
    try:
        header, columns = parse_layout(message.text.partition(" ")[2].split("|"))
    except SheetError:
        await message.answer(messages.render("replies.layout_2"))
        return
    await state.update_data(header=header, columns=columns)
    await message.answer(messages.render("replies.layout_3"))


async def begin_workbook(
    ctx: BotContext,
    message: Message,
    state: FSMContext,
    url: str,
    *,
    existing_urls: set[str] | None = None,
    busy: Message | None = None,
) -> None:
    """Start guided workbook setup from a sheet URL."""
    all_tabs = await discover_sheets(ctx.monitor.session, url)
    tabs = [tab for tab in grade_tabs(all_tabs) if not existing_urls or sheet_url(tab["url"]) not in existing_urls]
    if not tabs:
        await state.clear()
        if busy is not None:
            await delete_temporary(busy)
        await message.answer(
            messages.render("replies.add_tab_none" if existing_urls is not None else "replies.add_no_tabs")
        )
        return
    data = await state.get_data()
    title = data.get("title", "")
    if existing_urls and len(existing_urls) == 1:
        old_tab = next((tab for tab in all_tabs if sheet_url(tab["url"]) in existing_urls), None)
        if old_tab:
            for separator in (TITLE_SEPARATOR, LEGACY_TITLE_SEPARATOR):
                if title.endswith(separator + old_tab["name"]):
                    title = title.removesuffix(separator + old_tab["name"])
                    break
    await state.update_data(
        title=title,
        tabs=tabs,
        all_tabs=all_tabs,
        selected=list(range(len(tabs))),
        setup_token=secrets.token_hex(8),
        tab_page=0,
        configured=[],
    )
    await state.set_state(Dialog.sheet_selection)
    if busy is not None:
        await delete_temporary(busy)
    data = await state.get_data()
    await ctx.with_selection_icon(
        message.bot,
        lambda icon: message.answer(
            messages.render("replies.begin_workbook_1"), reply_markup=sheet_picker(data, check_emoji_id=icon)
        ),
    )


async def configure_next(ctx: BotContext, message: Message, state: FSMContext) -> None:
    """Advance to the next selected workbook tab."""
    data = await state.get_data()
    remaining = [i for i in data["selected"] if i not in [c["index"] for c in data["configured"]]]
    if not remaining:
        await state.set_state(Dialog.workbook_confirm)
        lines = [messages.render("replies.setup_ready")]
        for item in data["configured"]:
            lines.append(
                messages.render(
                    "replies.setup_ready_sheet",
                    title=data["title"],
                    tab_name=item["tab_name"],
                    count=len(item["grade_columns"]),
                )
            )
        pages = paginate(lines)
        for page in pages[:-1]:
            await message.answer(page, parse_mode="HTML")
        await message.answer(
            pages[-1],
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=messages.render("actions.save"),
                            callback_data=f"worksave:{data['setup_token']}",
                        )
                    ]
                ]
            ),
        )
        return
    index = remaining[0]
    tab = data["tabs"][index]
    busy = await message.answer(messages.render("replies.busy"))
    try:
        snapshot = data.get("snapshot")
        if "snapshot" not in data and ctx.monitor.session is not None:
            # Extensions and approved proposals join the same download path on first selection.
            try:
                cache = ctx.monitor.workbook_cache
                async with cache.lock(tab["url"]):
                    cached = cache.get(tab["url"])
                    if cached and cached.tabs == data.get("all_tabs", data["tabs"]):
                        snapshot = cached.book
                    else:
                        async with cache.downloads:
                            snapshot = await download_export(ctx.monitor.session, tab["url"])
                        if data.get("all_tabs"):
                            cache.put(tab["url"], data["all_tabs"], snapshot)
            except (SheetError, aiohttp.ClientError, TimeoutError, UnicodeError):
                snapshot = None
            await state.update_data(snapshot=snapshot)
        rows = snapshot.sheets.get(tab["name"]) if snapshot else None
        if rows is None:
            rows = await fetch_sheet(ctx.monitor.session, tab["url"], raw=True)
        if not rows or len(rows) < 2:
            raise SheetError("На листе нет строк данных")
    except (SheetError, aiohttp.ClientError, UnicodeError, TimeoutError) as exc:
        await delete_temporary(busy)
        await message.answer(
            f"Не удалось прочитать лист «{tab['name']}»: {exc}\nОтправь «повторить» или «пропустить»"
        )
        await state.update_data(current_index=index)
        await state.set_state(Dialog.sheet_retry)
        return
    await delete_temporary(busy)
    await state.update_data(current_index=index, raw_rows=rows)
    try:
        suggestion = data["suggestions"][index] if data.get("suggestions") else None
        layout = suggestion or detect_layout(rows)
        await state.update_data(**layout)
        await state.set_state(Dialog.sheet_columns)
        await show_columns(ctx, message, state)
    except SheetError:
        await request_layout(message, state, automatic_failure=True)


async def review_uncertain(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Inspect only uncertain tabs while retaining all confidently configured ones."""
    data = await state.get_data()
    if (callback.from_user.id != ctx.db.admin_id() or not isinstance(callback.message, Message)
            or await state.get_state() != Dialog.workbook_confirm.state
            or callback.data.split(":")[1] != data.get("setup_token") or not data.get("review")):
        await callback.answer(messages.render("replies.save_workbook_2"))
        return
    await callback.answer()
    await state.update_data(selected=data["selected"] + data["review"], review=[],
                            setup_token=secrets.token_hex(8))
    await delete_step(callback.message)
    await configure_next(ctx, callback.message, state)


async def select_tabs(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Handle the select tabs interaction."""
    data = await state.get_data()
    action, token, value = callback.data.split(":")
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.select_tabs_1"), show_alert=True)
        return
    if await state.get_state() != Dialog.sheet_selection.state or token != data.get("setup_token"):
        await callback.answer(messages.render("replies.select_tabs_2"))
        return
    selected = set(data["selected"])
    if action == "tabpage":
        page = int(value)
        if not 0 <= page < tab_page_count(len(data["tabs"])):
            await callback.answer(messages.render("replies.select_tabs_3"))
            return
        await state.update_data(tab_page=page)
    elif value == "next":
        if not selected:
            await callback.answer(messages.render("replies.select_tabs_4"), show_alert=True)
            return
        await callback.answer()
        if isinstance(callback.message, Message):
            await delete_step(callback.message)
            await configure_next(ctx, callback.message, state)
        return
    elif value == "all":
        selected = set() if len(selected) == len(data["tabs"]) else set(range(len(data["tabs"])))
    else:
        index = int(value)
        if index >= len(data["tabs"]):
            await callback.answer(messages.render("replies.select_tabs_5"))
            return
        selected.symmetric_difference_update({index})
    # Only explicit deselections opt out of future automatic additions.
    excluded = set(data.get("excluded_urls", []))
    excluded.update(data["tabs"][i]["url"] for i in set(data["selected"]) - selected)
    excluded.difference_update(data["tabs"][i]["url"] for i in selected)
    await state.update_data(selected=sorted(selected), excluded_urls=sorted(excluded))
    await callback.answer()
    if isinstance(callback.message, Message):
        data = await state.get_data()
        await ctx.with_selection_icon(
            callback.bot,
            lambda icon: callback.message.edit_reply_markup(
                reply_markup=sheet_picker(data, data["tab_page"], check_emoji_id=icon)
            ),
        )


async def skip_current(ctx: BotContext, message: Message, state: FSMContext) -> None:
    """Skip the current workbook tab."""
    data = await state.get_data()
    await state.update_data(
        selected=[i for i in data["selected"] if i != data["current_index"]],
        excluded_urls=[*data.get("excluded_urls", []), data["tabs"][data["current_index"]]["url"]],
    )
    if not (await state.get_data())["selected"]:
        await state.clear()
        await message.answer(messages.render("replies.skip_current_1"))
        return
    await configure_next(ctx, message, state)


async def retry_sheet(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the retry sheet interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await state.clear()
        return
    if message.text.strip().casefold() == "пропустить":
        await skip_current(ctx, message, state)
    else:
        await configure_next(ctx, message, state)


async def repair_sheet(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Open the existing setup wizard on the quarantined version of one sheet."""
    _, raw_id, revision = callback.data.split(":")
    if callback.from_user.id != ctx.db.admin_id() or not isinstance(callback.message, Message):
        await callback.answer(messages.render("replies.add_1"), show_alert=True)
        return
    sheet_id = int(raw_id)
    pending = ctx.db.pending_repair(sheet_id)
    sheet = ctx.db.sheet(sheet_id, "approved")
    if not sheet or ignored_tab(sheet["tab_name"]) or not pending or pending["revision"] != revision:
        await callback.answer(messages.render("structure.stale"), show_alert=True)
        return
    rows = json.loads(pending["rows"])
    if len(rows) < 2:
        await callback.answer(messages.render("structure.empty"), show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await state.update_data(
        repair_id=sheet_id, repair_revision=revision, title=sheet["title"],
        tabs=[{"name": sheet["tab_name"] or sheet["title"], "url": sheet["url"]}],
        selected=[0], configured=[], current_index=0, setup_token=secrets.token_hex(8),
        raw_rows=rows, header=sheet["header_row"], columns=tuple(json.loads(sheet["name_columns"])),
    )
    try:
        layout = detect_layout(rows)
    except SheetError:
        await request_layout(callback.message, state, automatic_failure=True)
        return
    await state.update_data(**layout)
    await state.set_state(Dialog.sheet_columns)
    await show_columns(ctx, callback.message, state)


async def save_workbook(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Handle the save workbook interaction."""
    data = await state.get_data()
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.save_workbook_1"), show_alert=True)
        return
    term = ctx.db.moderation_scope()
    if await state.get_state() != Dialog.workbook_confirm.state or callback.data.split(":")[1] != data.get(
        "setup_token"
    ):
        await callback.answer(messages.render("replies.save_workbook_2"))
        return
    try:
        async with ctx.monitor.lock:
            if callback.from_user.id != ctx.db.admin_id() or term != ctx.db.moderation_scope():
                await callback.answer(messages.render("replies.stale_action"), show_alert=True)
                return
            if data.get("repair_id"):
                ctx.db.confirm_repair(data["repair_id"], data["repair_revision"], data["configured"][0])
            else:
                ctx.db.save_workbook(cast(WorkbookDraft, data), callback.from_user.id)
    except (DuplicateTitleError, sqlite3.IntegrityError, SheetError) as exc:
        if data.get("repair_id"):
            await state.clear()
            await callback.answer(messages.render("structure.stale"), show_alert=True)
            return
        await callback.answer(messages.render("replies.save_workbook_3"), show_alert=True)
        if isinstance(callback.message, Message):
            await callback.message.answer(
                f"Название или ссылка уже добавлены, либо предложение обработано: {exc}\n"
                "Ничего не сохранено. /cancel — отменить и начать заново"
            )
        return
    await state.clear()
    await callback.answer(messages.render("replies.save_workbook_4"))
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
        text = (messages.render("structure.saved") if data.get("repair_id")
                else f"Добавлено листов: {len(data['configured'])}")
        await callback.message.answer(text, reply_markup=menu(True))
    await ctx.monitor.deliver()


async def configure_proposal(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Handle the configure proposal interaction."""
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.configure_proposal_1"), show_alert=True)
        return
    row = ctx.db.sheet(int(callback.data.split(":")[1]), "pending")
    if row is None:
        await callback.answer(messages.render("replies.configure_proposal_2"))
        return
    await callback.answer()
    if isinstance(callback.message, Message):
        await state.clear()
        await state.update_data(
            title=row["title"], url=row["url"], direct=True, proposal_id=row["id"], proposer=row["proposer"]
        )
        try:
            selection = json.loads(row["parser_options"])
            if "tabs" in selection:
                selection["selected"] = [i for i in selection["selected"]
                                         if not ignored_tab(selection["tabs"][i]["name"])]
                if not selection["selected"]:
                    await callback.message.answer(messages.render("replies.configure_proposal_3"))
                    return
                await state.update_data(
                    tabs=selection["tabs"],
                    selected=selection["selected"],
                    configured=[],
                    setup_token=secrets.token_hex(8),
                    tab_page=0,
                )
                await delete_step(callback.message)
                await configure_next(ctx, callback.message, state)
            else:
                await delete_step(callback.message)
                await begin_workbook(ctx, callback.message, state, row["url"])
        except (SheetError, aiohttp.ClientError, UnicodeError, TimeoutError) as exc:
            await callback.message.answer(f"Не удалось найти листы: {exc}. Нажми «Настроить» ещё раз")


async def save_title(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Validate the title and discover sheets for the submitted link."""
    title = message.text.strip()
    if not title or len(title) > 200 or "\n" in title:
        await message.answer(messages.render("replies.save_title_1"))
        return
    if ctx.db.title_exists(title):
        await message.answer(messages.render("replies.save_title_2"))
        return
    await state.update_data(title=title)
    data = await state.get_data()
    direct = data["direct"]
    if direct and message.from_user.id != ctx.db.admin_id():
        await state.clear()
        await message.answer(messages.render("replies.save_link_1"))
        return
    if direct and data.get("snapshot"):
        await automatic.preview(message, ctx, state, title)
        return
    busy = await message.answer(messages.render("replies.busy"))
    try:
        if direct:
            await begin_workbook(ctx, message, state, data["url"], busy=busy)
            busy = None
            return
        tabs = grade_tabs(await discover_sheets(ctx.monitor.session, data["url"]))
        if not tabs:
            await state.clear()
            await message.answer(messages.render("replies.no_grade_tabs"))
            return
        if not ctx.db.authorized(message.from_user.id):
            await state.clear()
            await delete_temporary(busy)
            busy = None
            await message.answer(messages.render("replies.save_link_3"))
            return
        if ctx.db.admin_id() is None:
            await state.clear()
            await delete_temporary(busy)
            busy = None
            await message.answer(messages.render("groups.unavailable"))
            return
        proposal_id = ctx.db.add_sheet(
            title,
            data["url"],
            data["header"],
            data["columns"],
            message.from_user.id,
            "pending",
            notify=False,
        )
        selection = {"tabs": tabs, "selected": list(range(len(tabs))), "page": 0}
        markup = proposal_picker(proposal_id, selection)
        actions = [[(button.text, button.callback_data) for button in row] for row in markup.inline_keyboard]
        ctx.db.save_proposal_selection(
            proposal_id, selection, ctx.db.admin_id(), title, data["url"], message.from_user.id, actions
        )
    except (SheetError, aiohttp.ClientError, UnicodeError, TimeoutError) as exc:
        audit("sheet_input_failed", level=logging.WARNING, error=exc)
        await delete_temporary(busy)
        busy = None
        await message.answer(messages.render("replies.add_tab_failed", reason=str(exc)))
        return
    except DuplicateTitleError:
        await delete_temporary(busy)
        busy = None
        await message.answer(messages.render("replies.save_title_2"))
        return
    except sqlite3.IntegrityError:
        await delete_temporary(busy)
        busy = None
        await message.answer(messages.render("replies.save_link_5"))
        return
    finally:
        if busy is not None:
            await delete_temporary(busy)
    await state.clear()
    await message.answer(messages.render("replies.save_link_7"))
    await ctx.monitor.deliver()


async def save_link(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Keep proposals manual and use automatic setup for direct imports."""
    if (await state.get_data()).get("direct") and ctx.monitor.session is not None:
        await automatic.start_import(message, ctx, state)
        return
    try:
        url = sheet_url(message.text.strip())
    except SheetError as exc:
        await message.answer(messages.render("replies.link_invalid", reason=str(exc)))
        return
    await state.update_data(url=url)
    await state.set_state(Dialog.title)
    await message.answer(messages.render("replies.save_link_valid"))
