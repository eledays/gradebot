import secrets

from aiogram.fsm.context import FSMContext
from aiogram.types import (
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

    text = messages.render("groups.invitation", hours=hours, username=username, token=token)
    if ctx.groups:
        text = messages.render("groups.intro", name=ctx.groups.label(ctx.db)) + "\n" + text
    await message.answer(text, parse_mode="HTML")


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
