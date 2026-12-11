"""Birthday imports, durable scheduling, privacy, and Telegram interactions."""

import io
import sqlite3
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, Chat, Document, Message, Update, User
from openpyxl import Workbook

from gradebot.birthdays import Birthday, BirthdayError, parse_birthdays
from gradebot.bot import create_router
from gradebot.db import Database
from gradebot.monitor import Monitor
from gradebot.schema import SCHEMA_VERSION

MOSCOW = ZoneInfo("Europe/Moscow")


def excel(rows, *, second_sheet=False):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    if second_sheet:
        workbook.create_sheet().append(["Other", "Data"])
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def now(month=12, day=3, hour=9, year=2026):
    return datetime(year, month, day, hour, tzinfo=MOSCOW)


@pytest.mark.parametrize("header", ["ФИО", "Фамилия Имя"])
def test_excel_dates_header_optional_and_normalization(header):
    entries, skipped = parse_birthdays(excel([
        [header, "Дата рождения "],
        ["  Иванов  Иван ", datetime(2001, 12, 8)],
        ["Петров Пётр", "29.02"],
        [None, None],
        ["Сидоров Сидор", "2000-01-01"],
    ]), "birthdays.XLSX")
    assert entries == [Birthday("Иванов Иван", 12, 8), Birthday("Петров Пётр", 2, 29),
                       Birthday("Сидоров Сидор", 1, 1)]
    assert skipped == []
    entries, _ = parse_birthdays(excel([["Иванов Иван", "08.12.2001"]]), "b.xlsx")
    assert entries[0].day == 8


def test_missing_date_reports_actual_data_row_after_header():
    entries, skipped = parse_birthdays(excel([["Фамилия Имя", "Дата рождения"], ["Иванов Иван", "01.01"],
                                              ["Петров Пётр", None]]), "b.xlsx")
    assert entries == [Birthday("Иванов Иван", 1, 1)]
    assert skipped == [3]


@pytest.mark.parametrize("rows", [
    [["Иванов Иван", "31.02"]],
    [["Иванов Иван", "29.02.2001"]],
    [["Иванов Иван", "12/08/2000"]],
    [["Иванов Иван", 12345]],
    [["Иванов Иван", "=TODAY()"]],
    [["Иванов Иван", None]],
    [[None, "08.12"]],
    [["Иванов", "08.12"]],
    [["Иванов Иван", "08.12", "extra"]],
    [["Петров Пётр", "01.01"], ["петров петр", "02.02"]],
    [["ФИО", "Дата рождения"]],
    [],
])
def test_invalid_roster_rejected_entirely(rows):
    with pytest.raises(BirthdayError):
        parse_birthdays(excel(rows), "b.xlsx")


def test_bad_files_and_multiple_sheets():
    for content, filename in [(b"broken", "b.xlsx"), (b"broken", "b.xls"),
                              (excel([["Иванов Иван", "01.01"]], second_sheet=True), "b.xlsx"),
                              (b"x" * (5 * 1024 * 1024 + 1), "b.xlsx"), (b"", "b.xlsx"),
                              (b"text", "b.csv")]:
        with pytest.raises(BirthdayError):
            parse_birthdays(content, filename)


@pytest.fixture
def roster(tmp_path):
    db = Database(str(tmp_path / "test.sqlite3"))
    db.register(1, "Иванов Иван")
    db.register(2, "Петров Пётр")
    db.register(3, "Сидоров Сидор")
    yield db
    db.close()


def test_absent_roster_and_0900_boundary(roster):
    db = roster
    assert db.enqueue_birthdays(now()) == 0
    db.replace_birthdays([Birthday("Иванов Иван", 12, 8)])
    assert db.enqueue_birthdays(now(hour=8)) == 0
    assert db.enqueue_birthdays(now()) == 2
    assert {row["user_id"] for row in db.all("SELECT * FROM outbox")} == {2, 3}
    assert db.enqueue_birthdays(now(hour=20)) == 0
    assert db.enqueue_birthdays(now(day=4)) == 0
    assert not db.all("SELECT 1 FROM outbox WHERE status='pending'")


def test_default_day_before_reminder_is_independent_and_never_sent_to_birthday_owner(roster):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 8)])
    assert db.enqueue_birthdays(now(day=7, hour=8)) == 0
    assert db.enqueue_birthdays(now(day=7)) == 2
    assert db.enqueue_birthdays(now(day=7, hour=14)) == 0
    assert {(row["kind"], row["recipient"]) for row in db.all("SELECT * FROM birthday_events")} == {
        ("birthday_short", 2), ("birthday_short", 3),
    }
    db.toggle_birthday_reminder(2, "short")
    assert db.enqueue_birthdays(now(day=7, hour=14)) == 0
    assert [row["user_id"] for row in db.all("SELECT * FROM outbox WHERE status='pending'")] == [3]
    assert db.enqueue_birthdays(now(day=8)) == 3


