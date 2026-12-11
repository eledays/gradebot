import secrets
from html import escape
from typing import Any, cast

from aiogram.fsm.context import FSMContext
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..columns import ColumnPickerData, column_picker
from ..messages import messages
from ..selection import selection_button
from ..sheets import (
    Sheet,
    SheetError,
    column_letter,
    valid_name,
)
from .context import BotContext
from .ui import Dialog


def setup_keyboard(data: dict[str, Any]) -> InlineKeyboardMarkup:
    """Build the keyboard for parser setup."""
    prefix = f"sheetcfg:{data['setup_token']}:{data['current_index']}"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=messages.render("replies.setup_next"), callback_data=prefix + ":next"
                )
            ],
            [
                InlineKeyboardButton(text="Исключить столбцы", callback_data=prefix + ":details"),
                InlineKeyboardButton(text="Исправить структуру", callback_data=prefix + ":layout"),
            ],
            [InlineKeyboardButton(text="Пропустить лист", callback_data=prefix + ":skip")],
        ]
    )


async def request_layout(message: Message, state: FSMContext, *, automatic_failure: bool = False) -> None:
    """Ask for header and name column layout."""
    data = await state.get_data()
    await state.set_state(Dialog.sheet_layout)
    key = "replies.setup_manual_layout" if automatic_failure else "replies.setup_edit_layout"
    values = {"tab_name": data["tabs"][data["current_index"]]["name"]} if automatic_failure else {}
    await message.answer(messages.render(key, **values), parse_mode="HTML")


async def show_columns(
    ctx: BotContext, message: Message, state: FSMContext, *, detailed: bool = False
) -> bool:
    """Display grade columns for the current tab."""
    data = await state.get_data()
    try:
        parsed = Sheet(
            data["raw_rows"],
            data["header"],
            tuple(data["columns"]),
            data["header_start"],
            tuple(data["grade_columns"]),
        )
    except SheetError as exc:
        await message.answer(str(exc))
        return False
    if detailed:
        all_columns = Sheet(data["raw_rows"], data["header"], tuple(data["columns"]), data["header_start"])
        await open_column_picker(
            ctx,
            message,
            state,
            all_columns.labels,
            parsed.labels,
            data["tabs"][data["current_index"]]["name"],
        )
        return True
    await state.update_data(column_token=None)
    tab = data["tabs"][data["current_index"]]
    headers = (
        str(data["header"])
        if data["header_start"] == data["header"]
        else (f"{data['header_start']}–{data['header']}")
    )
    names = ", ".join(column_letter(i) for i in data["columns"])
    lines = [
        messages.render(
            "replies.setup_preview",
            index=len(data["configured"]) + 1,
            total=len(data["selected"]),
            tab_name=tab["name"],
            names=names,
            headers=headers,
            count=len(parsed.labels),
        )
    ]
    sample = next(
        (
            row
            for row in parsed.rows[parsed.header_row :]
            if valid_name(" ".join(row[i - 1] if i <= len(row) else "" for i in parsed.name_columns))
        ),
        None,
    )
    for column, label in list(parsed.labels.items())[:3]:
        value = " ".join(sample[column - 1].split()) if sample is not None and column <= len(sample) else ""
        preview = (value[:60] + ("…" if len(value) > 60 else "")) if value else "пусто"
        lines.append(
            f"- {escape(label[:170])}: {escape(preview)}"
            if sample is not None
            else f"- {escape(label[:170])}"
        )
    if sample is None:
        lines.append("Нет строки с ФИО для примера значений")
    if len(parsed.labels) > 3:
        lines.append(f"… и ещё {len(parsed.labels) - 3}")
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=setup_keyboard(data))
    return True


async def open_column_picker(
    ctx: BotContext,
    message: Message,
    state: FSMContext,
    labels: dict[int, str],
    selected: dict[int, str],
    title: str,
) -> None:
    """Show selectable grade columns."""
    await state.update_data(
        column_labels=labels,
        column_selected=list(selected),
        column_page=0,
        column_title=title,
        column_token=secrets.token_hex(8),
    )
    data = cast(ColumnPickerData, await state.get_data())

    async def send(icon: str | None) -> Any:
        text, markup = column_picker(data, check_emoji_id=icon)
        return await message.answer(text, parse_mode="HTML", reply_markup=markup)

    await ctx.with_selection_icon(message.bot, send)


def proposal_picker(
    identifier: int, data: dict[str, Any], page: int = 0, *, check_emoji_id: str | None = None
) -> InlineKeyboardMarkup:
    """Build the keyboard for selecting proposal tabs."""
    tabs, selected = data["tabs"], set(data["selected"])
    rows = [
        [
            selection_button(
                tab["name"][:50], f"ptabs:{identifier}:{i}", i in selected, check_emoji_id=check_emoji_id
            )
        ]
        for i, tab in enumerate(tabs)
        if page * 15 <= i < (page + 1) * 15
    ]
    pages = (len(tabs) + 14) // 15
    if pages > 1:
        rows.append(
            [
                InlineKeyboardButton(text=str(p + 1), callback_data=f"ppage:{identifier}:{p}")
                for p in range(max(0, page - 2), min(pages, page + 3))
            ]
        )
    rows.extend(
        [
            [
                InlineKeyboardButton(
                    text="Снять выделение" if len(selected) == len(tabs) else "Выбрать все",
                    callback_data=f"ptabs:{identifier}:all",
                )
            ],
            [
                InlineKeyboardButton(
                    text=messages.render("replies.setup_next"), callback_data=f"configure:{identifier}"
                ),
                InlineKeyboardButton(text="Отклонить", callback_data=f"reject:{identifier}"),
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
