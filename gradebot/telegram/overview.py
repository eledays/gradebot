import json
from html import escape

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    LinkPreviewOptions,
    Message,
)

from ..messages import messages
from ..presentation import bold, safe_lines, send_view, table_link, view_markup
from .context import BotContext


async def refresh(message: Message, ctx: BotContext) -> None:
    """Handle the refresh interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.refresh_1"))
        return
    await message.answer(messages.render("replies.refresh_2"))
    try:
        result = await ctx.monitor.scan()
    except Exception:
        await message.answer(messages.render("replies.refresh_3"))
        return
    lines = [
        bold("Обновление кэша завершено"),
        messages.render("replies.refresh_count", count=result["updated"]),
    ]
    if result["failed"]:
        lines.extend(["", "Не удалось обновить:"])
        for title in result["failed"]:
            lines.extend(safe_lines(f"- {title}"))
    if result.get("structure_notifications"):
        lines.append(f"Уведомлений админу о структуре: {result['structure_notifications']}")
    if result["notifications"]:
        lines.append(f"Уведомлений об изменениях: {result['notifications']}")
    elif not result.get("structure_notifications"):
        lines.append("Новых изменений нет")
    await send_view(message, ctx.db, lines)


async def pending(message: Message, ctx: BotContext) -> None:
    """Handle the pending interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await message.answer(messages.render("replies.pending_1"))
        return
    rows = ctx.db.sheets_by_status("pending")
    lines, actions = [bold("Предложения таблиц"), ""], {}
    for row in rows:
        anchor = f"#{row['id']}:"
        lines.extend(
            [
                f"{anchor} {table_link(row['title'], row['url'])}",
                f"<i>Заголовок: {row['header_row']}. ФИО: {escape(row['name_columns'])}</i>",
                "",
            ]
        )
        actions[anchor] = [
            (f"Настроить #{row['id']}", f"configure:{row['id']}"),
            (f"Отклонить #{row['id']}", f"reject:{row['id']}"),
        ]
    await send_view(message, ctx.db, lines if rows else ["Нет предложений"], admin=True, actions=actions)


async def page(callback: CallbackQuery, ctx: BotContext) -> None:
    """Handle the page interaction."""
    _, view_id, index = callback.data.split(":")
    view = ctx.db.view(view_id)
    if (
        view is None
        or view["owner"] != callback.from_user.id
        or (view["admin"] and callback.from_user.id != ctx.db.admin_id())
    ):
        await callback.answer(messages.render("replies.page_1"), show_alert=True)
        return
    pages, index = json.loads(view["pages"]), int(index)
    if index >= len(pages):
        await callback.answer(messages.render("replies.page_2"))
        return
    await callback.answer()
    if isinstance(callback.message, Message) and callback.message.text != pages[index]:
        try:
            await callback.message.edit_text(
                pages[index],
                parse_mode="HTML",
                reply_markup=view_markup(ctx.db, view_id, index),
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise
