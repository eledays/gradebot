import json
import re
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from gradebot.birthdays import Birthday, parse_birthdays
from gradebot.bot import create_router
from gradebot.db import Database
from gradebot.monitor import Monitor
from gradebot.presentation import create_view, view_markup
from gradebot.sheets import Sheet


@pytest.fixture
def app(tmp_path, request):
    db = Database(str(tmp_path / "access.sqlite3"))
    db.execute("INSERT INTO settings VALUES('admin','999')")
    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    bot.session = AsyncMock()
    monitor = Monitor(db, None, bot)
    dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
    from gradebot.groups import Groups
    from gradebot.monitor import GroupMonitors

    groups = Groups(db) if getattr(request, "param", False) else None
    dispatcher.include_router(create_router(db, monitor, "group_admin", groups=groups, monitors=GroupMonitors(monitor)))

    class App:
        async def send(self, text=None, user_id=999, username=None, shared=None, contact=None):
            message = Message(
                message_id=1,
                date=datetime.now(UTC),
                chat=Chat(id=user_id, type="private"),
                from_user=User(id=user_id, is_bot=False, first_name="Test", username=username),
                text=text,
                users_shared=shared,
                contact=contact,
            )
            await dispatcher.feed_update(bot, Update(update_id=1, message=message))

        async def confirmed(self, text: str, user_id: int = 999) -> None:
            """Submit a private action and use its actual one-time confirmation."""
            await self.send(text, user_id)
            button = self.last_message_to(user_id).reply_markup.inline_keyboard[0][0]
            assert button.callback_data.startswith("cohort:yes:")
            await self.click(button.callback_data, user_id)

        async def click(self, value, user_id=999):
            callback = CallbackQuery(
                id="test",
                from_user=User(id=user_id, is_bot=False, first_name="Test"),
                chat_instance="test",
                data=value,
                message=Message(
                    message_id=1,
                    date=datetime.now(UTC),
                    chat=Chat(id=user_id, type="private"),
                    text="Подтверждение",
                ),
            )
            await dispatcher.feed_update(bot, Update(update_id=1, callback_query=callback))

        async def state(self, user_id=999):
            return await self.context(user_id).get_state()

        def context(self, user_id=999):
            return dispatcher.fsm.get_context(bot=bot, chat_id=user_id, user_id=user_id)

        def last_message_to(self, user: int) -> object:
            """Find a specific recipient independently of delivery order."""
            return next(call.args[1] for call in reversed(bot.session.await_args_list)
                        if getattr(call.args[1], "chat_id", None) == user)

        def replies(self):
            return [
                call.args[1].text for call in bot.session.await_args_list if hasattr(call.args[1], "text")
            ]

    instance = App()
    instance.db, instance.bot, instance.monitor = db, bot, monitor
    instance.dispatcher = dispatcher
    instance.groups = groups
    yield instance
    if groups:
        groups.close()
    db.close()


@pytest.mark.parametrize("text", ["/grades", "/tables", "/help", "/suggest", "/members", "/name", "Мои оценки"])
async def test_outsider_cannot_read_private_data(app, text):
    await app.send(text, 123, "ivanov")
    assert "Доступ закрыт" in app.replies()[-1]
    assert not app.db.all("SELECT * FROM users")


async def test_invitation_registration_and_safe_welcome(app):
    token = app.db.create_invitation()
    await app.send(f"/start {token}", 123, "ivanov")
    assert "отправь ФИО" in app.replies()[-1]
    await app.send("Иванов <Иван>", 123)
    assert "Нужно 2–3 полных слова" in app.replies()[-1]
    await app.send("Иванов Иван", 123)
    assert app.db.authorized(123)
    assert app.db.user_name(123) == "Иванов Иван"
    assert any("Добро пожаловать, Иван!" in reply for reply in app.replies())


async def test_invalid_invitation_and_cancel(app):
    await app.send("/start invalid", 123)
    assert "Ссылка недействительна" in app.replies()[-1]
    token = app.db.create_invitation()
    await app.send(f"/start {token}", 123)
    assert app.db.has_join_draft(123)
    await app.send("/cancel", 123)
    assert not app.db.has_join_draft(123)
    assert not app.db.authorized(123)


async def test_start_without_invitation_explains_restricted_access(app):
    await app.send("/start", 123)
    assert "Доступ к боту ограничен" in app.replies()[-1]
    assert "@group_admin" in app.replies()[-1]
    assert not app.db.authorized(123)
    assert not app.db.has_join_draft(123)


async def test_name_request_shows_admin_profile_and_both_names(app):
    app.db.register(123, "Иванов Иван")
    await app.send("/name", 123, username="ivanov")
    await app.send("Петров Петр", 123, username="ivanov")
    method = app.last_message_to(999)
    assert method.chat_id == 999
    assert method.parse_mode == "HTML"
    assert "Иванов Иван" in method.text
    assert "Петров Петр" in method.text
    assert "@ivanov" in method.text
    assert "tg://user?id=123" in method.text
    first_button = method.reply_markup.inline_keyboard[0][0].callback_data
    assert first_button.startswith("name_approve:123:")
    await app.send("/name", 123)
    await app.send("Сидоров Семен", 123)
    current_button = app.last_message_to(999).reply_markup.inline_keyboard[0][0].callback_data
    await app.click(first_button)
    assert app.db.member_name(123) == "Иванов Иван"
    assert app.db.name_request(123) == "Сидоров Семен"
    await app.click(current_button)
    assert app.db.member_name(123) == "Сидоров Семен"
    assert app.db.name_request(123) is None


