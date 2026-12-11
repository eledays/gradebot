"""Telegram conversation states. Their names are used in aiogram state filters."""

from aiogram.fsm.state import State, StatesGroup


class Dialog(StatesGroup):
    reminder_interval = State()
    birthday_file = State()
    birthday_review = State()
    admin_name = State()
    requested_name = State()
    revoke = State()
    revoke_confirm = State()
    remove_confirm = State()
    remove_table_confirm = State()
    title = State()
    link = State()
    sheet_selection = State()
    sheet_layout = State()
    sheet_columns = State()
    sheet_retry = State()
    workbook_confirm = State()
    edit_columns = State()
    columns_id = State()
    subject_id = State()
    addtab_id = State()
    remove = State()
    remove_table_id = State()
