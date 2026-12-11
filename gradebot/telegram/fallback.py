from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message,
)

from ..messages import messages
from .context import BotContext
from .ui import Dialog


async def text_message(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the text message interaction."""
    current = await state.get_state()
    prompts = {
        Dialog.birthday_file.state: messages.render("birthdays.file_waiting"),
        Dialog.birthday_review.state: messages.render("birthdays.review_waiting"),
        Dialog.title.state: messages.render("replies.add_title_waiting"),
        Dialog.link.state: "Жду ссылку на таблицу",
        Dialog.remove.state: messages.render("replies.remove_id_waiting"),
        Dialog.remove_table_id.state: messages.render("replies.remove_table_id_waiting"),
        Dialog.addtab_id.state: messages.render("replies.add_tab_id_waiting"),
        Dialog.requested_name.state: "Введи новое ФИО",
        Dialog.remove_confirm.state: "Жду подтверждение",
        Dialog.remove_table_confirm.state: "Жду подтверждение",
        Dialog.revoke.state: "Отправь ID пользователя из /members",
        Dialog.columns_id.state: messages.render("replies.columns_id_waiting"),
        Dialog.subject_id.state: messages.render("replies.subject_id_waiting"),
        Dialog.revoke_confirm.state: "Жду подтверждение",
    }
    await message.answer(prompts.get(current, ctx.help_text(message.from_user.id)), parse_mode="HTML")


async def unsupported(message: Message) -> None:
    """Handle the unsupported interaction."""
    await message.answer(messages.render("replies.unsupported_1"))
