import secrets

from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    Message,
)

from ..logging_setup import audit
from ..messages import messages
from . import members
from .context import BotContext
from .states import Dialog
from .ui import confirmation, menu


async def remove(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the remove interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.remove_1"))
        return
    await state.clear()
    rows = ctx.db.sheets_by_status("approved")
    if not rows:
        await message.answer(messages.render("replies.columns_command_2"))
        return
    await state.set_state(Dialog.remove)
    await ctx.show_sheet_id_prompt(message, "replies.remove_prompt", rows)


async def remove_table(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Ask for the ID of a workbook to remove with all its sheets."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.remove_1"))
        return
    await state.clear()
    workbooks = ctx.db.workbooks_for_removal()
    if not workbooks:
        await message.answer(messages.render("replies.remove_table_empty"))
        return
    await state.set_state(Dialog.remove_table_id)
    await ctx.show_workbook_id_prompt(message, workbooks, "replies.remove_table_prompt")


async def confirm(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Apply a token-scoped deletion or member block."""
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.confirm_1"), show_alert=True)
        return
    term = ctx.db.moderation_scope()
    action, token = callback.data.split(":")
    data = await state.get_data()
    states = {
        "remove": Dialog.remove_confirm.state,
        "remove_table": Dialog.remove_table_confirm.state,
        "revoke": Dialog.revoke_confirm.state,
    }
    current = await state.get_state()
    if data.get("token") != token or (action != "dismiss" and states[action] != current):
        await callback.answer(messages.render("replies.confirm_2"), show_alert=True)
        return
    offer_empty_table = None
    if action == "dismiss":
        result = messages.render(
            "replies.remove_table_kept" if data.get("after_last_sheet") else "replies.confirm_dismissed"
        )
    else:
        # Finish any in-flight delivery before removing data referenced by queued grade messages.
        async with ctx.monitor.delivery_lock:
            async with ctx.monitor.lock:
                if callback.from_user.id != ctx.db.admin_id() or term != ctx.db.moderation_scope():
                    await callback.answer(messages.render("replies.stale_action"), show_alert=True)
                    return
                if action == "remove":
                    removed = ctx.db.remove_approved_sheet(data["sheet_id"])
                    result = messages.render(
                        "replies.remove_sheet_done" if removed else "replies.remove_sheet_stale"
                    )
                    if removed and removed["workbook_empty"]:
                        offer_empty_table = removed["workbook_id"]
                    audit("sheet_removed", sheet_id=data["sheet_id"], count=bool(removed))
                elif action == "remove_table":
                    deleted = ctx.db.remove_workbook(data["workbook_id"], data["expected_sheet_ids"])
                    result = (
                        messages.render("replies.remove_table_done", count=deleted)
                        if deleted is not None
                        else messages.render("replies.remove_table_stale")
                    )
                    audit("workbook_removed", workbook_id=data["workbook_id"], count=deleted or 0)
                else:
                    if data["member_id"] == ctx.db.admin_id():
                        await callback.answer(messages.render("replies.confirm_3"), show_alert=True)
                        return
                    ctx.db.block(data["member_id"])
                    result = messages.render("replies.revoke_done")
    await state.clear()
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(result, reply_markup=menu(True))
        if offer_empty_table is not None:
            await ask_remove_table(ctx, callback.message, state, offer_empty_table, after_last_sheet=True)


async def remove_id(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the remove id interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await state.clear()
        await message.answer(messages.render("replies.remove_id_1"))
        return
    try:
        sheet_id = int(message.text.strip())
        if not 0 < sheet_id < 2**63:
            raise ValueError
    except ValueError:
        await message.answer(messages.render("replies.remove_id_2"))
        return
    await ask_remove(ctx, message, state, sheet_id)


async def remove_table_id(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Load one workbook for a full-deletion confirmation."""
    if message.from_user.id != ctx.db.admin_id():
        await state.clear()
        await message.answer(messages.render("replies.remove_1"))
        return
    try:
        workbook_id = int(message.text.strip())
        if not 0 < workbook_id < 2**63:
            raise ValueError
    except ValueError:
        await message.answer(messages.render("replies.remove_table_id_invalid"))
        return
    await ask_remove_table(ctx, message, state, workbook_id)


async def ask_remove_table(
    ctx: BotContext, message: Message, state: FSMContext, workbook_id: int, *, after_last_sheet: bool = False
) -> None:
    """Confirm removal of one workbook against its current sheet set."""
    workbook = ctx.db.workbook_for_removal(workbook_id)
    if workbook is None:
        if not after_last_sheet:
            await message.answer(messages.render("replies.remove_table_missing"))
        return
    if after_last_sheet and workbook["sheet_ids"]:
        return
    token = secrets.token_hex(8)
    await state.clear()
    await state.update_data(
        workbook_id=workbook_id,
        expected_sheet_ids=workbook["sheet_ids"],
        after_last_sheet=after_last_sheet,
        token=token,
    )
    await state.set_state(Dialog.remove_table_confirm)
    text = (
        messages.render("replies.remove_table_after_last", title=workbook["title"])
        if after_last_sheet
        else messages.render(
            "replies.remove_table_confirm", title=workbook["title"], count=len(workbook["sheet_ids"])
        )
    )
    await message.answer(
        text,
        parse_mode="HTML",
        reply_markup=confirmation("remove_table", token, messages.render("menu.remove_table")),
    )


async def ask_remove(ctx: BotContext, message: Message, state: FSMContext, sheet_id: int) -> None:
    """Ask for confirmation before removing a sheet."""
    sheet = ctx.db.approved_sheet_with_workbook(sheet_id)
    if sheet is None:
        await message.answer(messages.render("replies.ask_remove_1"))
        return
    token = secrets.token_hex(8)
    await state.update_data(sheet_id=sheet_id, token=token)
    await state.set_state(Dialog.remove_confirm)
    await message.answer(
        messages.render(
            "replies.ask_remove_confirm", tab_name=sheet["tab_name"], workbook_title=sheet["workbook_title"]
        ),
        parse_mode="HTML",
        reply_markup=confirmation("remove", token, "Удалить"),
    )


async def pick_action(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Handle the pick action interaction."""
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.pick_action_1"), show_alert=True)
        return
    action, identifier = callback.data.split(":")
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    await state.clear()
    if action == "pick_remove":
        await ask_remove(ctx, callback.message, state, int(identifier))
    else:
        await members.ask_revoke(ctx, callback.message, state, int(identifier))
