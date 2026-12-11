import asyncio
import secrets
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..birthdays import (
    MAX_FILE_BYTES,
    MAX_REMINDER_DAYS,
    MAX_REMINDER_HOURS,
    REMINDER_KINDS,
    Birthday,
    BirthdayError,
    export_birthdays,
    parse_birthdays,
)
from ..messages import messages
from ..selection import selection_button
from .context import BotContext
from .states import Dialog


def birthday_countdown(days: int) -> str:
    """Format the number of days left using Russian plural forms."""
    if days == 0:
        return messages.render("birthdays.countdown_today")
    if days % 10 == 1 and days % 100 != 11:
        key = "birthdays.countdown_day"
    elif 2 <= days % 10 <= 4 and not 12 <= days % 100 <= 14:
        key = "birthdays.countdown_few"
    else:
        key = "birthdays.countdown_many"
    return messages.render(key, days=days)


async def upcoming_birthdays(message: Message, ctx: BotContext) -> None:
    """Send five upcoming birthdays and the full visible roster in one message."""
    if message.chat.type != "private":
        await message.answer(messages.render("access.private"))
        return
    if not ctx.registered(message.from_user.id):
        await message.answer(messages.render("birthdays.registration_required"))
        return
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    upcoming = ctx.db.upcoming_birthdays(message.from_user.id, today)
    if not upcoming:
        await message.answer(messages.render("birthdays.upcoming_empty"))
        return
    lines = [messages.render("birthdays.upcoming_title"), ""]
    for day, item in upcoming[:5]:
        lines.append(
            messages.render(
                "birthdays.upcoming_line",
                date=day.strftime("%d.%m"),
                name=item.name,
                countdown=birthday_countdown((day - today).days),
            )
        )
    content = export_birthdays([item for _, item in upcoming])
    document = BufferedInputFile(content, filename=messages.render("birthdays.export_filename"))
    await message.answer_document(document, caption="\n".join(lines), parse_mode="HTML")


def birthday_buttons(token: str, *, removal: bool = False) -> InlineKeyboardMarkup:
    """Build a token-scoped confirmation for a complete roster change."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=messages.render("birthdays.delete" if removal else "birthdays.save"),
                    callback_data=f"bday_{'delete' if removal else 'save'}:{token}",
                ),
                InlineKeyboardButton(
                    text=messages.render("birthdays.cancel"), callback_data=f"bday_cancel:{token}"
                ),
            ]
        ]
    )


async def birthdays_command(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Ask the administrator for a new Excel roster or confirm its removal."""
    if message.chat.type != "private":
        await message.answer(messages.render("access.private"))
        return
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("birthdays.admin_only"))
        return
    await state.clear()
    token = secrets.token_hex(8)
    await state.update_data(birthday_token=token)
    await state.set_state(Dialog.birthday_file)
    await message.answer(
        messages.render("birthdays.upload", count=ctx.db.birthday_count()),
        reply_markup=birthday_buttons(token, removal=True),
        parse_mode="HTML",
    )


