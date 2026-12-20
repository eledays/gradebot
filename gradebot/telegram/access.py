from html import escape

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)

from ..mcp_telegram import start_mcp_consent
from ..messages import TrustedHtml, messages
from ..monitor import cache_caption
from ..presentation import safe_lines, send_view
from ..sheets import (
    valid_name,
)
from .context import BotContext
from .onboarding import welcome_leader
from .states import Dialog
from .ui import given_name, menu, registration_summary


async def start(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the start interaction."""
    payload = (message.text or "").partition(" ")[2].strip()
    if payload.startswith("mcp_"):
        await start_mcp_consent(message, ctx.mcp_oauth, payload.removeprefix("mcp_"))
        return
    await state.clear()
    user_id = message.from_user.id
    ctx.db.discard_join_draft(user_id)
    if ctx.db.blocked(user_id):
        await message.answer(messages.render("access.blocked"))
        return
    if user_id == ctx.db.admin_id() and ctx.db.member_name(user_id) is None:
        await state.set_state(Dialog.admin_name)
        await message.answer(ctx.introduction(), parse_mode="HTML")
        return
    if not ctx.db.authorized(user_id):
        token = payload
        contact = ctx.contact_username.strip().lstrip("@")
        suffix = f" @{contact}" if contact else ""
        if not token:
            await message.answer(messages.render("access.invitation_required", contact=suffix))
            return
        if not ctx.db.invitation_valid(token):
            await message.answer(messages.render("access.expired", contact=suffix))
            return
        ctx.db.begin_join(user_id, token)
        await message.answer(ctx.introduction(), parse_mode="HTML")
        return
    first = not ctx.registered(user_id)
    ctx.db.activate(user_id)
    name = ctx.db.member_name(user_id)
    if name is None:
        raise RuntimeError("Authorized member has no registered name")
    reports = await ctx.monitor.inspect_user(user_id, baseline=first)
    await message.answer(
        messages.render("registration.returning", first_name=given_name(name)),
        parse_mode="HTML",
        reply_markup=menu(user_id == ctx.db.admin_id()),
    )
    if message.from_user.id == ctx.db.admin_id():
        await welcome_leader(message, ctx)
    summary = registration_summary(reports)
    lines = safe_lines(summary) if summary else []
    for report in reports:
        if report["stale"] and report["fetched_at"] is not None:
            lines.append(cache_caption(report) + " " + escape(report["title"]))
    if lines:
        await send_view(message, ctx.db, lines)


async def admin_name(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Register the administrator as a user after their first name entry."""
    name = " ".join(message.text.split())
    if not valid_name(name):
        await message.answer(messages.render("registration.invalid_name"))
        return
    if not ctx.db.register_admin(message.from_user.id, message.from_user.username, name):
        await state.clear()
        await message.answer(messages.render("access.denied"))
        return
    await state.clear()
    reports = await ctx.monitor.inspect_user(message.from_user.id, baseline=True)
    await message.answer(
        messages.render("registration.welcome", first_name=given_name(name)),
        parse_mode="HTML",
        reply_markup=menu(True),
    )
    if message.from_user.id == ctx.db.admin_id():
        await welcome_leader(message, ctx)
    summary = registration_summary(reports)
    if summary:
        await send_view(message, ctx.db, safe_lines(summary))


async def has_join_draft(message: Message, ctx: BotContext) -> bool:
    """Check whether a message belongs to an invitation signup."""
    return ctx.db.has_join_draft(message.from_user.id)


async def join_name(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the join name interaction."""
    name = " ".join(message.text.split())
    if not valid_name(name):
        await message.answer(messages.render("registration.invalid_name"))
        return
    token = ctx.db.join_token(message.from_user.id)
    if token is None:
        return
    if not ctx.db.join(message.from_user.id, message.from_user.username, name, token):
        ctx.db.discard_join_draft(message.from_user.id)
        await state.clear()
        contact = ctx.contact_username.strip().lstrip("@")
        suffix = f" @{contact}" if contact else ""
        await message.answer(messages.render("access.expired", contact=suffix))
        return
    await state.clear()
    reports = await ctx.monitor.inspect_user(message.from_user.id, baseline=True)
    await message.answer(
        messages.render("registration.welcome", first_name=given_name(name)),
        parse_mode="HTML",
        reply_markup=menu(),
    )
    summary = registration_summary(reports)
    if summary:
        await send_view(message, ctx.db, safe_lines(summary))


async def cancel(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the cancel interaction."""
    await state.clear()
    ctx.db.discard_join_draft(message.from_user.id)
    reply_markup = (
        menu(message.from_user.id == ctx.db.admin_id())
        if ctx.db.authorized(message.from_user.id)
        else ReplyKeyboardRemove()
    )
    await message.answer(messages.render("replies.cancel_1"), reply_markup=reply_markup)


async def name_command(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the name command interaction."""
    if ctx.db.member_name(message.from_user.id) is None:
        await message.answer(messages.render("replies.name_command_1"))
        return
    await state.set_state(Dialog.requested_name)
    await message.answer(messages.render("replies.name_command_2"))


async def requested_name(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the requested name interaction."""
    name = " ".join(message.text.split())
    if not valid_name(name):
        await message.answer(messages.render("registration.invalid_name"))
        return
    reviewer = ctx.db.admin_id()
    if ctx.groups and reviewer == message.from_user.id:
        reviewer = next((uid for uid in ctx.groups.root.global_ids() if uid != reviewer), None)
    if reviewer is None:
        await state.clear()
        await message.answer(messages.render("groups.reviewer"))
        return
    token = ctx.db.request_name(message.from_user.id, name)
    await state.clear()
    user_id = message.from_user.id
    try:
        await send_name_request(
            message.bot,
            reviewer,
            user_id,
            message.from_user.username,
            ctx.db.member_name(user_id) or "",
            name,
            token,
        )
    except (TelegramAPIError, aiohttp.ClientError, TimeoutError):
        # /requests reads the durable record even when Telegram cannot reach the reviewer.
        await message.answer(messages.render("replies.name_delivery_failed"))
        return
    await message.answer(messages.render("replies.requested_name_1"))


async def name_requests(message: Message, ctx: BotContext) -> None:
    """Recover undelivered requests and hand them to the current reviewer."""
    user = message.from_user.id
    global_admin = ctx.groups and user in ctx.groups.root.global_ids()
    stores = tuple(ctx.groups.stores.values()) if global_admin else (ctx.db,)
    sent = False
    for db in stores:
        leader = db.admin_id()
        if user != leader and not global_admin:
            continue
        for row in db.pending_names():
            target = row["user_id"]
            if target == user or db.admin_id() != leader:
                continue
            if target == leader:
                if not ctx.groups or user not in ctx.groups.root.global_ids():
                    continue
            elif user != leader:
                continue
            await send_name_request(
                message.bot,
                user,
                target,
                row["username"],
                row["old_name"],
                row["name"],
                row["decision_token"],
            )
            sent = True
    if not sent:
        key = "replies.names_empty" if global_admin or user == ctx.db.admin_id() else "replies.approve_name_1"
        await message.answer(messages.render(key))


async def send_name_request(
    bot: Bot, reviewer: int, user_id: int, username: str | None, old_name: str, name: str, token: str
) -> None:
    """Send the same revision-bound buttons for new and recovered requests."""
    profile = TrustedHtml(f'<a href="tg://user?id={user_id}">Открыть профиль</a>')
    await bot.send_message(
        reviewer,
        messages.render(
            "replies.name_request_admin",
            old_name=old_name,
            new_name=name,
            telegram_id=user_id,
            username=f"@{username}" if username else "не указан",
            profile=profile,
        ),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=messages.render("actions.approve"),
                        callback_data=f"name_approve:{user_id}:{token}",
                    ),
                    InlineKeyboardButton(
                        text=messages.render("actions.reject"), callback_data=f"name_reject:{user_id}:{token}"
                    ),
                ]
            ]
        ),
    )


async def approve_name(callback: CallbackQuery, ctx: BotContext, *, global_review: bool = False) -> None:
    """Handle the approve name interaction."""
    if not global_review and callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.approve_name_1"), show_alert=True)
        return
    action, raw_id, *revision = callback.data.split(":")
    approve = action == "name_approve"
    user_id = int(raw_id)
    if (
        not revision
        or user_id >= 2**63
        or (ctx.groups and user_id == callback.from_user.id)
        or not ctx.db.decide_name_request(user_id, revision[0], approve=approve)
    ):
        await callback.answer(messages.render("replies.approve_name_2"), show_alert=True)
        return
    result = messages.render("replies.name_approved" if approve else "replies.name_rejected")
    await callback.answer(result)
    await callback.bot.send_message(user_id, result)
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