def test_custom_reminder_intervals_and_disabled_types(roster):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 8)])
    db.set_birthday_reminder_interval(2, "days", 7)
    db.set_birthday_reminder_interval(2, "hours", 2)
    db.toggle_birthday_reminder(2, "today")
    db.toggle_birthday_reminder(3, "early")
    db.toggle_birthday_reminder(3, "short")
    assert db.enqueue_birthdays(now(day=1)) == 1
    assert db.enqueue_birthdays(now(day=3)) == 0
    assert db.enqueue_birthdays(now(day=7)) == 0
    assert db.enqueue_birthdays(now(day=8, hour=6)) == 0
    assert db.enqueue_birthdays(now(day=8, hour=7)) == 1
    assert db.enqueue_birthdays(now(day=8)) == 2
    assert {(row["kind"], row["recipient"]) for row in db.all("SELECT * FROM birthday_events")} == {
        ("birthday_soon", 2), ("birthday_short", 2), ("birthday_today", 3), ("birthday_greeting", 1),
    }


def test_multiple_birthdays_exclude_each_owner_and_greet_each_once(roster):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3), Birthday("Петров Пётр", 12, 3)])
    assert db.enqueue_birthdays(now()) == 6
    events = db.all("SELECT * FROM birthday_events")
    assert len([row for row in events if row["kind"] == "birthday_greeting"]) == 2
    for row in events:
        own = row["name_key"] == ("иванов иван" if row["recipient"] == 1 else "петров петр")
        assert (row["kind"] == "birthday_greeting") == (own and row["recipient"] != 3)
    assert db.enqueue_birthdays(now()) == 0


def test_privacy_independent_and_replacement_preserves_choices(roster):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3)])
    assert db.enqueue_birthdays(now()) == 3
    assert not db.toggle_birthday_preference(1, "public")
    assert db.birthday_preferences(1) == (False, True)
    assert db.enqueue_birthdays(now()) == 1
    assert db.all("SELECT kind FROM outbox")[0]["kind"] == "birthday_greeting"
    assert not db.toggle_birthday_preference(1, "greeting")
    assert db.enqueue_birthdays(now()) == 0
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3)])
    assert db.birthday_preferences(1) == (False, False)
    assert db.enqueue_birthdays(now()) == 0
    assert db.toggle_birthday_preference(1, "public")
    assert db.enqueue_birthdays(now()) == 2
    db.replace_birthdays([])
    assert db.birthday_count() == 0
    assert not db.all("SELECT 1 FROM outbox WHERE status='pending'")


def test_replacement_and_restart_do_not_duplicate_delivered_messages(roster):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3)])
    db.enqueue_birthdays(now())
    db.execute("UPDATE outbox SET status='sent'")
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3)])
    assert db.enqueue_birthdays(now()) == 0
    path = db.all("PRAGMA database_list")[0]["file"]
    reopened = Database(path)
    try:
        assert reopened.enqueue_birthdays(now()) == 0
        assert reopened.all("PRAGMA foreign_key_check") == []
    finally:
        reopened.close()


def test_cross_year_and_february_29(roster):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 1, 2)])
    assert db.enqueue_birthdays(now(month=12, day=28)) == 2
    assert {r["occurrence"] for r in db.all("SELECT * FROM birthday_events")} == {"2027-01-02"}
    db.replace_birthdays([Birthday("Иванов Иван", 2, 29)])
    assert db.enqueue_birthdays(now(month=2, day=23, year=2027)) == 2
    assert db.enqueue_birthdays(now(month=2, day=28, year=2027)) == 3
    assert db.enqueue_birthdays(now(month=2, day=24, year=2028)) == 2
    assert db.enqueue_birthdays(now(month=2, day=28, year=2028)) == 2
    assert db.enqueue_birthdays(now(month=2, day=29, year=2028)) == 3


def test_atomic_outbox_and_ledger_on_queue_failure(roster, monkeypatch):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3)])
    queue = db.queue
    calls = 0

    def failing_queue(*args, **kwargs):
        nonlocal calls
        calls += 1
        identifier = queue(*args, **kwargs)
        if calls == 2:
            raise RuntimeError("Simulated interruption")
        return identifier

    monkeypatch.setattr(db, "queue", failing_queue)
    with pytest.raises(RuntimeError):
        db.enqueue_birthdays(now())
    assert not db.all("SELECT * FROM outbox")
    assert not db.all("SELECT * FROM birthday_events")
    assert not db.all("SELECT * FROM views")


def test_delivery_rechecks_privacy_identity_and_expiration(roster):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3)])
    db.enqueue_birthdays(now())
    items = db.all("SELECT * FROM outbox")
    assert all(db.birthday_delivery_allowed(item["id"], date(2026, 12, 3)) for item in items)
    assert not any(db.birthday_delivery_allowed(item["id"], date(2026, 12, 4)) for item in items)
    db.toggle_birthday_preference(1, "public")
    assert not any(db.birthday_delivery_allowed(item["id"], date(2026, 12, 3)) for item in items)
    assert db.enqueue_birthdays(now()) == 1
    db.change_name(1, "Новый Человек")
    assert not db.all("SELECT 1 FROM outbox WHERE status='pending'")


