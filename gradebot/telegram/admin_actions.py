"""One-shot, actor-bound confirmations for changes across the cohort."""

import secrets
import time
from dataclasses import dataclass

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

from ..groups import Groups
from ..messages import messages
from ..sheets import valid_name
from .ui import menu


def number(value: str) -> int:
    """Validate positive SQLite identifiers."""
    if not value.isdecimal() or not 0 < int(value) < 2**63:
        raise ValueError
    return int(value)


@dataclass(frozen=True)
class Change:
    """Compare the exact target and leadership term again before committing."""

    action: str
    target: int
    group: int = 0
    label: str = ""
    term: str = ""
    leader: int | None = None
    local_id: int | None = None
    old_name: str = ""
    name: str = ""

    def prompt(self) -> str:
        """Show the action and recipient, with IDs clearly distinguished."""
        lines = [messages.render(f"changes.{self.action}")]
        if self.group:
            lines.append(messages.render("changes.group", name=self.label, group=self.group))
        if self.old_name:
            lines.append(messages.render("changes.profile", name=self.old_name))
        lines.append(messages.render("changes.target", user=self.target))
        if self.name:
            lines.append(messages.render("changes.rename", name=self.name))
        if self.action == "leader" and self.leader:
            lines.append(messages.render("changes.replaces", user=self.leader))
        return "\n".join(lines)

    def apply(self, groups: Groups) -> bool:
        """Execute one previously validated change without yielding to other updates."""
        if not self.group:
            return groups.root.set_global(self.target, self.action == "global")
        db = groups.stores[self.group]
        if self.action in {"leader", "unleader"}:
            groups.assign(self.group, self.target if self.action == "leader" else None)
            return True
        if self.action == "unblock":
            return db.unblock(self.target)
        if self.action == "edituser":
            return db.change_name(self.target, self.name)
        if self.action in {"blockuser", "dropuser"} and self.local_id is not None:
            return db.remove_user(self.local_id, block=self.action == "blockuser")
        return False


def prepare(groups: Groups, actor: int, action: str, args: list[str]) -> Change | str | None:
    """Return a valid mutation, a useful error, or None for an unrecognised syntax."""
    if action in {"global", "unglobal"} and len(args) == 1:
        target = number(args[0])
        admins = groups.root.global_ids()
        if (target in admins) == (action == "global") or (action == "unglobal" and len(admins) == 1):
            return messages.render("groups.role_error")
        return Change(action, target)
    if not (
        (action == "unleader" and len(args) == 1)
        or (action in {"leader", "blockuser", "dropuser", "unblock"} and len(args) == 2)
        or (action == "edituser" and len(args) >= 3)
    ):
        return None
    group = number(args[0])
    db = groups.stores[group]
    leader = db.admin_id()
    target = leader if action == "unleader" else number(args[1])
    if not target or (action == "leader" and target == leader):
        return messages.render("changes.unchanged")
    if action == "leader" and (db.blocked(target) or groups.membership(target) not in (None, db)):
        return messages.render("groups.conflict")
    if action == "unblock" and not db.blocked(target):
        return messages.render("changes.not_blocked")
    row = next((r for r in db.member_rows() if r["telegram_id"] == target), None)
    if action in {"blockuser", "dropuser", "edituser"} and row is None:
        return messages.render("groups.invalid")
    if action in {"blockuser", "dropuser"} and target == leader:
        return messages.render("changes.is_leader")
    name = " ".join(args[2:])
    if action == "edituser" and (actor == target or not valid_name(name)):
        return messages.render("changes.bad_name")
    return Change(
        action,
        target,
        group,
        groups.label(db),
        db.moderation_scope(),
        leader,
        row["local_id"] if row else None,
        row["name"] if row else "",
        name,
    )


async def ask(message: Message, state: FSMContext, change: Change, groups: Groups) -> None:
    """Use per-user memory so a restart, cancellation or new command invalidates the button."""
    nonce = secrets.token_hex(10)
    await state.update_data(global_change=(nonce, time.monotonic() + 300, change, groups.root.global_ids()))
    buttons = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=messages.render("changes.confirm"), callback_data=f"cohort:yes:{nonce}"
                ),
                InlineKeyboardButton(
                    text=messages.render("actions.cancel"), callback_data=f"cohort:no:{nonce}"
                ),
            ]
        ]
    )
    await message.answer(change.prompt(), parse_mode="HTML", reply_markup=buttons)


async def notify_roles(bot: Bot, groups: Groups, change: Change) -> bool:
    """Update affected keyboards without undoing a committed role change on delivery failure."""
    if change.action not in {"leader", "unleader", "global", "unglobal"}:
        return True
    notices = [(change.target, change.action)]
    if change.action == "leader" and change.leader:
        notices.append((change.leader, "unleader"))
    ok = True
    for user, action in notices:
        db = groups.membership(user)
        keyboard = menu(db.admin_id() == user) if db else ReplyKeyboardRemove()
        text = (
            messages.render(f"role_notice.{action}", name=change.label)
            if change.group
            else messages.render(f"role_notice.{action}")
        )
        try:
            await bot.send_message(user, text, reply_markup=keyboard, parse_mode="HTML")
        except (TelegramAPIError, aiohttp.ClientError, TimeoutError):
            ok = False
    return ok


async def confirm(callback: CallbackQuery, state: FSMContext, groups: Groups) -> None:
    """Consume exactly one decision and fail closed on stale identity or permissions."""
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer(messages.render("access.private"), show_alert=True)
        return
    actor = callback.from_user.id
    pending = (await state.get_data()).get("global_change")
    _, decision, nonce = callback.data.split(":")
    if not pending or pending[0] != nonce:
        await callback.answer(messages.render("changes.expired"), show_alert=True)
        return
    await state.clear()
    _, deadline, change, admins = pending
    applied = False
    key = "changes.expired"
    if decision == "no":
        key = "actions.cancelled"
    elif actor in admins and admins == groups.root.global_ids() and time.monotonic() < deadline:
        args = [str(change.group)] if change.group else []
        if change.action != "unleader":
            args.append(str(change.target))
        if change.name:
            args.extend(change.name.split())
        # No await between re-reading the target and the database transaction.
        if prepare(groups, actor, change.action, args) == change and change.apply(groups):
            applied = True
            key = "groups.done"
    await callback.answer()
    await callback.message.edit_text(messages.render(key), parse_mode="HTML")
    if applied and not await notify_roles(callback.bot, groups, change):
        await callback.message.answer(messages.render("changes.notice_failed"))