async def test_revocation_clears_private_data_and_blocks_old_pages(app):
    app.db.register(123, "Иванов Иван")
    local_id = app.db.all("SELECT id FROM users WHERE telegram_id=123")[0]["id"]
    with app.db.conn:
        view, _ = create_view(app.db, 123, ["old grades", "x" * 3000, "y" * 3000])
        app.db.queue(123, ["pending grades"])
    await app.send("/revoke")
    await app.send(str(local_id))
    data = await app.context().get_data()
    assert app.db.authorized(123)
    await app.click(f"revoke:{data['token']}")
    assert not app.db.authorized(123)
    assert not app.db.all("SELECT * FROM users")
    assert not app.db.all("SELECT * FROM views WHERE owner=123")
    assert not app.db.all("SELECT * FROM outbox WHERE user_id=123")
    app.bot.session.reset_mock()
    await app.click(f"page:{view}:1", 123)
    assert not any(
        call.args[1].__class__.__name__ == "EditMessageText" for call in app.bot.session.await_args_list
    )


@pytest.mark.parametrize("entry", ["Настройки", "/settings", "Уведомления", "/notifications", "/birthday"])
async def test_settings_open_without_changing_preferences(app, entry):
    app.db.register(123, "Иванов Иван")
    await app.send(entry, 123)
    assert app.db.notification_settings(123) == {"grades": True, "public": True, "greeting": True}
    method = app.bot.session.await_args_list[-1].args[1]
    assert [row[0].callback_data for row in method.reply_markup.inline_keyboard] == [
        "settings:grades", "settings:public", "settings:greeting", "reminders:open"
    ]


async def test_settings_switches_are_independent_and_update_same_panel(app):
    app.db.register(123, "Иванов Иван")
    app.db.register(456, "Петров Пётр")
    app.bot.get_sticker_set = AsyncMock(return_value=SimpleNamespace(stickers=[
        SimpleNamespace(emoji="✅", custom_emoji_id="12345"),
    ]))
    await app.send("/settings", 123)
    app.bot.get_sticker_set.assert_awaited_once_with("TgAndroidIcons")
    initial_panel = app.bot.session.await_args_list[-1].args[1]
    assert all(row[0].icon_custom_emoji_id == "12345" for row in initial_panel.reply_markup.inline_keyboard[:3])
    for key in ["grades", "public", "greeting"]:
        app.bot.session.reset_mock()
        await app.click(f"settings:{key}", 123)
        methods = [call.args[1] for call in app.bot.session.await_args_list]
        assert not any(method.__class__.__name__ == "SendMessage" for method in methods)
        panel = next(method for method in methods if method.__class__.__name__ == "EditMessageText")
        button = next(row[0] for row in panel.reply_markup.inline_keyboard if row[0].callback_data == f"settings:{key}")
        assert button.icon_custom_emoji_id is None
        assert button.text[0].isalpha()
        assert app.db.notification_settings(456) == {"grades": True, "public": True, "greeting": True}
    assert app.db.notification_settings(123) == {"grades": False, "public": False, "greeting": False}
    await app.click("settings:grades", 123)
    assert app.db.notification_settings(123) == {"grades": True, "public": False, "greeting": False}


async def test_settings_require_registration_and_private_chat(app):
    app.db.grant_members([(123, "", "Иванов Иван")])
    await app.send("/settings", 123)
    assert "Открой /start" in app.replies()[-1]
    await app.click("settings:public", 123)
    assert app.db.notification_settings(123) is None
    app.db.register(123, "Иванов Иван")
    message = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=-1, type="group"),
                      from_user=User(id=123, is_bot=False, first_name="Test"), text="/settings")
    await app.dispatcher.feed_update(app.bot, Update(update_id=1, message=message))
    assert "личный чат" in app.replies()[-1]


async def test_reminder_settings_edit_interval_and_toggle_types_independently(app):
    app.db.register(123, "Иванов Иван")
    await app.click("reminders:open", 123)
    assert "Напоминания о днях рождения" in app.replies()[-1]
    await app.click("reminders:hours", 123)
    await app.send("73", 123)
    assert await app.state(123) == "Dialog:reminder_interval"
    await app.send("12", 123)
    assert await app.state(123) is None
    await app.click("reminders:days", 123)
    await app.send("7", 123)
    await app.click("reminders:short", 123)
    await app.click("reminders:today", 123)
    await app.click("reminders:back", 123)
    assert app.replies()[-1] == "<b>Настройки</b>"
    assert tuple(app.db.birthday_reminders(123)) == (1, 0, 0, 7, 12)
    assert app.db.birthday_preferences(123) == (True, True)


