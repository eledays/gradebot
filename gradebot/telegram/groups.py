"""Private global administration and reporting."""

import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..db import Database
from ..groups import Groups
from ..messages import messages
from ..monitor import GroupMonitors
from ..presentation import MODERATION_ACTIONS, paginate
from . import admin_actions, guide, stats
from .access import approve_name, name_requests
from .admin_actions import Change, number
from .context import BotContext
from .middleware import AccessMiddleware


def manage(groups: Groups, actor: int, text: str) -> list[str] | Change | None:
    """Handle global commands without entering another group's Telegram context."""
    if actor not in groups.root.global_ids():
        return None
    parts = text.split()
    if not parts:
        return None
    command, *args = parts
    command = command.partition("@")[0].lower()
    try:
        match command, args:
            case "/newgroup", [_, *_]:
                group = groups.save(" ".join(args))
                return [
                    messages.render("groups.created", name=groups.label(groups.stores[group]), group=group)
                ]
            case "/groupname", [group, _, *_]:
                groups.save(" ".join(args[1:]), number(group))
            case _:
                action = command.removeprefix("/")
                change = admin_actions.prepare(groups, actor, action, args)
                if change is not None:
                    return change if isinstance(change, Change) else [change]
                if action in messages.templates()["group_examples"]:
                    example = messages.render(f"group_examples.{action}")
                    return [messages.render("groups.example", example=example)]
                return None
    except ValueError:
        if command == "/newgroup":
            return [messages.render("groups.duplicate")]
        return [messages.render("groups.invalid")]
    except KeyError:
        return [messages.render("groups.invalid")]
    return [messages.render("groups.done")]


