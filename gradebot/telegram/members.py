import secrets
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from ..messages import messages
from ..presentation import bold, send_view
from ..sheets import (
    valid_name,
)
from .context import BotContext
from .states import Dialog
from .ui import confirmation


async def members(message: Message, ctx: BotContext) -> None:
    """Handle the members interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.members_1"))
        return
    rows = ctx.db.member_rows()
    lines = [bold("Пользователи группы"), ""]
    for row in rows:
        label = f"@{row['username']}" if row["username"] else "без юзернейма"
        lines.append(
            messages.render("replies.members_row", local_id=row["local_id"], name=row["name"], username=label)
        )
    if not rows:
        lines.append(messages.render("replies.members_empty"))
    lines.extend(["", messages.render("replies.members_total", count=len(rows))])
    await send_view(message, ctx.db, lines, admin=True)


async def invite(message: Message, ctx: BotContext) -> None:
    """Handle the invite interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.invite_1"))
        return
    argument = (message.text or "").partition(" ")[2].strip()
    try:
        hours = int(argument) if argument else 24
        if not 1 <= hours <= 720:
            raise ValueError
    except ValueError:
        await message.answer(messages.render("replies.invite_2"))
        return
    username = (await message.bot.get_me()).username
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.invite_1"))
        return
    token = ctx.db.create_invitation(hours * 3600)

    link = f"https://t.me/{username}?start={token}"
    contact = ctx.contact_username.strip().lstrip("@") or messages.render("groups.default_contact")
    unit = "groups.hour_many"
    if not 11 <= hours % 100 <= 14:
        if hours % 10 == 1:
            unit = "groups.hour_one"
        elif 2 <= hours % 10 <= 4:
            unit = "groups.hour_few"
    preview = LinkPreviewOptions(is_disabled=True)
    await message.answer(
        messages.render("groups.invitation", link=link, contact=contact),
        parse_mode="HTML",
        link_preview_options=preview,
    )
    await message.answer(
        messages.render("groups.invitation_note", hours=hours, unit=messages.render(unit), link=link),
        parse_mode="HTML",
        link_preview_options=preview,
    )


async def invites(message: Message, ctx: BotContext) -> None:
    """List current links with non-secret IDs so revoked links cannot be copied from history."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.invite_1"))
        return
    rows = ctx.db.active_invitations()
    if not rows:
        await message.answer(messages.render("links.empty"))
        return
    lines, actions = [messages.render("links.title"), ""], {}
    scope = ctx.db.moderation_scope()
    for reference, timestamp in rows:
        date = datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M")
        anchor = "#" + reference[:8]
        lines.append(messages.render("links.row", ref=anchor, date=date))
        actions[anchor] = [(messages.render("links.revoke", ref=anchor), f"link_ask:{reference}:{scope}")]
    await send_view(message, ctx.db, lines, admin=True, actions=actions)


async def revoke_invite(callback: CallbackQuery, ctx: BotContext) -> None:
    """Require confirmation from the same group's current leadership term."""
    action, reference, scope = callback.data.split(":")
    if (
        not isinstance(callback.message, Message)
        or callback.from_user.id != ctx.db.admin_id()
        or scope != ctx.db.moderation_scope()
    ):
        await callback.answer(messages.render("replies.stale_action"), show_alert=True)
        return
    if action == "link_ask":
        if reference not in dict(ctx.db.active_invitations()):
            await callback.answer(messages.render("links.expired"), show_alert=True)
            return
        buttons = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=messages.render("changes.confirm"), callback_data=f"link_yes:{reference}:{scope}"
                    ),
                    InlineKeyboardButton(
                        text=messages.render("actions.cancel"), callback_data=f"link_no:{reference}:{scope}"
                    ),
                ]
            ]
        )
        await callback.answer()
        await callback.message.answer(messages.render("links.ask", ref=reference[:8]), reply_markup=buttons)
        return
    key = "actions.cancelled"
    if action == "link_yes":
        key = "links.done" if ctx.db.revoke_invitation(reference) else "links.expired"
    await callback.answer()
    await callback.message.edit_text(messages.render(key))


async def rename_member(message: Message, ctx: BotContext) -> None:
    """Handle the rename member interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.rename_member_1"))
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) != 3 or not parts[1].isdecimal() or not valid_name(" ".join(parts[2].split())):
        await message.answer(messages.render("replies.rename_member_2"))
        return
    try:
        local_id = int(parts[1])
        if not 0 < local_id < 2**63:
            raise ValueError
    except ValueError:
        await message.answer(messages.render("replies.rename_member_2"))
        return
    name = " ".join(parts[2].split())
    member = ctx.db.member_by_local_id(local_id)
    if (
        member is None
        or (ctx.groups and member["telegram_id"] == message.from_user.id)
        or not ctx.db.change_name(member["telegram_id"], name)
    ):
        await message.answer(messages.render("replies.rename_member_3"))
        return
    await message.answer(messages.render("replies.rename_member_4"))
    await message.bot.send_message(member["telegram_id"], f"Администратор изменил ФИО на {name}")


async def revoke(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Remove a member, their active state, and queued messages."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.revoke_1"))
        return
    await state.clear()
    await state.set_state(Dialog.revoke)
    if not ctx.db.has_other_members():
        await state.clear()
        await message.answer(messages.render("replies.revoke_2"))
        return
    await message.answer(messages.render("replies.revoke_3"))


async def revoke_id(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the revoke id interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await state.clear()
        return
    try:
        local_id = int(message.text.strip())
        if not 0 < local_id < 2**63:
            raise ValueError
    except ValueError:
        await message.answer(messages.render("replies.revoke_id_1"))
        return
    await ask_revoke(ctx, message, state, local_id)


async def ask_revoke(ctx: BotContext, message: Message, state: FSMContext, local_id: int) -> None:
    """Ask the administrator to confirm a member block."""
    member = ctx.db.member_by_local_id(local_id)
    if member is None or member["telegram_id"] == ctx.db.admin_id():
        key = "replies.ask_revoke_1" if member is None else "replies.revoke_leader"
        await message.answer(messages.render(key))
        return
    token = secrets.token_hex(8)
    await state.update_data(member_id=member["telegram_id"], token=token)
    await state.set_state(Dialog.revoke_confirm)
    await message.answer(
        messages.render("replies.ask_revoke_confirm", name=member["name"]),
        parse_mode="HTML",
        reply_markup=confirmation("revoke", token, messages.render("menu.revoke")),
    )
