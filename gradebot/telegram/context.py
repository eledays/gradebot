import contextlib
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    Message,
)

from ..db import Database, ExtensionWorkbook
from ..groups import Groups
from ..mcp_auth import McpOAuth
from ..messages import messages
from ..monitor import Monitor
from ..presentation import safe_lines, send_view
from .ui import help_message


@dataclass
class BotContext:
    """Services and selection-icon cache shared by one Telegram router."""

    db: Database
    monitor: Monitor | None
    contact_username: str
    mcp_oauth: McpOAuth | None
    groups: Groups | None = None
    check_emoji_id: str | None = None
    check_emoji_checked: bool = False
    check_emoji_usable: bool = True

    async def selected_check(self, bot: Bot) -> str | None:
        """Resolve ✅ from TgAndroidIcons once, using Unicode if unavailable."""
        if not self.check_emoji_checked:
            self.check_emoji_checked = True
            try:
                sticker_set = await bot.get_sticker_set("TgAndroidIcons")
                stickers = getattr(sticker_set, "stickers", None)
                if isinstance(stickers, list):
                    self.check_emoji_id = next(
                        (
                            sticker.custom_emoji_id
                            for sticker in stickers
                            if sticker.emoji == "✅" and sticker.custom_emoji_id
                        ),
                        None,
                    )
            except (TelegramAPIError, aiohttp.ClientError, TimeoutError):
                pass
        return self.check_emoji_id if self.check_emoji_usable else None

    async def with_selection_icon(self, bot: Bot, operation: Callable[[str | None], Awaitable[Any]]) -> Any:
        """Retry a selection keyboard with Unicode if Telegram rejects its icon."""
        icon = await self.selected_check(bot)
        try:
            return await operation(icon)
        except TelegramBadRequest:
            if icon is None:
                raise
            self.check_emoji_usable = False
            return await operation(None)

    def help_text(self, user_id: int) -> str:
        """Render help with the current cache time and user role."""
        name = self.db.user_name(user_id)
        timestamp = self.db.latest_cache_timestamp()
        text = help_message(
            self.monitor.interval,
            self.contact_username,
            admin=user_id == self.db.admin_id(),
            name=name,
            fetched_at=timestamp,
            mcp_enabled=self.mcp_oauth is not None,
        )

        if self.groups:
            if user_id in self.groups.root.global_ids():
                text += "\n\n" + messages.render("groups.hint")
            name = self.groups.label(self.db)
            leader = self.db.admin_id()
            contact = (
                messages.render("groups.contact", name=name, leader=leader)
                if leader
                else messages.render("groups.vacant", name=name)
            )
            text += "\n\n" + contact
        return text

    def introduction(self) -> str:
        """Show which group will receive a new profile before name entry."""
        prompt = messages.render("registration.intro")
        if self.groups:
            return messages.render("groups.intro", name=self.groups.label(self.db)) + "\n\n" + prompt
        return prompt

    def registered(self, user_id: int) -> bool:
        """Check whether a user has an active profile."""
        return self.db.user_name(user_id) is not None

    async def show_sheet_id_prompt(
        self, message: Message, prompt_key: str, rows: Sequence[sqlite3.Row]
    ) -> None:
        """Show a compact, paginated list of approved sheet IDs."""
        lines = [messages.render(prompt_key), ""]
        for row in rows:
            lines.extend(safe_lines(f"#{row['id']}: {self.db.grade_display_title(row['title'], row['url'])}"))
        await send_view(message, self.db, lines)

    async def show_workbook_id_prompt(
        self, message: Message, rows: Sequence[ExtensionWorkbook | sqlite3.Row], prompt_key: str
    ) -> None:
        """Show one compact choice per existing Google workbook."""
        lines = [messages.render(prompt_key), ""]
        for row in rows:
            lines.extend(safe_lines(f"#{row['id']}: {row['title']}"))
        await send_view(message, self.db, lines)


async def delete_temporary(message: Message) -> None:
    """Remove a transient progress message once the next step is ready."""
    with contextlib.suppress(TelegramBadRequest):
        await message.delete()


async def delete_step(message: Message) -> None:
    """Remove an old setup message, clearing its buttons if Telegram refuses deletion."""
    try:
        await message.delete()
    except TelegramBadRequest:
        with contextlib.suppress(TelegramBadRequest):
            await message.edit_reply_markup(reply_markup=None)
