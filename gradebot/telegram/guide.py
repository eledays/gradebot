"""Role-aware help pages and compact reply keyboards."""

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..messages import messages
from .context import BotContext
from .ui import menu


def links(*rows: tuple[str, ...], back: bool = False) -> InlineKeyboardMarkup:
    """Build topic links without embedding user or group data."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=messages.render("help.back" if back or key == "home" else f"help.{key}_button"),
                    callback_data=f"guide:{key}",
                )
                for key in row
            ]
            for row in rows
        ]
    )


def page(ctx: BotContext, user: int, topic: str) -> tuple[str, InlineKeyboardMarkup] | None:
    """Recheck roles on every click, including after a change of group."""
    member = ctx.db.authorized(user)
    global_admin = bool(ctx.groups and user in ctx.groups.root.global_ids())
    leader = member and user == ctx.db.admin_id()
    if topic == "commands" and (leader or global_admin):
        sections = ["help.commands"]
        if member:
            sections.append("help.member_commands")
            if ctx.mcp_oauth:
                sections.append("mcp.help")
        if leader:
            sections.append("help.leader_commands")
        if global_admin:
            sections.append("help.global_commands")
            if ctx.migration_enabled:
                sections.append("help.migration_command")
        return "\n\n".join(messages.render(key) for key in sections), links(("home",))
    if topic == "home" and member:
        rows = [("profile",)]
        if leader:
            rows.append(("students", "sheets"))
        if global_admin:
            rows.append(("flow",))
        if leader or global_admin:
            rows.append(("commands",))
        return ctx.help_text(user), links(*rows)
    if global_admin:
        if topic in ("home", "flow"):
            rows = [("roles", "accounts")]
            if member:
                rows.append(("home",))
            else:
                rows.append(("commands",))
            return messages.render("help.flow"), links(*rows)
        if topic in ("roles", "accounts"):
            return messages.render(f"help.{topic}"), links(("flow",), back=True)
    if member and topic == "profile":
        text = messages.render("help.profile")
        if ctx.mcp_oauth:
            text += "\n\n" + messages.render("mcp.help")
        return text, links(("home",))
    if leader and topic in ("students", "sheets"):
        return messages.render(f"help.{topic}"), links(("home",))
    return None


async def show(message: Message, ctx: BotContext) -> None:
    """Open the guide without cancelling pending input."""
    result = page(ctx, message.from_user.id, "home")
    if result:
        text, buttons = result
        await message.answer(text, parse_mode="HTML", reply_markup=buttons)


async def navigate(callback: CallbackQuery, ctx: BotContext) -> None:
    """Keep the guide in one Telegram message."""
    result = page(ctx, callback.from_user.id, callback.data.partition(":")[2])
    if not result or not isinstance(callback.message, Message):
        await callback.answer(messages.render("help.unavailable"), show_alert=True)
        return
    text, buttons = result
    await callback.answer()
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=buttons)


async def switch_menu(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Open one group of administrative actions or return to the main keyboard."""
    admin = message.from_user.id == ctx.db.admin_id()
    section = "main"
    if admin:
        for key in ("students", "sheets"):
            if message.text == messages.render(f"menu.staff_{key}"):
                section = key
    await state.clear()
    await message.answer(
        messages.render(f"help.{section}"), parse_mode="HTML", reply_markup=menu(admin, section)
    )
