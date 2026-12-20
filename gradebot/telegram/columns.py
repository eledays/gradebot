import json
from typing import Any, cast

from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    Message,
)

from ..columns import PAGE_SIZE, ColumnPickerData, column_picker
from ..messages import messages
from ..sheets import (
    Sheet,
    SheetError,
    ignored_tab,
)
from ..structure import header_signature
from .context import BotContext, delete_step
from .setup_views import open_column_picker, show_columns
from .states import Dialog
from .ui import menu


async def columns_command(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the columns command interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.columns_command_1"))
        return
    await state.clear()
    rows = ctx.db.approved_sheets_with_cache_time()
    if not rows:
        await message.answer(messages.render("replies.columns_command_2"))
        return
    await state.set_state(Dialog.columns_id)
    await ctx.show_sheet_id_prompt(message, "replies.columns_command_3", rows)


async def columns_id(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the columns id interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await state.clear()
        await message.answer(messages.render("replies.columns_id_1"))
        return
    try:
        sheet_id = int(message.text.strip())
        if not 0 < sheet_id < 2**63:
            raise ValueError
    except ValueError:
        await message.answer(messages.render("replies.columns_id_2"))
        return
    await open_saved_columns(ctx, message, state, sheet_id)


async def edit_columns(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Handle the edit columns interaction."""
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.edit_columns_1"), show_alert=True)
        return
    await callback.answer()
    if isinstance(callback.message, Message):
        await open_saved_columns(ctx, callback.message, state, int(callback.data.split(":")[1]))


async def open_saved_columns(ctx: BotContext, message: Message, state: FSMContext, sheet_id: int) -> None:
    """Load cached column choices for an approved sheet."""
    sheet = ctx.db.sheet(sheet_id, "approved")
    if sheet is None or ignored_tab(sheet["tab_name"]):
        await message.answer(messages.render("replies.open_saved_columns_1"))
        return
    cached = ctx.db.cached_rows(sheet_id)
    if cached is None:
        await message.answer(messages.render("replies.open_saved_columns_2"))
        return
    options = json.loads(sheet["parser_options"])
    raw_rows = json.loads(cached)
    try:
        parsed = Sheet(raw_rows, sheet["header_row"], tuple(json.loads(sheet["name_columns"])), **options)
        all_columns = Sheet(
            raw_rows,
            sheet["header_row"],
            parsed.name_columns,
            options.get("header_start") or sheet["header_row"],
        )
    except SheetError as exc:
        await message.answer(str(exc))
        return
    await state.clear()
    await state.set_state(Dialog.edit_columns)
    await state.update_data(
        edit_sheet_id=sheet_id,
        edit_options=sheet["parser_options"],
        edit_signature=header_signature(raw_rows, sheet["header_row"], options.get("header_start")),
    )
    await open_column_picker(ctx, message, state, all_columns.labels, parsed.labels, sheet["title"])


async def select_column(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Handle the select column interaction."""
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.select_column_1"), show_alert=True)
        return
    term = ctx.db.moderation_scope()
    _, token, action = callback.data.split(":")
    data = await state.get_data()
    if token != data.get("column_token") or await state.get_state() not in {
        Dialog.sheet_columns.state,
        Dialog.edit_columns.state,
    }:
        await callback.answer(messages.render("replies.select_column_2"))
        return
    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    selected = set(data["column_selected"])
    labels = {int(i): label for i, label in data["column_labels"].items()}
    if action in {"done", "cancel"}:
        if action == "done":
            try:
                if data.get("edit_sheet_id"):
                    async with ctx.monitor.lock:
                        if callback.from_user.id != ctx.db.admin_id() or term != ctx.db.moderation_scope():
                            await callback.answer(messages.render("replies.stale_action"), show_alert=True)
                            return
                        ctx.db.update_grade_columns(
                            data["edit_sheet_id"],
                            selected,
                            expected_options=data["edit_options"],
                            expected_signature=data["edit_signature"],
                        )
                else:
                    await state.update_data(grade_columns=sorted(selected))
            except SheetError as exc:
                await callback.answer(str(exc)[:180], show_alert=True)
                return
        await callback.answer(messages.render("actions.saved") if action == "done" else messages.render("actions.cancelled"))
        await delete_step(callback.message)
        if data.get("edit_sheet_id"):
            await state.clear()
            await callback.message.answer(
                f"Столбцы «{data['column_title']}» сохранены. Отслеживается: {len(selected)}"
                if action == "done"
                else "Изменения отменены",
                reply_markup=menu(True),
            )
        else:
            await state.update_data(column_token=None)
            await show_columns(ctx, callback.message, state)
        return
    if action == "all":
        selected = set(labels)
    elif action.startswith("page"):
        page = int(action[4:])
        if page * PAGE_SIZE >= len(labels):
            await callback.answer(messages.render("replies.select_column_3"))
            return
        await state.update_data(column_page=page)
    else:
        index = int(action)
        if index not in labels:
            await callback.answer(messages.render("replies.select_column_4"))
            return
        selected.symmetric_difference_update({index})
        if not selected:
            await callback.answer(messages.render("replies.select_column_5"), show_alert=True)
            return
    await state.update_data(column_selected=sorted(selected))
    await callback.answer()
    data = cast(ColumnPickerData, await state.get_data())

    async def edit(icon: str | None) -> Any:
        text, markup = column_picker(data, check_emoji_id=icon)
        return await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)

    try:
        await ctx.with_selection_icon(callback.bot, edit)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise
