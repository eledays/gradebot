from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message,
)

from ..messages import messages
from .context import BotContext
from .states import Dialog

STATE_PROMPTS = {
    Dialog.birthday_file.state: "birthdays.file_waiting",
    Dialog.birthday_review.state: "birthdays.review_waiting",
    Dialog.title.state: "replies.add_title_waiting",
    Dialog.link.state: "waiting.link",
    Dialog.remove.state: "replies.remove_id_waiting",
    Dialog.remove_table_id.state: "replies.remove_table_id_waiting",
    Dialog.addtab_id.state: "replies.add_tab_id_waiting",
    Dialog.requested_name.state: "waiting.new_name",
    Dialog.remove_confirm.state: "waiting.confirmation",
    Dialog.remove_table_confirm.state: "waiting.confirmation",
    Dialog.revoke.state: "waiting.member_id",
    Dialog.columns_id.state: "replies.columns_id_waiting",
    Dialog.subject_id.state: "replies.subject_id_waiting",
    Dialog.revoke_confirm.state: "waiting.confirmation",
}


async def text_message(message: Message, ctx: BotContext, state: FSMContext) -> None:
    """Handle the text message interaction."""
    current = await state.get_state()
    key = STATE_PROMPTS.get(current)
    text = messages.render(key) if key else ctx.help_text(message.from_user.id)
    await message.answer(text, parse_mode="HTML")


async def unsupported(message: Message) -> None:
    """Handle the unsupported interaction."""
    await message.answer(messages.render("replies.unsupported_1"))
