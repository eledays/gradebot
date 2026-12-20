import time

from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    LinkPreviewOptions,
    Message,
)

from ..messages import messages
from ..monitor import cache_caption, format_grades, subject_pages
from ..presentation import bold, create_view, send_view, table_link, view_markup
from ..structure import group_sheets
from .context import BotContext
from .states import Dialog


async def grades(message: Message, ctx: BotContext) -> None:
    """Handle the grades interaction."""
    if not ctx.registered(message.from_user.id):
        await message.answer(messages.render("replies.grades_1"))
        return
    reports = await ctx.monitor.inspect_user(message.from_user.id)
    lines = [bold("Текущие оценки"), ""]
    for group in group_sheets(reports):
        for report in group:
            lines.extend(format_grades(report, include_caption=False).splitlines())
            lines.append("")
    if reports:
        timestamps = [r["fetched_at"] for r in reports if r["fetched_at"] is not None]
        lines.append(
            cache_caption(
                {
                    "fetched_at": min(timestamps) if len(timestamps) == len(reports) else None,
                    "stale": any(r["stale"] for r in reports),
                }
            )
        )
    await send_view(message, ctx.db, lines if reports else [messages.render("replies.no_sheets")])


async def subject_command(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the subject command interaction."""
    if not ctx.registered(message.from_user.id):
        await message.answer(messages.render("replies.subject_command_1"))
        return
    await state.clear()
    rows = ctx.db.approved_sheets_with_cache_time()
    if not rows:
        await message.answer(messages.render("replies.subject_command_2"))
        return
    await state.set_state(Dialog.subject_id)
    await ctx.show_sheet_id_prompt(message, "replies.subject_command_3", rows)


async def subject_id(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the subject id interaction."""
    if not ctx.registered(message.from_user.id):
        await state.clear()
        await message.answer(messages.render("replies.subject_id_1"))
        return
    try:
        sheet_id = int(message.text.strip())
        if not 0 < sheet_id < 2**63:
            raise ValueError
    except ValueError:
        await message.answer(messages.render("replies.subject_id_2"))
        return
    if await show_subject(ctx, message, message.from_user.id, sheet_id):
        await state.clear()


async def show_subject(ctx: BotContext, message: Message, user_id: int, sheet_id: int) -> bool:
    """Send one user-owned subject view when the sheet exists."""
    reports = await ctx.monitor.inspect_user(user_id)
    report = next((r for r in reports if r["sheet_id"] == sheet_id), None)
    if report is None:
        await message.answer(messages.render("replies.show_subject_1"))
        return False
    view_id, pages = create_view(ctx.db, user_id, [], pages=subject_pages(report))
    await message.answer(
        pages[0],
        parse_mode="HTML",
        reply_markup=view_markup(ctx.db, view_id),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    return True


async def subject(callback: CallbackQuery, ctx: BotContext) -> None:
    """Handle the subject interaction."""
    if not ctx.registered(callback.from_user.id):
        await callback.answer(messages.render("replies.subject_1"), show_alert=True)
        return
    reports = await ctx.monitor.inspect_user(callback.from_user.id)
    report = next((r for r in reports if r["sheet_id"] == int(callback.data.split(":")[1])), None)
    if report is None:
        await callback.answer(messages.render("replies.subject_2"), show_alert=True)
        return
    await callback.answer()
    if isinstance(callback.message, Message):
        view_id, pages = create_view(ctx.db, callback.from_user.id, [], pages=subject_pages(report))
        await callback.message.answer(
            pages[0],
            parse_mode="HTML",
            reply_markup=view_markup(ctx.db, view_id),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


async def tables(message: Message, ctx: BotContext) -> None:
    """Handle the tables interaction."""
    rows = ctx.db.approved_sheets_with_cache_time()
    lines = [bold("Таблицы группы"), ""]
    now = time.time()
    actions = {}
    leader = message.from_user.id == ctx.db.admin_id()
    for group in group_sheets(rows):
        if len(group) > 1:
            title = str(group[0]["workbook_title"])
            lines.append(bold(title))
        timestamps, stale = [], []
        for row in group:
            title = row["tab_name"] if len(group) > 1 else row["title"]
            anchor = f"#{row['id']}:"
            line = f"{anchor} {table_link(title, row['url'])}"
            timestamp = row["fetched_at"]
            if timestamp is not None:
                timestamps.append(timestamp)
            if row["invalid"]:
                line += messages.render("cache.layout")
                if leader and row["repair_revision"]:
                    actions[anchor] = [(messages.render("cache.repair", id=row["id"]),
                                        f"repair:{row['id']}:{row['repair_revision']}")]
            elif timestamp is None:
                line += messages.render("cache.missing")
            elif now - timestamp > ctx.monitor.interval * 2:
                line += messages.render("cache.old")
            if timestamp is not None and (row["invalid"] or now - timestamp > ctx.monitor.interval * 2):
                stale.append(timestamp)
            lines.append(line)
        if stale and len(stale) < len(group):
            lines.append(cache_caption({"fetched_at": min(stale), "stale": True},
                                       label=messages.render("cache.oldest")))
        else:
            lines.append(cache_caption({"fetched_at": max(timestamps, default=None), "stale": bool(stale)}))
        if timestamps and len(timestamps) != len(group):
            lines.append(messages.render("cache.partial"))
        lines.append("")
    await send_view(message, ctx.db, lines if rows else [messages.render("replies.no_sheets")],
                    admin=bool(actions), actions=actions or None)
