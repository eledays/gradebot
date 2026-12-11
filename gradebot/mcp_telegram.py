"""Telegram prompts for MCP consent, profile verification, and revocation."""

import re
import secrets
import time
from html import unescape

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .mcp_auth import REQUEST_LIFETIME, SECRET_PATTERN, McpOAuth, approval_label, digest
from .messages import messages


async def start_mcp_consent(message: Message, oauth: McpOAuth | None, challenge: str) -> None:
    """Show an explicit, private consent prompt for a live OAuth request."""
    if oauth is None:
        await message.answer(messages.render("mcp.disabled"))
        return
    if message.from_user is None or oauth.db.mcp_profile(message.from_user.id) is None:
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

    @router.callback_query(F.data.regexp(rf"^mcp_(allow|deny):{SECRET_PATTERN}$"))
    async def decide(callback: CallbackQuery) -> None:
        """Record one decision made by an authorized, verified Telegram sender."""
        if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
            await callback.answer()
            return
        action, challenge = (callback.data or "").split(":", 1)
        allow = action == "mcp_allow"
        hashed = digest(challenge)
        row = db.mcp_telegram_request(hashed)
        client_is_current = row is not None and oauth.client_name(row["client_id"], row["client_key"]) is not None
        if not client_is_current or not db.decide_mcp_request(hashed, callback.from_user.id, allow=allow):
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
        for row in db.mcp_connections(message.from_user.id):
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
        revoked = connection < 2**63 and db.revoke_mcp_connection(connection, callback.from_user.id)
        await callback.answer(messages.render("mcp.revoked" if revoked else "mcp.connection_missing"), show_alert=True)

    @router.message(Command("mcpverify", "mcpunverify"), F.chat.type == "private")
    async def verify(message: Message, command: CommandObject, state: FSMContext) -> None:
        """Let the administrator review a specific profile before verifying it."""
        if message.from_user is None or message.from_user.id != db.admin_id():
            await message.answer(messages.render("access.denied"))
            return
        raw_id = (command.args or "").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,18}", raw_id) or int(raw_id) >= 2**63:
            await message.answer(messages.render("mcp.verify_usage"))
            return
        local_id = int(raw_id)
        if command.command == "mcpunverify":
            await state.update_data(mcp_verification=None)
            removed = db.unverify_mcp_profile(local_id)
            await message.answer(messages.render("mcp.unverified" if removed else "mcp.unverify_missing"))
            return
        row = db.user_for_removal(local_id)
        name = db.user_name(row["telegram_id"]) if row else None
        if name is None:
            await message.answer(messages.render("mcp.verify_failed"))
            return
        nonce = secrets.token_hex(8)
        await state.update_data(mcp_verification={
            "nonce": nonce, "local_id": local_id, "name": name, "expires": time.monotonic() + REQUEST_LIFETIME,
        })
        button = InlineKeyboardButton(text=messages.render("mcp.verify_button"), callback_data=f"mcp_verify:{nonce}")
        await message.answer(messages.render("mcp.verify_confirm", local_id=local_id, name=name),
                             parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]))

    @router.callback_query(F.data.regexp(r"^mcp_verify:[a-f0-9]{16}$"))
    async def confirm_verification(callback: CallbackQuery, state: FSMContext) -> None:
        """Verify the exact profile previewed by the administrator."""
        if (callback.from_user.id != db.admin_id() or not isinstance(callback.message, Message)
                or callback.message.chat.type != "private"):
            await callback.answer()
            return
        pending = (await state.get_data()).get("mcp_verification")
        if (not pending or callback.data != f"mcp_verify:{pending['nonce']}"
                or time.monotonic() >= pending["expires"]):
            await callback.answer(messages.render("mcp.expired"), show_alert=True)
            return
        await state.update_data(mcp_verification=None)
        saved = db.verify_mcp_profile(pending["local_id"], expected_name=pending["name"])
        await callback.answer()
        await callback.message.edit_text(messages.render("mcp.verified" if saved else "mcp.verify_failed"))