def test_deleted_outbox_ids_do_not_alias_old_ledger_entries(roster):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3)])
    db.enqueue_birthdays(now())
    db.execute("DELETE FROM outbox")
    assert all(r["outbox_id"] is None for r in db.all("SELECT * FROM birthday_events"))
    assert db.enqueue_birthdays(now()) == 0


def test_v2_database_migration(tmp_path):
    path = tmp_path / "old.sqlite3"
    db = Database(str(path))
    db.register(1, "Иванов Иван")
    db.close()
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            DROP TRIGGER mcp_profile_name_changed;
            DROP TABLE mcp_used_refresh;
            DROP TABLE mcp_connections;
            DROP TABLE mcp_requests;
            DROP TABLE birthday_events;
            DROP TABLE birthdays;
            ALTER TABLE name_requests DROP COLUMN decision_token;
            ALTER TABLE users DROP COLUMN birthday_public;
            ALTER TABLE users DROP COLUMN birthday_greeting;
            ALTER TABLE users DROP COLUMN reminder_early;
            ALTER TABLE users DROP COLUMN reminder_short;
            ALTER TABLE users DROP COLUMN reminder_today;
            ALTER TABLE users DROP COLUMN reminder_days;
            ALTER TABLE users DROP COLUMN reminder_hours;
            PRAGMA user_version=2;
        """)
    reopened = Database(str(path))
    try:
        assert reopened.birthday_preferences(1) == (True, True)
        assert reopened.birthday_count() == 0
        assert reopened.all("PRAGMA user_version")[0][0] == SCHEMA_VERSION
        assert tuple(reopened.birthday_reminders(1)) == (1, 1, 1, 5, 24)
    finally:
        reopened.close()


async def test_import_confirm_permissions_and_preferences(roster):
    db = roster
    db.execute("INSERT INTO settings VALUES('admin','999')")
    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijk")
    bot.session = AsyncMock()
    bot.download = AsyncMock(return_value=io.BytesIO(excel([["Иванов Иван", "08.12"], ["Петров Пётр", None]])))
    monitor = Monitor(db, None, bot)
    dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
    dispatcher.include_router(create_router(db, monitor))

    async def send(user_id=999, text=None, document=None):
        message = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=user_id, type="private"),
                          from_user=User(id=user_id, is_bot=False, first_name="Test"),
                          text=text, document=document)
        await dispatcher.feed_update(bot, Update(update_id=1, message=message))

    async def click(data, user_id=999):
        message = Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=user_id, type="private"))
        callback = CallbackQuery(id="q", from_user=User(id=user_id, is_bot=False, first_name="Test"),
                                 chat_instance="x", data=data, message=message)
        await dispatcher.feed_update(bot, Update(update_id=2, callback_query=callback))

    await send(user_id=1, text="/birthdays")
    bot.download.assert_not_called()
    await send(text="/birthdays")
    document = Document(file_id="file", file_unique_id="unique", file_name="b.xlsx", file_size=100)
    await send(document=document)
    assert db.birthday_count() == 0
    review = bot.session.await_args_list[-1].args[1]
    assert review.text == "Найдено строк: 1\nПропущено строк без даты рождения: 1"
    assert [button.text for button in review.reply_markup.inline_keyboard[0]] == ["Сохранить", "Отмена"]
    context = dispatcher.fsm.get_context(bot=bot, chat_id=999, user_id=999)
    token = (await context.get_data())["birthday_token"]
    await click(f"bday_save:{token}", user_id=1)
    assert db.birthday_count() == 0
    await click(f"bday_save:{token}")
    assert db.birthday_count() == 1
    await click(f"bday_delete:{token}")
    assert db.birthday_count() == 1
    await send(user_id=1, text="/settings")
    await click("settings:public", user_id=1)
    assert db.birthday_preferences(1) == (False, True)
    await send(text="/birthdays")
    bot.download = AsyncMock(return_value=io.BytesIO(excel([["Иванов Иван", "31.02"]])))
    await send(document=document)
    assert db.birthday_count() == 1
    assert await context.get_state() == "Dialog:birthday_file"
    token = (await context.get_data())["birthday_token"]
    await click(f"bday_delete:{token}")
    assert db.birthday_count() == 0
    await bot.session.close()


async def test_delivery_uses_existing_html_outbox(roster, monkeypatch):
    db = roster
    db.replace_birthdays([Birthday("Иванов Иван", 12, 3)])
    db.enqueue_birthdays(now())
    original = db.birthday_delivery_allowed
    monkeypatch.setattr(db, "birthday_delivery_allowed", lambda identifier: original(identifier, date(2026, 12, 3)))
    bot = AsyncMock()
    monitor = Monitor(db, None, bot)
    await monitor.deliver()
    assert bot.send_message.await_count == 3
    assert all(call.kwargs["parse_mode"] == "HTML" for call in bot.send_message.await_args_list)
    assert db.enqueue_birthdays(now()) == 0