def directory(
    groups: Groups, interval: int, mode: str, page: int, query: str = ""
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Rebuild directory pages on demand so old messages never grant persistent access."""
    root = groups.root
    now = time.time()
    lines = [
        messages.render("health.title")
        if mode == "status"
        else messages.render("groups.admins", ids=", ".join(map(str, root.global_ids())))
    ]
    for row in root.directory_rows():
        if query and query.casefold() not in row["name"].casefold():
            continue
        db = groups.stores[row["id"]]
        if mode == "status":
            counts = dict(db.health(now, interval))
            timestamp = counts.pop("latest")
            date = (
                datetime.fromtimestamp(timestamp, ZoneInfo("Europe/Moscow")).strftime("%d.%m %H:%M")
                if timestamp
                else messages.render("health.missing")
            )
            lines.append(
                messages.render("health.row", group=row["id"], name=row["name"], date=date, **counts)
            )
        else:
            lines.append(
                messages.render(
                    "groups.row",
                    group=row["id"],
                    name=row["name"],
                    leader=db.admin_id() or "—",
                    count=len(db.member_rows()),
                )
            )
    if len(lines) == 1:
        lines.append(messages.render("health.empty"))
    pages = paginate(lines, limit=1800)
    page = min(page, len(pages) - 1)
    buttons = guide.links(("roles", "accounts")).inline_keyboard if mode == "groups" else []
    if mode == "groups":
        buttons.insert(0, [InlineKeyboardButton(text=messages.render("stats.button"), callback_data="stats:0:0")])
    if len(pages) > 1:
        buttons.insert(
            0,
            [
                InlineKeyboardButton(text=label, callback_data=f"directory:{mode}:{index}")
                for label, index in (("‹", page - 1), ("›", page + 1))
                if 0 <= index < len(pages)
            ],
        )
    return pages[page].rstrip(), InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None


async def respond(message: Message, lines: list[str]) -> None:
    """Send bounded HTML pages without persisting global member lists in a group."""
    page = ""
    for line in lines:
        if page and len(page) + len(line) > 3500:
            await message.answer(page, parse_mode="HTML")
            page = ""
        page += line + "\n"
    if page:
        await message.answer(page.rstrip(), parse_mode="HTML")


class GroupDispatch:
    """Bind each private update to a stable group before access and FSM filters."""

    def __init__(self, groups: Groups, monitors: GroupMonitors, context: BotContext) -> None:
        """Share services per group, never mutate a router-wide current group."""
        self.groups = groups
        self.monitors = monitors
        self.context = context
        self.contexts: dict[Database, BotContext] = {}
        self.searches: dict[tuple[int, int], str] = {}
        self.bindings: dict[int, tuple[Database, str]] = {}

    async def __call__(
        self, handler: Callable[..., Awaitable[Any]], event: Message | CallbackQuery, data: dict[str, Any]
    ) -> Any:
        """Keep global commands separate from group member and grade handlers."""
        if not event.from_user:
            return
        user = event.from_user.id
        text = (event.text or "") if isinstance(event, Message) else ""
        private = isinstance(event, Message) and event.chat.type == "private"
        command, _, payload = text.partition(" ")
        global_admin = user in self.groups.root.global_ids()
        if isinstance(event, CallbackQuery) and re.fullmatch(
            r"cohort:(yes|no):[a-f0-9]{20}", event.data or ""
        ):
            await admin_actions.confirm(event, data["state"], self.groups)
            return
        if isinstance(event, CallbackQuery) and re.fullmatch(
            r"stats:[0-9]{1,19}:[0-9]{1,8}", event.data or ""
        ):
            if not global_admin or not isinstance(event.message, Message) or event.message.chat.type != "private":
                await event.answer(messages.render("help.unavailable"), show_alert=True)
                return
            _, group, page = event.data.split(":")
            result = self.stats_page(int(group), int(page))
            if result is None:
                await event.answer(messages.render("stats.invalid"), show_alert=True)
                return
            body, buttons = result
            await event.answer()
            try:
                await event.message.edit_text(body, parse_mode="HTML", reply_markup=buttons)
            except TelegramBadRequest as exc:
                if "message is not modified" not in exc.message.lower():
                    raise
            return
        if isinstance(event, CallbackQuery) and re.fullmatch(
            r"directory:(groups|status):[0-9]{1,8}", event.data or ""
        ):
            if (
                not isinstance(event.message, Message)
                or event.message.chat.type != "private"
                or not global_admin
            ):
                await event.answer(messages.render("help.unavailable"), show_alert=True)
                return
            _, mode, index = event.data.split(":")
            query = self.searches.get((user, event.message.message_id), "")
            body, buttons = directory(self.groups, self.monitors.first.interval, mode, int(index), query)
            await event.answer()
            await event.message.edit_text(body, parse_mode="HTML", reply_markup=buttons)
            return
        if private and command.startswith("/"):
            mode = command.partition("@")[0].lower().removeprefix("/")
            if mode in {"stats", "users"}:
                if not global_admin:
                    await event.answer(messages.render("access.denied"))
                    return
                argument = payload.strip()
                try:
                    group = number(argument) if argument else 0
                except ValueError:
                    group = None
                result = self.stats_page(group, 0) if group is not None else None
                if result is None:
                    await event.answer(messages.render("stats.invalid"))
                    return
                body, buttons = result
                await event.answer(body, parse_mode="HTML", reply_markup=buttons)
                return
            if mode in {"groups", "status"} and global_admin:
                await data["state"].clear()
                query = payload.strip()
                body, buttons = directory(self.groups, self.monitors.first.interval, mode, 0, query)
                result = await event.answer(body, parse_mode="HTML", reply_markup=buttons)
                if query and isinstance(result, Message):
                    if len(self.searches) >= 256:
                        self.searches.pop(next(iter(self.searches)))
                    self.searches[(user, result.message_id)] = query
                return
            if command == "/cancel" and (await data["state"].get_data()).get("global_change"):
                await data["state"].clear()
                await event.answer(messages.render("actions.cancelled"))
                return
            lines = manage(self.groups, user, text)
            if lines is not None:
                await data["state"].clear()
                if isinstance(lines, Change):
                    await admin_actions.ask(event, data["state"], lines, self.groups)
                    return
                await respond(event, lines)
                return
        invitation = payload.strip() if private and command == "/start" else ""
        if private and command == "/start" and not invitation.startswith("mcp_"):
            self.groups.clear_drafts(user)
        db = self.groups.resolve(user, invitation)
        if (
            invitation
            and not invitation.startswith("mcp_")
            and db.authorized(user)
            and any(
                other is not db and other.invitation_valid(invitation)
                for other in self.groups.stores.values()
            )
        ):
            await event.answer(
                messages.render("groups.already", name=self.groups.label(db)), parse_mode="HTML"
            )
            return
        if global_admin and private and command == "/requests":
            await name_requests(event, self.context_for(db))
            return
        if global_admin and private and command in ("/help", "/start") and not db.authorized(user):
            if command == "/help" or not payload:
                await guide.show(event, self.context_for(db))
                return
        if (
            global_admin
            and isinstance(event, CallbackQuery)
            and isinstance(event.message, Message)
            and event.message.chat.type == "private"
            and (event.data or "").startswith("guide:")
            and not db.authorized(user)
        ):
            await guide.navigate(event, self.context_for(db))
            return
        if (
            global_admin
            and isinstance(event, CallbackQuery)
            and re.fullmatch(r"name_(approve|reject):[0-9]+:[a-f0-9]{24}", event.data or "")
            and isinstance(event.message, Message)
            and event.message.chat.type == "private"
        ):
            target = event.data.split(":")[1]
            for store in self.groups.stores.values():
                if str(store.admin_id()) == target and target != str(user):
                    await approve_name(event, self.context_for(store), global_review=True)
                    return
        scope = db.moderation_scope() if user == db.admin_id() else ""
        if isinstance(event, CallbackQuery) and (event.data or "").startswith(MODERATION_ACTIONS):
            action, _, term = event.data.rpartition(":")
            if not scope or term != scope:
                await event.answer(messages.render("replies.stale_moderation"), show_alert=True)
                return
            event = event.model_copy(update={"data": action})
        binding = (db, scope)
        if self.bindings.get(user, binding) != binding:
            await data["state"].clear()
            data["raw_state"] = None
        if db.authorized(user) or db.has_join_draft(user):
            self.bindings[user] = binding
        ctx = self.context_for(db)
        data["ctx"] = ctx
        return await AccessMiddleware(db, self.context.contact_username)(handler, event, data)

    def stats_page(self, group: int, page: int) -> tuple[str, InlineKeyboardMarkup | None] | None:
        """Resolve a live dashboard or group roster without switching group contexts."""
        interval = self.monitors.first.interval
        if not group:
            return stats.overview(self.groups, interval, page)
        if group in self.groups.stores:
            return stats.group_page(self.groups, interval, group, page)
        return None

    def context_for(self, db: Database) -> BotContext:
        """Resolve group-local services and contact details."""
        if db not in self.contexts:
            self.contexts[db] = BotContext(
                db, self.monitors.get(db), self.context.contact_username, self.context.mcp_oauth, groups=self.groups,
                migration_enabled=self.context.migration_enabled,
            )
        return self.contexts[db]
