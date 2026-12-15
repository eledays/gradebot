"""Telegram prompts for MCP consent, connection listing, and revocation."""

import re
from html import unescape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .mcp_auth import SECRET_PATTERN, McpOAuth, approval_label, digest
from .messages import messages


async def start_mcp_consent(message: Message, oauth: McpOAuth | None, challenge: str) -> None:
    """Show an explicit, private consent prompt for a live OAuth request."""
    if oauth is None:
        await message.answer(messages.render("mcp.disabled"))
        return
    if message.from_user is None or oauth.account(message.from_user.id).mcp_profile(message.from_user.id) is None:
        await message.answer(messages.render("mcp.profile_required"))
        return
    row = oauth.db.mcp_telegram_request(digest(challenge)) if re.fullmatch(SECRET_PATTERN, challenge) else None
    client_name = oauth.client_name(row["client_id"], row["client_key"]) if row else None
    if client_name is None:
        await message.answer(messages.render("mcp.expired"))
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=messages.render("mcp.allow"), callback_data=f"mcp_allow:{challenge}"),
        InlineKeyboardButton(text=messages.render("mcp.deny"), callback_data=f"mcp_deny:{challenge}"),
    ]])
    await message.answer(
        messages.render("mcp.consent", client=client_name, code=approval_label(challenge)),
        parse_mode="HTML", reply_markup=keyboard,
    )


def register_mcp_handlers(router: Router, oauth: McpOAuth) -> None:
    """Register private Telegram actions when MCP is enabled."""
    db = oauth.db

    @router.message(Command("mcp"), F.chat.type == "private")
    async def setup(message: Message) -> None:
        """Show the steps and public server URL for this bot."""
        if message.from_user is None or oauth.account(message.from_user.id).mcp_profile(message.from_user.id) is None:
            await message.answer(messages.render("mcp.profile_required"))
            return
        await message.answer(messages.render("mcp.setup", url=oauth.config.resource), parse_mode="HTML")

    @router.callback_query(F.data.regexp(rf"^mcp_(allow|deny):{SECRET_PATTERN}$"))
    async def decide(callback: CallbackQuery) -> None:
        """Record one decision made by an authorized Telegram sender."""
        if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
            await callback.answer()
            return
        action, challenge = (callback.data or "").split(":", 1)
        allow = action == "mcp_allow"
        hashed = digest(challenge)
        row = db.mcp_telegram_request(hashed)
        client_is_current = row is not None and oauth.client_name(row["client_id"], row["client_key"]) is not None
        store = oauth.account(callback.from_user.id)
        if (not client_is_current or not store.mcp_profile(callback.from_user.id)
                or not db.transfer_request(hashed, store)
                or not store.decide_mcp_request(hashed, callback.from_user.id, allow=allow)):
            await callback.answer(messages.render("mcp.expired"), show_alert=True)
            return
        await callback.answer()
        await callback.message.edit_text(messages.render("mcp.approved" if allow else "mcp.denied"))

    @router.message(Command("connections"), F.chat.type == "private")
    async def connections(message: Message) -> None:
        """Show only connections owned by this Telegram sender."""
        if message.from_user is None:
            return
        buttons = []
        for row in oauth.account(message.from_user.id).mcp_connections(message.from_user.id):
            client = oauth.client_name(row["client_id"], row["client_key"])
            if client is not None:
                buttons.append([InlineKeyboardButton(
                    text=unescape(messages.render("mcp.revoke_button", client=client, connection=row["id"])),
                    callback_data=f"mcp_revoke:{row['id']}",
                )])
        if not buttons:
            await message.answer(messages.render("mcp.connections_empty"))
            return
        await message.answer(messages.render("mcp.connections"), reply_markup=InlineKeyboardMarkup(
            inline_keyboard=buttons,
        ))

    @router.callback_query(F.data.regexp(r"^mcp_revoke:[1-9][0-9]{0,18}$"))
    async def revoke(callback: CallbackQuery) -> None:
        """Revoke only a connection owned by the Telegram sender."""
        if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
            await callback.answer()
            return
        connection = int((callback.data or "").split(":", 1)[1])
        revoked = connection < 2**63 and oauth.account(callback.from_user.id).revoke_mcp_connection(connection, callback.from_user.id)
        await callback.answer(messages.render("mcp.revoked" if revoked else "mcp.connection_missing"), show_alert=True)
