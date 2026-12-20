from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    Message,
)

from ..messages import messages
from ..presentation import display_dates
from ..sheets import (
    Sheet,
    SheetError,
    parse_columns,
)
from ..structure import TITLE_SEPARATOR
from . import workbooks
from .context import BotContext, delete_step
from .setup_views import request_layout, show_columns
from .states import Dialog


async def sheet_setup_action(callback: CallbackQuery, ctx: BotContext, state: FSMContext) -> None:
    """Handle the sheet setup action interaction."""
    data = await state.get_data()
    _, token, index, action = callback.data.split(":")
    if callback.from_user.id != ctx.db.admin_id():
        await callback.answer(messages.render("replies.sheet_setup_action_1"), show_alert=True)
        return
    if (
        token != data.get("setup_token")
        or int(index) != data.get("current_index")
        or await state.get_state() != Dialog.sheet_columns.state
    ):
        await callback.answer(messages.render("replies.sheet_setup_action_2"))
        return
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    await delete_step(callback.message)
    if action == "next":
        await accept_current(ctx, callback.message, state)
    elif action == "skip":
        await workbooks.skip_current(ctx, callback.message, state)
    elif action == "layout":
        await request_layout(callback.message, state)
    elif action == "details":
        await show_columns(ctx, callback.message, state, detailed=True)


async def accept_current(ctx: BotContext, message: Message, state: FSMContext) -> None:
    """Validate and store the current tab configuration."""
    data = await state.get_data()
    tab = data["tabs"][data["current_index"]]
    title = (
        data["title"]
        if len(data["tabs"]) == 1 and not data.get("extension_source")
        else f"{data['title']}{TITLE_SEPARATOR}{tab['name']}"
    )
    configured = data["configured"] + [
        {
            "index": data["current_index"],
            "title": title,
            "tab_name": tab["name"],
            "url": tab["url"],
            "header": data["header"],
            "columns": data["columns"],
            "header_start": data["header_start"],
            "grade_columns": data["grade_columns"],
            "rows": data["raw_rows"],
        }
    ]
    await state.update_data(configured=configured)
    await workbooks.configure_next(ctx, message, state)


async def workbook_layout(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the workbook layout interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await state.clear()
        return
    if message.text.strip().casefold() == "пропустить":
        await workbooks.skip_current(ctx, message, state)
        return
    data = await state.get_data()
    try:
        if message.text.strip().casefold() == "по умолчанию":
            headers, names = str(data["header"]), ",".join(str(i) for i in data["columns"])
        else:
            if "|" in message.text or "\n" in message.text:
                raise ValueError
            parts = message.text.strip().split(maxsplit=1)
            if len(parts) != 2:
                raise ValueError
            headers, names = parts
        bounds = headers.strip().split("-")
        if len(bounds) > 2:
            raise ValueError
        start, end = int(bounds[0]), int(bounds[-1])
        if not 1 <= start <= end <= min(100, len(data["raw_rows"]) - 1):
            raise ValueError
        width = max(len(row) for row in data["raw_rows"][start - 1 : end])
        columns = parse_columns(names, width)
        grades = tuple(i for i in range(1, width + 1) if i not in columns)
        await state.update_data(header_start=start, header=end, columns=columns, grade_columns=grades)
        if not await show_columns(ctx, message, state):
            return
    except (ValueError, SheetError):
        await message.answer(messages.render("replies.workbook_layout_1"), parse_mode="HTML")
        return
    await state.set_state(Dialog.sheet_columns)


async def workbook_columns(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the workbook columns interaction."""
    if message.from_user.id != ctx.db.admin_id():
        await state.clear()
        return
    data = await state.get_data()
    text = message.text.strip().casefold()
    if text == "назад":
        await state.set_state(Dialog.sheet_layout)
        await message.answer(messages.render("replies.workbook_columns_1"), parse_mode="HTML")
        return
    if text == "пропустить":
        await workbooks.skip_current(ctx, message, state)
        return
    if text == "готово":
        await accept_current(ctx, message, state)
        return
    width = max(len(row) for row in data["raw_rows"][data["header_start"] - 1 : data["header"]])
    available = set(range(1, width + 1)) - set(data["columns"])
    try:
        if text == "все":
            selected = available
        else:
            action, _, spec = text.partition(" ")
            if spec.startswith("по названию "):
                terms = [term.strip() for term in spec.removeprefix("по названию ").split(",")]
                if not all(terms):
                    raise SheetError("Укажи часть названия: только по названию итог")
                parsed = Sheet(
                    data["raw_rows"],
                    data["header"],
                    tuple(data["columns"]),
                    data["header_start"],
                    tuple(sorted(available)),
                )
                chosen = {
                    i
                    for i, label in parsed.labels.items()
                    if any(term.replace("ё", "е") in (label + " " + display_dates(label)).casefold().replace("ё", "е")
                           for term in terms)
                }
                if not chosen:
                    raise SheetError("Столбцов с таким названием не найдено")
            else:
                chosen = set(parse_columns(spec, width))
            if action == "только":
                selected = chosen
            elif action == "исключить":
                selected = set(data["grade_columns"]) - chosen
            else:
                raise SheetError("Используй «только D,H», «исключить C:F» или «готово»")
        if not selected or not selected <= available:
            raise SheetError("Нужен хотя бы один столбец оценок; столбцы ФИО выбирать нельзя")
        Sheet(
            data["raw_rows"],
            data["header"],
            tuple(data["columns"]),
            data["header_start"],
            tuple(sorted(selected)),
        )
        await state.update_data(grade_columns=sorted(selected))
        await show_columns(ctx, message, state)
    except SheetError as exc:
        await message.answer(str(exc))