async def test_upcoming_birthdays_send_five_and_attach_full_visible_roster(app, monkeypatch):
    app.db.register(123, "Иванов Иван")
    app.db.register(456, "Петров Пётр")
    app.db.toggle_birthday_preference(456, "public")
    app.db.toggle_birthday_preference(123, "public")
    visible = [Birthday("Иванов Иван", 12, 31), Birthday("Другой Человек", 12, 31),
               Birthday("Первый Студент", 1, 1), Birthday("Второй Студент", 1, 2),
               Birthday("Третий Студент", 1, 11), Birthday("Редкий Юбиляр", 2, 29)]
    app.db.replace_birthdays([*reversed(visible), Birthday("Петров Пётр", 1, 1)])
    monkeypatch.setattr("gradebot.telegram.preferences.datetime", SimpleNamespace(now=lambda tz: datetime(2026, 12, 31, tzinfo=tz)))

    await app.send("/upcoming", 123)

    methods = [call.args[1] for call in app.bot.session.await_args_list]
    assert len(methods) == 1
    document = methods[0]
    assert document.__class__.__name__ == "SendDocument"
    expected = [visible[1], visible[0], *visible[2:]]
    countdowns = ["сегодня", "сегодня", "через 1 день", "через 2 дня", "через 11 дней"]
    assert document.caption.splitlines()[2:] == [f"{item.day:02d}.{item.month:02d} — {item.name} ({countdown})"
                                                  for item, countdown in zip(expected[:5], countdowns, strict=True)]
    entries, skipped = parse_birthdays(document.document.data, document.document.filename)
    assert entries == expected
    assert not skipped


async def test_upcoming_birthdays_without_visible_entries_sends_no_attachment(app):
    app.db.register(123, "Иванов Иван")
    app.db.register(456, "Петров Пётр")
    app.db.toggle_birthday_preference(456, "public")
    for entries in ([], [Birthday("Петров Пётр", 1, 1)]):
        app.db.replace_birthdays(entries)
        app.bot.session.reset_mock()
        await app.send("Ближайшие дни рождения", 123)
        assert app.replies() == ["Нет доступных дат рождения"]


async def test_notification_pause_does_not_send_accumulated_changes(app):
    app.db.register(123, "Иванов Иван")
    app.db.add_sheet(
        "Матан",
        "https://docs.google.com/spreadsheets/d/id/edit",
        1,
        (1,),
        999,
        "approved",
        parsed=Sheet([["ФИО", "С1"], ["Иванов Иван", "5"]]),
    )
    app.db.snapshot(123, 1, {"С1": "5"}, [])
    app.monitor.bot.send_message = AsyncMock()
    app.monitor.fetch = AsyncMock(return_value=Sheet([["ФИО", "С1"], ["Иванов Иван", "4"]]))
    await app.click("settings:grades", 123)
    await app.monitor.scan()
    app.monitor.bot.send_message.assert_not_called()
    assert json.loads(app.db.all("SELECT grades FROM snapshots")[0][0]) == {"С1": "4"}
    await app.click("settings:grades", 123)
    await app.monitor.scan()
    app.monitor.bot.send_message.assert_not_called()


async def test_repeat_start_does_not_consume_new_grade_notifications(app):
    app.db.grant_members([(123, "ivanov", "Иванов Иван")])
    app.db.add_sheet(
        "Матан",
        "https://docs.google.com/spreadsheets/d/id/edit",
        1,
        (1,),
        999,
        "approved",
        parsed=Sheet([["ФИО", "С1"], ["Иванов Иван", "5"]]),
    )
    await app.send("/start", 123)
    with app.db.conn:
        app.db.cache(1, Sheet([["ФИО", "С1"], ["Иванов Иван", "4"]]))
    await app.send("/start", 123)
    assert json.loads(app.db.all("SELECT grades FROM snapshots")[0][0]) == {"С1": "5"}


def test_old_moderation_buttons_never_target_new_sheet_after_restart(tmp_path):
    path = str(tmp_path / "ids.sqlite3")
    db = Database(path)
    db.execute("INSERT INTO settings VALUES('admin','999')")
    first = db.add_sheet(
        "Старая", "https://docs.google.com/spreadsheets/d/first/edit", 1, (1,), 123, "pending", notify=True
    )
    view = db.all("SELECT view_id FROM outbox")[0][0]
    db.execute("DELETE FROM sheets WHERE id=?", (first,))
    db.close()
    db = Database(path)
    try:
        second = db.add_sheet(
            "Новая", "https://docs.google.com/spreadsheets/d/second/edit", 1, (1,), 123, "pending"
        )
        assert second > first
        assert view_markup(db, view) is None
    finally:
        db.close()


def test_legacy_self_registered_users_do_not_receive_access(tmp_path):
    path = str(tmp_path / "legacy.sqlite3")
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE users(id INTEGER PRIMARY KEY,name TEXT NOT NULL); "
        "INSERT INTO users VALUES(123,'Иванов Иван');"
    )
    connection.close()
    db = Database(path)
    try:
        assert not db.authorized(123)
        assert not db.activate(123)
        assert db.all("SELECT name FROM users")[0][0] == "Иванов Иван"
    finally:
        db.close()


async def test_deleting_last_sheet_offers_to_remove_or_keep_workbook(app):
    sheet_id = app.db.add_sheet(
        "Матан", "https://docs.google.com/spreadsheets/d/id/edit", 1, (1,), 999, "approved"
    )
    await app.send("Удалить лист")
    method = app.bot.session.await_args.args[1]
    assert f"#{sheet_id}: Матан" in method.text
    assert method.reply_markup is None
    await app.send(str(sheet_id))
    assert app.db.all("SELECT * FROM sheets")
    data = await app.context().get_data()
    await app.click(f"remove:{data['token']}")
    assert not app.db.all("SELECT * FROM sheets")
    assert app.db.all("SELECT * FROM workbooks")
    assert "Последний лист удалён" in app.replies()[-1]
    data = await app.context().get_data()
    await app.click(f"dismiss:{data['token']}")
    assert "Таблица оставлена" in app.replies()[-1]
    assert app.db.all("SELECT * FROM workbooks")
    await app.send("/addtab")
    assert "#1: Матан" in app.replies()[-1]
    await app.send("Удалить лист")
    assert app.replies()[-1] == "Листов пока нет"


async def test_last_sheet_offer_can_remove_empty_workbook(app):
    sheet_id = app.db.add_sheet(
        "Матан", "https://docs.google.com/spreadsheets/d/id/edit", 1, (1,), 999, "approved"
    )
    await app.send("/remove")
    await app.send(str(sheet_id))
    data = await app.context().get_data()
    await app.click(f"remove:{data['token']}")
    data = await app.context().get_data()
    await app.click(f"remove_table:{data['token']}")
    assert not app.db.all("SELECT * FROM sheets")
    assert not app.db.all("SELECT * FROM workbooks")
    assert "Таблица удалена" in app.replies()[-1]


async def test_remove_table_deletes_all_its_sheets_and_related_rows(app):
    app.db.register(123, "Иванов Иван")
    base = "https://docs.google.com/spreadsheets/d/algebra/edit#gid="
    first = app.db.add_sheet("Алгебра & КР - Первый", base + "1", 1, (1,), 999, "approved",
                             parsed=Sheet([["ФИО", "Оценка"], ["Иванов Иван", "5"]]))
    second = app.db.add_sheet("Алгебра & КР - Второй", base + "2", 1, (1,), 999, "approved")
    other = app.db.add_sheet("История", "https://docs.google.com/spreadsheets/d/history/edit",
                             1, (1,), 999, "approved")
    workbook_id = app.db.all("SELECT workbook_id FROM sheets WHERE id=?", (first,))[0][0]
    app.db.snapshot(123, first, {"Оценка": "5"}, [])
    with app.db.conn:
        app.db.remember_workbook(base + "1", [
            {"name": "Первый", "url": base + "1"}, {"name": "Второй", "url": base + "2"}
        ])
    await app.send("/removetable")
    preview = app.replies()[-1]
    assert f"#{workbook_id}: Алгебра &amp; КР" in preview
    assert "Первый" not in preview and "Второй" not in preview
    await app.send(str(workbook_id))
    prompt = app.bot.session.await_args.args[1]
    assert prompt.parse_mode == "HTML"
    assert "Алгебра &amp; КР" in prompt.text and "листов: 2" in prompt.text
    data = await app.context().get_data()
    await app.click(f"remove_table:{data['token']}")
    assert not app.db.all("SELECT * FROM workbooks WHERE id=?", (workbook_id,))
    assert not app.db.all("SELECT * FROM sheets WHERE id IN (?,?)", (first, second))
    assert app.db.all("SELECT id FROM sheets WHERE id=?", (other,))
    assert not app.db.all("SELECT * FROM snapshots WHERE sheet_id=?", (first,))
    assert not app.db.all("SELECT * FROM sheet_cache WHERE sheet_id=?", (first,))
    assert not app.db.all("SELECT * FROM workbook_watch WHERE url LIKE '%algebra%'")
    assert app.db.all("PRAGMA foreign_key_check") == []
    assert app.replies()[-1] == "Таблица удалена. Удалено листов: 2"


async def test_remove_table_confirmation_rejects_changed_sheet_set(app):
    first = app.db.add_sheet("Матан", "https://docs.google.com/spreadsheets/d/book/edit#gid=1",
                             1, (1,), 999, "approved")
    workbook_id = app.db.all("SELECT workbook_id FROM sheets WHERE id=?", (first,))[0][0]
    await app.send("/removetable")
    await app.send(str(workbook_id))
    data = await app.context().get_data()
    app.db.add_sheet("Матан - Второй", "https://docs.google.com/spreadsheets/d/book/edit#gid=2",
                     1, (1,), 999, "approved")
    await app.click(f"remove_table:{data['token']}")
    assert "Состав таблицы изменился" in app.replies()[-1]
    assert len(app.db.all("SELECT id FROM sheets WHERE workbook_id=?", (workbook_id,))) == 2
    assert app.db.all("SELECT id FROM workbooks WHERE id=?", (workbook_id,))


async def test_removing_one_of_two_sheets_keeps_workbook_without_offer(app):
    first = app.db.add_sheet("Алгебра - Первый",
                             "https://docs.google.com/spreadsheets/d/book/edit#gid=1",
                             1, (1,), 999, "approved")
    second = app.db.add_sheet("Алгебра - Второй",
                              "https://docs.google.com/spreadsheets/d/book/edit#gid=2",
                              1, (1,), 999, "approved")
    await app.send("/remove")
    await app.send(str(first))
    data = await app.context().get_data()
    await app.click(f"remove:{data['token']}")
    assert app.replies()[-1] == "Лист удалён"
    assert await app.state() is None
    assert app.db.all("SELECT id FROM sheets WHERE id=?", (second,))
    assert app.db.all("SELECT id FROM workbooks")


async def test_admin_can_revoke_by_id_and_outsider_cannot(app):
    app.db.register(123, "Иванов Иван")
    local_id = app.db.all("SELECT id FROM users WHERE telegram_id=123")[0]["id"]
    await app.send("Пользователи")
    method = app.bot.session.await_args.args[1]
    assert method.reply_markup is None
    await app.send("/revoke", 123)
    assert app.db.authorized(123)
    assert app.replies()[-1] == "Эта команда недоступна"
    await app.send("/revoke")
    assert "Отправь локальный ID пользователя" in app.replies()[-1]
    await app.send("не число")
    assert "числовой ID" in app.replies()[-1]
    await app.send("777")
    assert "Пользователь не найден" in app.replies()[-1]
    await app.send(str(local_id))
    assert app.db.authorized(123)
    data = await app.context().get_data()
    await app.click(f"revoke:{data['token']}")
    assert not app.db.authorized(123)


async def test_members_lists_local_ids_compactly_and_counts_users(app):
    app.db.register(999, "Админ Админ")
    app.db.grant_members([(123, "ivanov", "Иванов Иван"), (456, "", "Петров Петр")])
    app.db.activate(123)
    app.db.activate(456)

    await app.send("/members")

    assert app.replies()[-1] == (
        "<b>Пользователи группы</b>\n\n"
        "#1: Админ Админ - без юзернейма\n"
        "#2: Иванов Иван - @ivanov\n"
        "#3: Петров Петр - без юзернейма\n\n"
        "Всего пользователей: 3"
    )


