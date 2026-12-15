"""Private global administration, restricted to directory and membership operations."""

import re
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram.types import CallbackQuery, Message

from ..db import Database
from ..groups import Groups
from ..messages import messages
from ..monitor import GroupMonitors
from ..presentation import MODERATION_ACTIONS
from ..sheets import valid_name
from . import guide
from .access import approve_name, name_requests
from .context import BotContext
from .middleware import AccessMiddleware


def number(value: str) -> int:
    """Validate positive SQLite identifiers."""
    if not value.isdecimal() or not 0 < int(value) < 2**63:
        raise ValueError
    return int(value)


def manage(groups: Groups, actor: int, text: str) -> list[str] | None:
    """Handle global commands without entering another group's Telegram context."""
    if actor not in groups.root.global_ids():
        return None
    parts = text.split()
    if not parts:
        return None
    command, *args = parts
    command = command.partition("@")[0].lower()
    root = groups.root
    if command == "/groups":
        lines = [messages.render("groups.admins", ids=", ".join(map(str, root.global_ids())))]
        for row in root.directory_rows():
            db = groups.stores[row["id"]]
            lines.append(
                messages.render(
                    "groups.row",
                    group=row["id"],
                    name=row["name"],
                    leader=db.admin_id() or "—",
                    count=len(db.member_rows()),
                )
            )
        return lines
    try:
        match command, args:
            case "/newgroup", [_, *_]:
                group = groups.save(" ".join(args))
                return [
                    messages.render("groups.created", name=groups.label(groups.stores[group]), group=group)
                ]
            case "/groupname", [group, _, *_]:
                groups.save(" ".join(args[1:]), number(group))
            case "/leader", [group, user]:
                group_id, telegram_id = number(group), number(user)
                try:
                    groups.assign(group_id, telegram_id)
                except ValueError:
                    return [messages.render("groups.conflict")]
            case "/unleader", [group]:
                groups.assign(number(group), None)
            case "/global" | "/unglobal", [user]:
                if not root.set_global(number(user), command == "/global"):
                    return [messages.render("groups.role_error")]
            case "/users", [group]:
                db = groups.stores[number(group)]
                return [
                    messages.render(
                        "groups.user",
                        user=row["telegram_id"],
                        name=row["name"],
                        username=f"@{row['username']}" if row["username"] else "—",
                    )
                    for row in db.member_rows()
                ] or [messages.render("replies.members_empty")]
            case "/unblock", [group, user]:
                if not groups.stores[number(group)].unblock(number(user)):
                    raise ValueError
            case "/dropuser" | "/blockuser", [group, user]:
                db = groups.stores[number(group)]
                target = number(user)
                row = next((r for r in db.member_rows() if r["telegram_id"] == target), None)
                if not row or not db.remove_user(row["local_id"], block=command == "/blockuser"):
                    raise ValueError
            case "/edituser", [group, user, _, *_]:
                db = groups.stores[number(group)]
                name = " ".join(args[2:])
                target = number(user)
                if actor == target or not valid_name(name) or not db.change_name(target, name):
                    raise ValueError
            case _:
                action = command.removeprefix("/")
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


async def respond(message: Message, lines: list[str], *, directory: bool = False) -> None:
    """Send bounded HTML pages without persisting global member lists in a group."""
    page = ""
    for line in lines:
        if page and len(page) + len(line) > 3500:
            await message.answer(page, parse_mode="HTML")
            page = ""
        page += line + "\n"
    if page:
        buttons = guide.links(("roles", "accounts")) if directory else None
        await message.answer(page.rstrip(), parse_mode="HTML", reply_markup=buttons)


class GroupDispatch:
    """Bind each private update to a stable group before access and FSM filters."""

    def __init__(self, groups: Groups, monitors: GroupMonitors, context: BotContext) -> None:
        """Share services per group, never mutate a router-wide current group."""
        self.groups = groups
        self.monitors = monitors
        self.context = context
        self.contexts: dict[Database, BotContext] = {}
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
        if private and command.startswith("/"):
            lines = manage(self.groups, user, text)
            if lines is not None:
                await data["state"].clear()
                await respond(event, lines, directory=command.partition("@")[0].lower() == "/groups")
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
        global_admin = user in self.groups.root.global_ids()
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

    def context_for(self, db: Database) -> BotContext:
        """Resolve group-local services and contact details."""
        if db not in self.contexts:
            self.contexts[db] = BotContext(
                db, self.monitors.get(db), "", self.context.mcp_oauth, groups=self.groups
            )
        return self.contexts[db]
