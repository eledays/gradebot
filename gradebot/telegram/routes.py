from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, CommandStart, StateFilter

from ..db import Database
from ..groups import Groups
from ..mcp_auth import McpOAuth
from ..mcp_telegram import register_mcp_handlers
from ..messages import messages
from ..monitor import GroupMonitors, Monitor
from . import (
    access,
    automatic,
    columns,
    configuration,
    fallback,
    grades,
    guide,
    members,
    onboarding,
    overview,
    preferences,
    proposals,
    removal,
    workbooks,
)
from .context import BotContext
from .groups import GroupDispatch
from .middleware import AccessMiddleware
from .states import Dialog
from .ui import menu


def create_router(
    db: Database,
    monitor: Monitor | None,
    contact_username: str = "",
    *,
    mcp_oauth: McpOAuth | None = None,
    groups: Groups | None = None,
    monitors: GroupMonitors | None = None,
    migration_enabled: bool = False,
) -> Router:
    """Register Telegram handlers for access, grades, and administration."""
    router = Router()
    context = BotContext(db, monitor, contact_username, mcp_oauth, migration_enabled=migration_enabled)
    if groups is not None and monitors is not None:
        guard = GroupDispatch(groups, monitors, context)
    else:
        guard = AccessMiddleware(db, contact_username)
    router.message.outer_middleware(guard)
    router.callback_query.outer_middleware(guard)
    if mcp_oauth is not None:
        register_mcp_handlers(router, mcp_oauth)
    menu_labels = {
        button.text
        for section in ("main", "students", "sheets")
        for row in menu(True, section).keyboard
        for button in row
    }

    async def inject_context(handler: Callable[..., Awaitable[Any]], event: Any, data: dict[str, Any]) -> Any:
        """Provide the same application services to filters and handlers."""
        data.setdefault("ctx", context)
        return await handler(event, data)

    router.message.outer_middleware(inject_context)
    router.callback_query.outer_middleware(inject_context)

    router.message.register(guide.show, Command("help"))
    router.message.register(guide.show, F.text == messages.render("menu.help"))
    router.callback_query.register(guide.navigate, F.data.startswith("guide:"))
    router.message.register(
        guide.switch_menu,
        F.text.in_(
            {
                messages.render("menu.staff_students"),
                messages.render("menu.staff_sheets"),
                messages.render("menu.main"),
            }
        ),
    )
    router.message.register(
        preferences.upcoming_birthdays, F.text == messages.render("birthdays.upcoming_button")
    )
    router.message.register(preferences.upcoming_birthdays, Command("upcoming"))
    router.message.register(preferences.birthdays_command, F.text == messages.render("menu.birthdays"))
    router.message.register(preferences.birthdays_command, Command("birthdays"))
    router.message.register(preferences.birthday_file, Dialog.birthday_file, F.document)
    router.callback_query.register(
        preferences.birthday_decision, F.data.regexp("^bday_(save|delete|cancel):[a-f0-9]{16}$")
    )
    router.callback_query.register(
        preferences.change_reminder, F.data.regexp("^reminders:(open|early|short|today|days|hours|back)$")
    )
    router.message.register(
        preferences.save_reminder_interval,
        Dialog.reminder_interval,
        F.text,
        ~F.text.startswith("/"),
        ~F.text.in_(menu_labels),
    )
    router.message.register(
        preferences.settings,
        F.text.in_({messages.render("menu.settings"), "Уведомления", "Мой день рождения"}),
    )
    router.message.register(preferences.settings, Command("settings", "notifications", "birthday"))
    router.callback_query.register(
        preferences.change_setting, F.data.in_({"bday_pref:public", "bday_pref:greeting"})
    )
    router.callback_query.register(
        preferences.change_setting, F.data.in_({"settings:grades", "settings:public", "settings:greeting"})
    )
    router.message.register(access.start, CommandStart())
    router.message.register(
        access.admin_name, Dialog.admin_name, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.message.register(
        access.join_name, access.has_join_draft, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.message.register(access.cancel, Command("cancel"))
    router.message.register(access.name_command, Command("name"))
    router.message.register(access.name_requests, Command("requests"))
    router.message.register(
        access.requested_name,
        Dialog.requested_name,
        F.text,
        ~F.text.startswith("/"),
        ~F.text.in_(menu_labels),
    )
    router.callback_query.register(
        access.approve_name, F.data.regexp("^name_(approve|reject):[0-9]+(:[a-f0-9]{24})?$")
    )
    router.message.register(grades.grades, Command("grades"))
    router.message.register(grades.grades, F.text == messages.render("menu.grades"))
    router.message.register(grades.subject_command, Command("subject"))
    router.message.register(
        grades.subject_id, Dialog.subject_id, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.callback_query.register(grades.subject, F.data.regexp("^subject:\\d+$"))
    router.message.register(grades.tables, Command("tables"))
    router.message.register(grades.tables, F.text == messages.render("menu.tables"))
    router.message.register(columns.columns_command, Command("columns"))
    router.message.register(columns.columns_command, F.text == messages.render("menu.columns"))
    router.message.register(
        columns.columns_id, Dialog.columns_id, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.callback_query.register(columns.edit_columns, F.data.regexp("^pick_columns:\\d+$"))
    router.callback_query.register(
        columns.select_column, F.data.regexp("^colpick:[a-f0-9]{16}:(\\d+|page\\d+|all|done|cancel)$")
    )
    router.message.register(workbooks.add, Command("add", "suggest"))
    router.message.register(
        workbooks.add, F.text.in_({messages.render("menu.add"), messages.render("menu.suggest")})
    )
    router.message.register(workbooks.add_tab, Command("addtab"))
    router.message.register(workbooks.add_tab, F.text == messages.render("menu.add_tab"))
    router.message.register(
        workbooks.add_tab_id, Dialog.addtab_id, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.callback_query.register(workbooks.extend_workbook, F.data.regexp("^extend:\\d+$"))
    router.message.register(workbooks.layout, Command("layout"))
    router.message.register(overview.refresh, Command("refresh"))
    router.message.register(overview.reparse, Command("reparse"))
    router.message.register(overview.refresh, F.text == messages.render("menu.refresh"))
    router.message.register(overview.pending, Command("pending"))
    router.message.register(overview.pending, F.text == messages.render("menu.pending"))
    router.callback_query.register(overview.page, F.data.regexp("^page:[a-f0-9]{16}:\\d+$"))
    router.callback_query.register(proposals.moderate, F.data.regexp("^(approve|reject):\\d+$"))
    router.message.register(removal.remove, Command("remove"))
    router.message.register(removal.remove, F.text == messages.render("menu.remove"))
    router.message.register(removal.remove_table, Command("removetable"))
    router.message.register(removal.remove_table, F.text == messages.render("menu.remove_table"))
    router.message.register(members.members, Command("members"))
    router.message.register(members.members, F.text == messages.render("menu.members"))
    router.message.register(members.invites, Command("invites"))
    router.callback_query.register(
        members.revoke_invite, F.data.regexp("^link_(ask|yes|no):[a-f0-9]{16}:(?:[a-f0-9]{16})?$")
    )
    router.message.register(members.invite, Command("invite"))
    router.message.register(members.invite, F.text == messages.render("menu.invite"))
    router.message.register(members.rename_member, Command("rename"))
    router.message.register(members.revoke, Command("revoke"))
    router.message.register(members.revoke, F.text == messages.render("menu.revoke"))
    router.message.register(
        members.revoke_id, Dialog.revoke, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.callback_query.register(
        removal.confirm, F.data.regexp("^(remove|remove_table|revoke|dismiss):[a-f0-9]{16}$")
    )
    router.callback_query.register(
        proposals.proposal_select, F.data.regexp("^(ptabs|ppage):\\d+:(\\d+|all)$")
    )
    router.callback_query.register(
        workbooks.select_tabs, F.data.regexp("^(tabs|tabpage):[a-f0-9]{16}:(\\d+|all|next)$")
    )
    router.message.register(workbooks.retry_sheet, Dialog.sheet_retry, F.text, ~F.text.startswith("/"))
    router.callback_query.register(
        configuration.sheet_setup_action,
        F.data.regexp("^sheetcfg:[a-f0-9]{16}:\\d+:(next|details|layout|skip)$"),
    )
    router.message.register(
        configuration.workbook_layout, Dialog.sheet_layout, F.text, ~F.text.startswith("/")
    )
    router.message.register(
        configuration.workbook_layout, Dialog.sheet_columns, F.text.regexp("^\\s*\\d+(?:-\\d+)?\\s+\\S")
    )
    router.message.register(
        configuration.workbook_layout, Dialog.sheet_columns, F.text.contains("\n"), ~F.text.startswith("/")
    )
    router.message.register(
        configuration.workbook_layout, Dialog.sheet_columns, F.text.contains("|"), ~F.text.startswith("/")
    )
    router.message.register(
        configuration.workbook_columns, Dialog.sheet_columns, F.text, ~F.text.startswith("/")
    )
    router.callback_query.register(workbooks.review_uncertain, F.data.regexp("^autoreview:[a-f0-9]{16}$"))
    router.callback_query.register(onboarding.choose, F.data.regexp("^suggest:[a-f0-9]{24}$"))
    router.callback_query.register(automatic.change, F.data.regexp("^auto(edit|rename|cancel):[a-f0-9]{16}$"))
    router.callback_query.register(workbooks.repair_sheet, F.data.regexp(r"^repair:[0-9]{1,18}:[a-f0-9]{16}$"))
    router.callback_query.register(workbooks.save_workbook, F.data.regexp("^worksave:[a-f0-9]{16}$"))
    router.callback_query.register(workbooks.configure_proposal, F.data.regexp("^configure:\\d+$"))
    router.message.register(
        workbooks.save_title, Dialog.title, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.message.register(
        workbooks.save_link, Dialog.link, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.message.register(
        removal.remove_id, Dialog.remove, F.text, ~F.text.startswith("/"), ~F.text.in_(menu_labels)
    )
    router.message.register(
        removal.remove_table_id,
        Dialog.remove_table_id,
        F.text,
        ~F.text.startswith("/"),
        ~F.text.in_(menu_labels),
    )
    router.callback_query.register(removal.pick_action, F.data.regexp("^pick_(remove|revoke):\\d+$"))
    router.message.register(
        automatic.start_import, StateFilter(None), F.text.regexp(r"^\s*https://docs\.google\.com/spreadsheets/d/\S+\s*$")
    )
    router.message.register(fallback.text_message, F.text)
    router.message.register(fallback.unsupported)
    return router