async def test_rename_uses_local_id_from_members(app):
    app.db.register(999, "Админ Админ")
    app.db.register(123, "Иванов Иван")

    await app.send("/rename 2 Петров Петр")

    assert app.db.member_name(123) == "Петров Петр"
    assert app.db.user_name(123) == "Петров Петр"


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_group_roles_invites_and_help(app) -> None:
    """Simulate global administration, student onboarding and immediate demotion."""
    await app.send("/newgroup БПИ261")
    other = app.groups.stores[2]
    await app.confirmed("/leader 2 101")
    assert other.admin_id() == 101
    await app.send("/start", 101)
    await app.send("Alpha Beta", 101)
    assert other.user_name(101)
    await app.send("/newgroup Third", 101)
    assert len(app.groups.stores) == 2
    await app.send("/start " + other.create_invitation(), 102)
    await app.send("Gamma Delta", 102)
    assert other.authorized(102) and not app.db.authorized(102)
    await app.send("/help", 102)
    assert "БПИ261" in app.replies()[-1] and "tg://user?id=101" in app.replies()[-1]
    await app.send("/start " + app.db.create_invitation(), 102)
    assert not app.db.has_join_draft(102)
    await app.send("/name", 102)
    await app.send("Beta Gamma", 102)
    decision = app.last_message_to(101).reply_markup.inline_keyboard[0][0].callback_data
    await app.click(decision, 999)
    assert other.name_request(102)
    await app.click(decision, 101)
    assert not other.name_request(102)
    await app.confirmed("/global 103")
    await app.send("/users 2", 103)
    assert "102" in app.replies()[-1]
    await app.send("/grades", 103)
    assert not app.groups.membership(103)
    await app.confirmed("/leader 2 102", 103)
    await app.send("/members", 101)
    assert other.admin_id() == 102
    assert "Beta Gamma" not in app.replies()[-1]
    await app.confirmed("/unglobal 103")
    await app.send("/unleader 2", 103)
    assert other.admin_id() == 102


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_guide_navigation_and_live_roles(app) -> None:
    """Check the combined, student and global-only guides and stale topic buttons."""
    await app.send("/help")
    home = app.bot.session.await_args.args[1]
    assert len(home.text.splitlines()) <= 14
    assert "/add" not in home.text and "/leader" not in home.text
    assert {b.callback_data for row in home.reply_markup.inline_keyboard for b in row} == {
        "guide:profile", "guide:students", "guide:sheets", "guide:flow", "guide:commands"
    }
    await app.click("guide:commands")
    commands = app.replies()[-1]
    assert "/leader" in commands and "/invite" in commands and "/subject" in commands
    assert "/migration" not in commands and "/mcp" not in commands
    await app.click("guide:home")
    assert app.replies()[-1] == home.text
    await app.click("guide:students")
    assert "/invite" in app.replies()[-1] and "/remove" not in app.replies()[-1]
    await app.click("guide:home")
    assert app.replies()[-1] == home.text
    await app.confirmed("/global 501")
    await app.send("/help", 501)
    assert "/groups" in app.replies()[-1] and "/grades" not in app.replies()[-1]
    await app.click("guide:commands", 501)
    commands = app.replies()[-1]
    assert "/leader" in commands and "/invite" not in commands and "/grades" not in commands
    await app.click("guide:roles", 501)
    assert "/leader" in app.replies()[-1] and "/edituser" not in app.replies()[-1]
    await app.send("/groups", 501)
    assert "/dropuser" not in app.replies()[-1]
    await app.send("/leader", 501)
    assert "/leader" in app.replies()[-1] and "/unleader" not in app.replies()[-1]
    app.db.register(502, "Alpha Beta")
    await app.confirmed("/leader 1 502", 501)
    await app.send("Студенты", 502)
    assert "Создать ссылку" in {
        b.text for row in app.bot.session.await_args.args[1].reply_markup.keyboard for b in row
    }
    await app.send("Главное меню", 502)
    assert len(app.bot.session.await_args.args[1].reply_markup.keyboard) == 4
    await app.confirmed("/unleader 1", 501)
    await app.click("guide:commands", 502)
    assert app.bot.session.await_args.args[1].show_alert
    await app.click("guide:sheets", 502)
    assert app.bot.session.await_args.args[1].show_alert
    await app.send("/name", 502)
    state = await app.state(502)
    await app.send("/help", 502)
    await app.click("guide:profile", 502)
    assert "/name" in app.replies()[-1] and "/mcp" not in app.replies()[-1]
    assert state and await app.state(502) == state


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_menu_after_name(app: object) -> None:
    """Keep keyboard labels out of name requests."""
    from gradebot.telegram.ui import menu

    app.db.register(123, "Alpha Beta")
    await app.send("/name", 123)
    await app.send(menu().keyboard[0][0].text, 123)
    assert app.db.name_request(123) is None


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_registration_second_link_invalid(app: object) -> None:
    """Reject abandoned registration after a broken second link."""
    other = app.groups.stores[app.groups.save("B")]
    await app.send("/start " + other.create_invitation(), 123)
    await app.send("/start expired", 123)
    await app.send("Alpha Beta", 123)
    assert not other.authorized(123)


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_hidden_after_removal(app: object) -> None:
    """Keep roster privacy after erasure."""
    from datetime import date

    db = app.db
    db.register(123, "Alpha Beta")
    db.register(124, "Gamma Delta")
    db.replace_birthdays([Birthday("Alpha Beta", 4, 1)])
    if db.birthday_preferences(123)[0]:
        db.toggle_birthday_preference(123, "public")
    assert not db.upcoming_birthdays(124, date.today())
    await app.confirmed("/dropuser 1 123")
    assert not db.authorized(123)
    assert not db.upcoming_birthdays(124, date.today())


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_old_proposal_after_transfer(app: object) -> None:
    """Reject both previous-group and legacy moderation buttons."""
    db = app.db
    db.register(123, "Alpha Beta")
    db.set_global(500, True)
    await app.confirmed("/leader 1 123", 500)
    other = app.groups.stores[app.groups.save("B")]
    for store in (db, other):
        store.add_sheet(
            "Demo",
            "https://docs.google.com/spreadsheets/d/demo/edit#gid=1",
            1,
            (1,),
            555,
            "pending",
            notify=False,
        )
    await app.send("/pending", 123)
    buttons = app.bot.session.await_args.args[1].reply_markup.inline_keyboard
    previous = next(b.callback_data for row in buttons for b in row if b.callback_data.startswith("reject:"))
    await app.confirmed("/unleader 1", 500)
    await app.confirmed("/dropuser 1 123", 500)
    await app.confirmed("/leader 2 123", 500)
    await app.send("/start", 123)
    await app.send("Alpha Beta", 123)
    assert other.admin_id() == 123 and len(other.sheets_by_status("pending")) == 1
    await app.click(previous, 123)
    assert len(other.sheets_by_status("pending")) == 1
    await app.click("reject:1", 123)
    assert len(other.sheets_by_status("pending")) == 1
    await app.send("/pending", 123)
    buttons = app.last_message_to(123).reply_markup.inline_keyboard
    current = next(b.callback_data for row in buttons for b in row if b.callback_data.startswith("reject:"))
    await app.click(current, 123)
    assert not other.sheets_by_status("pending")


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_repeat_leader_keeps_alerts(app: object) -> None:
    """Repeated assignments must preserve undelivered alerts."""
    app.db.queue(999, ["demo"], kind="structure", admin=True)
    await app.send("/leader 1 999")
    assert len(app.db.all("SELECT id FROM outbox WHERE kind='structure'")) == 1


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_role_change_while_waiting(app: object) -> None:
    """Recheck authority after waiting for a delivery lock."""
    import asyncio

    app.db.register(999, "Alpha Beta")
    app.db.set_global(500, True)
    sheet = app.db.add_sheet(
        "Demo",
        "https://docs.google.com/spreadsheets/d/demo/edit#gid=1",
        1,
        (1,),
        999,
        "approved",
        notify=False,
    )
    await app.send("/remove")
    await app.send(str(sheet))
    button = app.bot.session.await_args.args[1].reply_markup.inline_keyboard[0][0].callback_data
    waiting = asyncio.Event()

    class Busy(asyncio.Lock):
        async def acquire(self) -> bool:
            """Signal when the operation is blocked behind an in-flight send."""
            if self.locked():
                waiting.set()
            return await super().acquire()

    app.monitor.delivery_lock = Busy()
    async with app.monitor.delivery_lock:
        task = asyncio.create_task(app.click(button))
        await asyncio.wait_for(waiting.wait(), 3)
        await app.confirmed("/unleader 1", 500)
        assert app.db.admin_id() is None
    await task
    assert app.db.sheet(sheet, "approved") is not None


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_name_unreachable_reviewer(app: object) -> None:
    """Recover undelivered name requests after leadership changes."""
    from gradebot.messages import messages

    app.db.register(123, "Alpha Beta")
    await app.send("/name", 123)

    def simulate(bot: object, method: object, **kwargs: object) -> None:
        """Simulate an unreachable reviewer."""
        if getattr(method, "chat_id", None) == 999:
            raise TimeoutError

    app.bot.session.side_effect = simulate
    await app.send("Beta Gamma", 123)
    assert app.db.name_request(123)
    assert app.replies()[-1] == messages.render("replies.name_delivery_failed")
    app.bot.session.side_effect = None
    await app.confirmed("/leader 1 124")
    await app.send("/requests", 124)
    action = app.last_message_to(124).reply_markup.inline_keyboard[0][0].callback_data
    await app.click(action, 124)
    assert app.db.name_request(123) is None


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_global_decision_is_bound_to_actor_profile_and_role(app: object) -> None:
    """Old buttons cannot affect a replacement profile, even with the same Telegram ID."""
    app.db.register(111, "Alpha Beta")
    app.db.set_global(222, True)
    await app.send("/dropuser 1 111")
    assert app.db.authorized(111)
    decision = app.last_message_to(999).reply_markup.inline_keyboard[0][0].callback_data
    await app.click(decision, 222)
    assert app.db.authorized(111)
    await app.confirmed("/dropuser 1 111", 222)
    app.db.register(111, "Alpha Beta")
    await app.click(decision)
    assert app.db.authorized(111)
    await app.send("/blockuser 1 111", 222)
    second = app.last_message_to(222).reply_markup.inline_keyboard[0][0].callback_data
    await app.confirmed("/unglobal 222")
    await app.click(second, 222)
    assert app.db.authorized(111)
    await app.confirmed("/blockuser 1 111")
    assert app.db.blocked(111)
    await app.confirmed("/unblock 1 111")
    assert not app.db.blocked(111)


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_role_confirmation_cancel_and_expiry(app: object, monkeypatch: pytest.MonkeyPatch) -> None:
    """No privilege changes on cancellation, timeout, repeated taps or a competing appointment."""
    from gradebot.telegram import admin_actions

    await app.send("/global 120")
    assert 120 not in app.db.global_ids()
    yes, no = app.last_message_to(999).reply_markup.inline_keyboard[0]
    await app.click(no.callback_data)
    await app.click(yes.callback_data)
    assert 120 not in app.db.global_ids()
    await app.send("/global 120")
    decision = app.last_message_to(999).reply_markup.inline_keyboard[0][0].callback_data
    with monkeypatch.context() as patch:
        patch.setattr(admin_actions, "time", SimpleNamespace(monotonic=lambda: float("inf")))
        await app.click(decision)
    assert 120 not in app.db.global_ids()
    await app.confirmed("/global 120")
    await app.send("/leader 1 321", 120)
    first = app.last_message_to(120).reply_markup.inline_keyboard[0][0].callback_data
    await app.confirmed("/leader 1 322")
    await app.click(first, 120)
    assert app.db.admin_id() == 322
    assert "староста" in app.last_message_to(322).text
    await app.send("/unleader 1", 120)
    button = app.last_message_to(120).reply_markup.inline_keyboard[0][0].callback_data
    await app.send("/cancel", 120)
    await app.click(button, 120)
    assert app.db.admin_id() == 322


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_revoke_link_interrupts_only_its_unfinished_joins(app: object) -> None:
    """A link is invalidated only after its current leader confirms revocation."""
    db = app.db
    token = db.create_invitation()
    await app.send("/start " + token, 120)
    await app.send("/invites")
    invite_list = app.last_message_to(999)
    ask = invite_list.reply_markup.inline_keyboard[0][0].callback_data
    assert token not in ask and token not in invite_list.text
    await app.click(ask)
    confirm = app.last_message_to(999).reply_markup.inline_keyboard[0][0].callback_data
    assert db.invitation_valid(token)
    other = db.create_invitation()
    await app.click(confirm)
    assert not db.has_join_draft(120) and not db.invitation_valid(token)
    assert db.invitation_valid(other)
    await app.click(confirm)
    assert db.invitation_valid(other)


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_group_status_and_search(app: object) -> None:
    """The global directory exposes only operational metrics and rechecks access on page turns."""
    app.groups.save("БПИ261")
    app.db.register(124, "Alpha Beta")
    app.db.queue(124, ["Private"])
    await app.send("/groups бпи")
    assert "БПИ261" in app.replies()[-1] and "Группа 1" not in app.replies()[-1]
    await app.send("/status")
    assert "В очереди 1" in app.replies()[-1] and "Private" not in app.replies()[-1]
    assert "Alpha Beta" not in app.replies()[-1]
    await app.click("directory:status:0", 124)
    assert app.bot.session.await_args.args[1].show_alert


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_global_stats_and_live_group_roster(app: object) -> None:
    """Aggregate all groups, then expose only the selected roster to a current global admin."""
    root = app.db
    group = app.groups.save("БПИ & ПИ")
    other = app.groups.stores[group]
    root.set_global(501, True)
    root.register(124, "Root Member")
    root.grant_members([(125, "", "Inactive Member")])
    root.block(126)
    root.queue(124, ["Private notification"])
    app.groups.assign(group, 502)
    other.register(502, "Group Leader")
    token = other.create_invitation()
    assert other.join(503, "test_user", "Group <Member>", token)
    assert other.begin_join(504, token)
    expired = other.create_invitation()
    assert other.begin_join(505, expired)
    other.execute("UPDATE invitations SET expires_at=0 WHERE token=?", (expired,))
    other.toggle_notifications(503)
    base_url = "https://docs.google.com/spreadsheets/d/book/edit#gid="
    other.add_sheet("Approved", base_url + "1", 1, (1,), 502, "approved")
    other.add_sheet("Pending", base_url + "2", 1, (1,), 502, "pending")

    await app.send("/stats", 501)
    summary = app.last_message_to(501)
    assert "Групп: 2 · Глобальных администраторов: 2" in summary.text
    assert "Подключилось: 3 · Включили уведомления об оценках: 2" in summary.text
    assert "Регистраций в процессе: 1 · Действующих приглашений: 1 · Блокировок: 1" in summary.text
    assert "Таблиц: 1 · Одобренных листов: 1 · На рассмотрении: 1" in summary.text
    assert "Листов устарело или не загружено: 1" in summary.text
    assert "Уведомлений в очереди: 1" in summary.text
    assert "Root Member" not in summary.text and "Private notification" not in summary.text
    await app.send("/users", 501)
    button = app.last_message_to(501).reply_markup.inline_keyboard[1][0]
    assert button.text == "БПИ & ПИ · 2"
    await app.click(button.callback_data, 501)
    detail = app.last_message_to(501)
    assert detail.parse_mode == "HTML"
    assert "БПИ &amp; ПИ" in detail.text and "Group &lt;Member&gt; · @test_user" in detail.text
    assert "Group Leader" in detail.text and "Root Member" not in detail.text
    await app.send(f"/stats {group}", 501)
    assert app.last_message_to(501).text == detail.text
    await app.send(f"/users {group}", 502)
    assert "Доступ закрыт" in app.last_message_to(502).text
    root.set_global(501, False)
    for user in (501, 502):
        await app.click(button.callback_data, user)
        assert app.bot.session.await_args.args[1].show_alert


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_global_stats_paginates_groups_and_members(app: object) -> None:
    """Navigate large directories and rosters without persisting rendered names."""
    for index in range(9):
        group = app.groups.save(f"Test {index}")
    db = app.groups.stores[group]
    for index in range(40):
        db.register(2000 + index, f"Member {index:02} " + "A" * 125)

    await app.send("/users")
    next_page = app.last_message_to(999).reply_markup.inline_keyboard[-1][-1]
    await app.click(next_page.callback_data)
    last_group = app.last_message_to(999).reply_markup.inline_keyboard[-2][0]
    assert last_group.text == "Test 8 · 40"
    await app.click(last_group.callback_data)
    roster = app.last_message_to(999)
    assert len(roster.text) < 4096 and "Member 00" in roster.text and "Member 39" not in roster.text
    await app.click(roster.reply_markup.inline_keyboard[0][-1].callback_data)
    second = app.last_message_to(999)
    assert "Member 00" not in second.text and len(second.text) < 4096
    assert not db.all("SELECT id FROM views")