async def birthday_file(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Validate the whole Excel attachment without altering the saved roster."""
    if message.chat.type != "private" or message.from_user.id != ctx.db.admin_id():
        return
    document = message.document
    if document.file_size and document.file_size > MAX_FILE_BYTES:
        await message.answer(messages.render("birthdays.too_large"))
        return
    try:
        content = await message.bot.download(document.file_id)
        if content is None:
            raise BirthdayError(messages.render("birthdays.download_failed"))
        entries, missing_dates = await asyncio.to_thread(
            parse_birthdays, content.read(), document.file_name or ""
        )
    except BirthdayError as exc:
        await message.answer(messages.render("birthdays.failed", reason=str(exc)), parse_mode="HTML")
        return
    except (TelegramAPIError, aiohttp.ClientError, TimeoutError):
        await message.answer(messages.render("birthdays.download_failed"))
        return
    token = secrets.token_hex(8)
    await state.update_data(
        birthday_token=token, birthday_entries=[(entry.name, entry.month, entry.day) for entry in entries]
    )
    await state.set_state(Dialog.birthday_review)
    review = messages.render("birthdays.review", count=len(entries))
    if missing_dates:
        warning = messages.render("birthdays.skipped_dates", count=len(missing_dates))
        review = f"{review}\n{warning}"
    await message.answer(review, reply_markup=birthday_buttons(token), parse_mode="HTML")


async def birthday_decision(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Atomically replace or remove the roster after an explicit administrator decision."""
    data = await state.get_data()
    action, token = callback.data.split(":")
    current = await state.get_state()
    if (
        callback.from_user.id != ctx.db.admin_id()
        or token != data.get("birthday_token")
        or current not in {Dialog.birthday_file.state, Dialog.birthday_review.state}
        or action == "bday_save"
        and current != Dialog.birthday_review.state
    ):
        await callback.answer(messages.render("birthdays.expired"), show_alert=True)
        return
    if action == "bday_cancel":
        text = messages.render("birthdays.cancelled")
    else:
        entries = [Birthday(*entry) for entry in data["birthday_entries"]] if action == "bday_save" else []
        ctx.db.replace_birthdays(entries)
        text = messages.render("birthdays.saved", count=len(entries))
        if ctx.monitor is not None:
            ctx.monitor.next_birthday_check = 0.0
    await state.clear()
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_text(text, parse_mode="HTML")


def settings_markup(preferences: dict[str, bool], icon: str | None) -> InlineKeyboardMarkup:
    """Show the current value of every independent notification switch."""
    rows = [
        [
            selection_button(
                messages.render(f"settings.{key}"), f"settings:{key}", enabled, check_emoji_id=icon
            )
        ]
        for key, enabled in preferences.items()
    ]
    rows.append(
        [InlineKeyboardButton(text=messages.render("settings.reminders"), callback_data="reminders:open")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reminder_markup(preferences: sqlite3.Row, icon: str | None) -> InlineKeyboardMarkup:
    """Show each incoming reminder type and separate interval controls."""
    rows = []
    for key in REMINDER_KINDS:
        unit = {"early": "days", "short": "hours"}.get(key)
        values = {"amount": preferences[f"reminder_{unit}"]} if unit else {}
        label = messages.render(f"settings.reminder_{key}", **values)
        row = [
            selection_button(
                label, f"reminders:{key}", bool(preferences[f"reminder_{key}"]), check_emoji_id=icon
            )
        ]
        if unit:
            row.append(
                InlineKeyboardButton(
                    text=messages.render("settings.reminder_edit"), callback_data=f"reminders:{unit}"
                )
            )
        rows.append(row)
    rows.append(
        [InlineKeyboardButton(text=messages.render("settings.reminder_back"), callback_data="reminders:back")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def change_reminder(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Open reminder settings, change a switch, or request a new interval."""
    user_id = callback.from_user.id
    preferences = ctx.db.birthday_reminders(user_id)
    if (
        preferences is None
        or not isinstance(callback.message, Message)
        or callback.message.chat.type != "private"
    ):
        await callback.answer(messages.render("settings.registration_required"), show_alert=True)
        return
    action = callback.data.split(":")[1]
    await callback.answer()
    if await state.get_state() == Dialog.reminder_interval.state:
        await state.clear()
    if action in {"days", "hours"}:
        await state.clear()
        await state.set_data({"reminder_unit": action})
        await state.set_state(Dialog.reminder_interval)
        maximum = MAX_REMINDER_DAYS if action == "days" else MAX_REMINDER_HOURS
        await callback.message.answer(messages.render(f"settings.reminder_prompt_{action}", max=maximum))
        return
    if action == "back":
        settings = ctx.db.notification_settings(user_id)
        if settings is not None:
            await ctx.with_selection_icon(
                callback.bot,
                lambda icon: callback.message.edit_text(
                    messages.render("settings.panel"),
                    reply_markup=settings_markup(settings, icon),
                    parse_mode="HTML",
                ),
            )
        return
    if action in REMINDER_KINDS:
        ctx.db.toggle_birthday_reminder(user_id, action)
        preferences = ctx.db.birthday_reminders(user_id)
        if ctx.monitor is not None:
            ctx.monitor.next_birthday_check = 0.0
    if preferences is not None:
        await ctx.with_selection_icon(
            callback.bot,
            lambda icon: callback.message.edit_text(
                messages.render("settings.reminder_panel"),
                reply_markup=reminder_markup(preferences, icon),
                parse_mode="HTML",
            ),
        )


async def save_reminder_interval(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Validate and save the requested number of days or hours."""
    user_id = message.from_user.id
    if message.chat.type != "private" or not ctx.registered(user_id):
        return
    unit = (await state.get_data())["reminder_unit"]
    maximum = MAX_REMINDER_DAYS if unit == "days" else MAX_REMINDER_HOURS
    value = message.text.strip()
    if not value.isdecimal() or len(value) > 2 or not 1 <= int(value) <= maximum:
        await message.answer(messages.render(f"settings.reminder_prompt_{unit}", max=maximum))
        return
    ctx.db.set_birthday_reminder_interval(user_id, unit, int(value))
    await state.clear()
    if ctx.monitor is not None:
        ctx.monitor.next_birthday_check = 0.0
    preferences = ctx.db.birthday_reminders(user_id)
    if preferences is not None:
        await ctx.with_selection_icon(
            message.bot,
            lambda icon: message.answer(
                messages.render("settings.reminder_saved"),
                reply_markup=reminder_markup(preferences, icon),
                parse_mode="HTML",
            ),
        )


async def settings(message: Message, ctx: BotContext) -> None:
    """Open the single settings panel without modifying preferences."""
    if message.chat.type != "private":
        await message.answer(messages.render("access.private"))
        return
    preferences = ctx.db.notification_settings(message.from_user.id)
    if preferences is None:
        await message.answer(messages.render("settings.registration_required"))
        return
    await ctx.with_selection_icon(
        message.bot,
        lambda icon: message.answer(
            messages.render("settings.panel"),
            reply_markup=settings_markup(preferences, icon),
            parse_mode="HTML",
        ),
    )


async def change_setting(callback: CallbackQuery, ctx: BotContext) -> None:
    """Change one caller-owned setting and refresh the existing panel in place."""
    preferences = ctx.db.notification_settings(callback.from_user.id)
    if preferences is None:
        await callback.answer(messages.render("settings.registration_required"), show_alert=True)
        return
    preference = callback.data.split(":")[1]
    if preference == "grades":
        preferences[preference] = ctx.db.toggle_notifications(callback.from_user.id)
    else:
        preferences[preference] = ctx.db.toggle_birthday_preference(callback.from_user.id, preference)
        if ctx.monitor is not None:
            ctx.monitor.next_birthday_check = 0.0
    await callback.answer(messages.render("settings.saved"))
    if isinstance(callback.message, Message):
        await ctx.with_selection_icon(
            callback.bot,
            lambda icon: callback.message.edit_text(
                messages.render("settings.panel"),
                reply_markup=settings_markup(preferences, icon),
                parse_mode="HTML",
            ),
        )
