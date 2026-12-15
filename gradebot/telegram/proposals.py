import json
import logging

from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
)

from ..logging_setup import audit
from ..messages import messages
from ..presentation import scope_keyboard
from . import workbooks
from .context import BotContext
from .tab_picker import proposal_picker, tab_page_count


async def moderate(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Handle the moderate interaction."""
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.moderate_1"), show_alert=True)
        return
    term = ctx.db.moderation_scope()
    action, sheet_id = callback.data.split(":")
    sheet = ctx.db.sheet(int(sheet_id), "pending")
    if sheet is None:
        await callback.answer(messages.render("replies.moderate_2"))
        return
    if action == "approve" and "tabs" in json.loads(sheet["parser_options"]):
        await workbooks.configure_proposal(callback, ctx, state)
        return
    parsed = None
    if action == "approve":
        await callback.answer(messages.render("replies.moderate_3"))
        if isinstance(callback.message, Message):
            await callback.message.answer(messages.render("replies.moderate_4"))
        try:
            parsed = await ctx.monitor.fetch(sheet)
        except Exception as exc:
            audit("moderation_failed", level=logging.WARNING, sheet_id=int(sheet_id), error=exc)
            if isinstance(callback.message, Message):
                await callback.message.answer(messages.render("replies.moderate_5"))
            return
    async with ctx.monitor.lock:
        if callback.from_user.id != ctx.db.admin_id() or term != ctx.db.moderation_scope():
            if isinstance(callback.message, Message):
                await callback.message.answer(messages.render("replies.moderate_6"))
            return
        if not ctx.db.moderate_sheet(int(sheet_id), action == "approve", parsed):
            if action == "approve" and isinstance(callback.message, Message):
                await callback.message.answer(messages.render("replies.moderate_7"))
            elif action != "approve":
                await callback.answer(messages.render("replies.moderate_8"))
            return
    audit(
        "moderation_finished",
        sheet_id=int(sheet_id),
        result="approved" if action == "approve" else "rejected",
    )
    if action == "approve":
        if isinstance(callback.message, Message):
            await callback.message.answer(messages.render("replies.moderate_9"))
    else:
        await callback.answer(messages.render("replies.moderate_10"))
    if isinstance(callback.message, Message) and callback.message.reply_markup:
        remaining = [
            [
                button
                for button in buttons
                if not (
                    button.callback_data
                    and button.callback_data.split(":")[0]
                    in {"approve", "reject", "configure", "ptabs", "ppage"}
                    and button.callback_data.split(":")[1] == sheet_id
                )
            ]
            for buttons in callback.message.reply_markup.inline_keyboard
        ]
        await callback.message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons for buttons in remaining if buttons])
        )
    await ctx.monitor.deliver()


async def proposal_select(callback: CallbackQuery, ctx: BotContext) -> None:
    """Handle the proposal select interaction."""
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.proposal_select_1"), show_alert=True)
        return
    term = ctx.db.moderation_scope()
    action, identifier, value = callback.data.split(":")
    options = ctx.db.parser_options(int(identifier), "pending")
    if options is None:
        await callback.answer(messages.render("replies.proposal_select_2"))
        return
    data = json.loads(options)
    if "tabs" not in data:
        await callback.answer(messages.render("replies.proposal_select_3"))
        return
    selected = set(data["selected"])
    page = data.get("page", 0)
    if action == "ppage":
        page = int(value)
        if not 0 <= page < tab_page_count(len(data["tabs"])):
            await callback.answer(messages.render("replies.proposal_select_4"))
            return
    elif value == "all":
        selected = set() if len(selected) == len(data["tabs"]) else set(range(len(data["tabs"])))
    else:
        index = int(value)
        if index >= len(data["tabs"]):
            await callback.answer(messages.render("replies.proposal_select_5"))
            return
        selected.symmetric_difference_update({index})
    data.update(selected=sorted(selected), page=page)
    ctx.db.set_parser_options(int(identifier), data)
    await callback.answer()
    if isinstance(callback.message, Message):
        await ctx.with_selection_icon(
            callback.bot,
            lambda icon: callback.message.edit_reply_markup(
                reply_markup=scope_keyboard(
                    proposal_picker(identifier, data, page, check_emoji_id=icon), term
                )
            ),
        )