@pytest.mark.parametrize("app", [True], indirect=True)
async def test_all_commands_by_role(app: object) -> None:
    """Cover optional commands, the Telegram size limit and a group-only leader."""
    from gradebot.telegram.context import BotContext
    from gradebot.telegram.guide import page

    ctx = BotContext(app.db, app.monitor, "", AsyncMock(), groups=app.groups, migration_enabled=True)
    text, keyboard = page(ctx, 999, "commands")
    assert len(text) < 4096
    assert keyboard.inline_keyboard[0][0].callback_data == "guide:home"
    assert set(re.findall(r"(?<!<)/([a-z]+)", text)) == set(
        "start help cancel requests grades subject tables name settings notifications birthday "
        "upcoming suggest layout invite invites members rename revoke birthdays pending add addtab "
        "columns refresh reparse remove removetable groups stats status newgroup groupname leader unleader "
        "global unglobal users edituser dropuser blockuser unblock migration mcp connections".split()
    )
    app.db.set_global(501, True)
    app.db.set_global(999, False)
    text, _ = page(ctx, 999, "commands")
    assert "/addtab" in text and "/groups" not in text and "/migration" not in text
    app.db.register(502, "Test User")
    _, keyboard = page(ctx, 502, "home")
    assert all(b.callback_data != "guide:commands" for row in keyboard.inline_keyboard for b in row)
    assert page(ctx, 502, "commands") is None


@pytest.mark.parametrize("app", [True], indirect=True)
@pytest.mark.parametrize(("argument", "duration"), [("", "24 часа"), (" 21", "21 час"), (" 114", "114 часов")])
async def test_forwardable_invitation(app, argument: str, duration: str) -> None:
    """Send the same active link in the group announcement and the leader's instructions."""
    app.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="demo_bot"))
    await app.send("/invite" + argument)
    announcement, note = app.replies()
    assert announcement.startswith("<b>gradebot — бот")
    assert announcement.endswith("@group_admin")
    assert "<i>(если староста добавит даты рождения)</i>" in announcement
    link = note.split()[-1]
    assert link.startswith("https://t.me/demo_bot?start=")
    assert app.db.invitation_valid(link.split("?start=")[1])
    assert f"<b>Ссылка:</b> {link}" in announcement
    assert note.startswith(f"Ссылка действует {duration}.")
    assert all(call.args[1].parse_mode == "HTML" and call.args[1].link_preview_options.is_disabled
               for call in app.bot.session.await_args_list if hasattr(call.args[1], "text"))
