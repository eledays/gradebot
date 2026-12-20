import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from gradebot.db import Database
from gradebot.monitor import Monitor
from gradebot.sheets import Sheet
from gradebot.structure import header_signature

BASE = "https://docs.google.com/spreadsheets/d/book"


def tabs(*names):
    return [{"name": name, "url": BASE + f"/edit#gid={index}"} for index, name in enumerate(names)]


@pytest.fixture
def setup(tmp_path):
    db = Database(str(tmp_path / "watch.sqlite3"))
    db.execute("INSERT INTO settings VALUES('admin','999')")
    db.register(123, "Иванов Иван")
    parsed = Sheet([["ФИО", "Квиз"], ["Иванов Иван", "5"]])
    db.add_sheet("Матан", tabs("Лист 1")[0]["url"], 1, (1,), 999, "approved", parsed=parsed)
    db.snapshot(123, 1, {"Квиз": "5"}, [])
    monitor = Monitor(db, None, AsyncMock())
    monitor.fetch = AsyncMock(return_value=parsed)
    monitor.discover = AsyncMock(return_value=tabs("Лист 1"))
    yield db, monitor
    db.close()


async def test_new_tabs_are_reported_once_and_discovery_is_per_workbook(setup):
    db, monitor = setup
    db.add_sheet("Другой лист", BASE + "/edit#gid=2", 1, (1,), 999, "approved")
    await monitor.scan()  # Existing workbooks get a silent initial baseline.
    assert monitor.discover.await_count == 1
    assert not db.all("SELECT * FROM outbox WHERE kind='structure'")
    monitor.discover.return_value = tabs("Лист 1", "Новый лист <2>")
    result = await monitor.scan()
    assert result["structure_notifications"] == 1
    alerts = db.all("SELECT * FROM outbox WHERE kind='structure'")
    assert len(alerts) == 1 and alerts[0]["user_id"] == 999
    assert "Новый лист &lt;2&gt;" in alerts[0]["text"]
    assert "/addtab" in alerts[0]["text"]
    assert "через /add" not in alerts[0]["text"].replace("/addtab", "")
    await monitor.scan()
    assert len(db.all("SELECT * FROM outbox WHERE kind='structure'")) == 1


async def test_watch_baseline_survives_database_reopen(setup):
    db, monitor = setup
    await monitor.scan()
    reopened = Database(db.all("PRAGMA database_list")[0]["file"])
    try:
        restarted = Monitor(reopened, None, AsyncMock())
        restarted.discover = AsyncMock(return_value=tabs("Лист 1", "Новый"))
        restarted.fetch = monitor.fetch
        first = await restarted.scan()
        second = await restarted.scan()
        assert first["structure_notifications"] == 1
        assert second["structure_notifications"] == 0
    finally:
        reopened.close()


async def test_header_edit_compared_with_existing_cache_on_first_scan(setup):
    db, monitor = setup
    monitor.fetch.return_value = Sheet([["ФИО", "Экзамен"], ["Иванов Иван", "5"]])
    result = await monitor.scan()
    assert result["structure_notifications"] == 1
    text = db.all("SELECT text FROM outbox WHERE kind='structure'")[0]["text"]
    assert "Обновил настройки листа" in text and "ФИО в A" in text
    assert "/addtab" not in text and "/remove" not in text
    assert result["notifications"] == 0
    assert (await monitor.scan())["structure_notifications"] == 0


async def test_grade_and_student_rows_do_not_trigger_structure_alert(setup):
    db, monitor = setup
    await monitor.scan()
    monitor.fetch.return_value = Sheet([["ФИО", "Квиз"], ["Иванов Иван", "4"], ["Петров Петр", "3"]])
    result = await monitor.scan()
    assert result["notifications"] == 1
    assert result["structure_notifications"] == 0
    assert not db.all("SELECT * FROM outbox WHERE kind='structure'")


async def test_discovery_failure_does_not_erase_watch_baseline(setup):
    db, monitor = setup
    await monitor.scan()
    monitor.discover.side_effect = TimeoutError()
    result = await monitor.scan()
    assert result["updated"] == 1 and result["structure_notifications"] == 0
    assert len(json.loads(db.all("SELECT tabs FROM workbook_watch")[0]["tabs"])) == 1
    monitor.discover.side_effect = None
    monitor.discover.return_value = tabs("Лист 1", "Новый")
    assert (await monitor.scan())["structure_notifications"] == 1


async def test_renamed_and_removed_tabs_notify_admin(setup):
    db, monitor = setup
    monitor.discover.return_value = tabs("Первый", "Второй")
    await monitor.scan()
    monitor.discover.return_value = tabs("Переименован")
    await monitor.scan()
    text = db.all("SELECT text FROM outbox WHERE kind='structure'")[0]["text"]
    assert "Первый → Переименован" in text and "удалён или скрыт: Второй" in text


async def test_invalid_headers_notify_even_when_csv_parser_fails_and_keep_cache(setup, monkeypatch):
    db, monitor = setup
    del monitor.fetch  # Exercise the real fetch and parser rather than a mocked Sheet.

    class Response:
        status = 200
        headers = {"Content-Type": "text/csv"}

        def __init__(self):
            self.content = self

        async def iter_chunked(self, size):
            yield "ФИО,Квиз,Квиз\nИванов Иван,4,5\n".encode()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    monitor.session = MagicMock()
    monitor.session.get.return_value = Response()
    result = await monitor.scan()
    assert result["failed"] == ["Матан"] and result["structure_notifications"] == 1
    text = db.all("SELECT text FROM outbox WHERE kind='structure'")[0]["text"]
    assert "Сохранён предыдущий кэш" in text
    assert json.loads(db.all("SELECT rows FROM sheet_cache")[0]["rows"])[1][1] == "5"
    assert (await monitor.scan())["structure_notifications"] == 0


async def test_structure_notifications_do_not_follow_grade_mute_and_old_admin_is_skipped(setup):
    db, monitor = setup
    db.register(999, "Админ Админов")
    db.toggle_notifications(999)
    monitor.fetch.return_value = Sheet([["ФИО", "Новый заголовок"], ["Иванов Иван", "5"]])
    await monitor.scan()
    assert db.all("SELECT status FROM outbox WHERE kind='structure'")[0]["status"] == "sent"
    with db.conn:
        db.queue(999, ["Old admin alert"], kind="structure", admin=True)
    db.execute("UPDATE settings SET value='888' WHERE key='admin'")
    monitor.bot.send_message.reset_mock()
    await monitor.deliver()
    monitor.bot.send_message.assert_not_called()
    assert db.all("SELECT status FROM outbox WHERE text='Old admin alert'")[0]["status"] == "cancelled"


def test_header_signature_is_json_stable_and_detects_reordering():
    rows = [["№", "ФИО", "Квиз", "Экзамен"], ["1", "Иванов Иван", "4", "5"]]
    signature = header_signature(rows, 1)
    assert signature == json.loads(json.dumps(signature))
    reordered = [["№", "ФИО", "Экзамен", "Квиз"], rows[1]]
    assert signature != header_signature(reordered, 1)


def test_saving_workbook_keeps_first_discovery_baseline(setup):
    db, monitor = setup
    with db.conn:
        db.remember_workbook(BASE + "/edit#gid=0", tabs("Первый"))
        db.remember_workbook(BASE + "/edit#gid=1", tabs("Первый", "Новый"))
    assert json.loads(db.all("SELECT tabs FROM workbook_watch")[0]["tabs"]) == tabs("Первый")


async def test_repair_moves_names_and_keeps_only_selected_columns(setup) -> None:
    """A parse failure can still recover without changing the sheet identity."""
    from gradebot.sheets import SheetError

    db, monitor = setup
    old = [["ФИО", "A", "B"], ["Alpha Beta", "", ""]]
    db.register(123, "Alpha Beta")
    db.cache(1, Sheet(old, 1, (1,), 1, (2,)))
    db.execute("UPDATE sheets SET parser_options=? WHERE id=1",
               (json.dumps(dict(header_start=1, grade_columns=[2])),))
    err = SheetError()
    err.rows = [["Title"], ["B", "ФИО", "A"], ["", "Alpha Beta", ""]]
    monitor.fetch.side_effect = err
    result = await monitor.scan()
    assert result["updated"] == 1 and result["failed"] == []
    sheet = db.sheet(1, "approved")
    assert sheet["header_row"] == 2 and json.loads(sheet["name_columns"]) == [2]
    assert json.loads(sheet["parser_options"])["grade_columns"] == [3]
    assert db.pending_repair(1) is None
    monitor.fetch.side_effect = None
    monitor.fetch.return_value = Sheet(err.rows, 2, (2,), 2, (3,))
    assert (await monitor.scan())["structure_notifications"] == 0


async def test_ambiguous_repair_waits_for_help_then_recovers(setup) -> None:
    """Do not publish untrusted rows even if the previous coordinates still parse."""
    db, monitor = setup
    before = db.cached_rows(1)
    monitor.fetch.return_value = Sheet([["ФИО", "A"], ["Alpha Beta", ""]])
    result = await monitor.scan()
    assert result["updated"] == 0 and result["notifications"] == 0
    assert db.cached_rows(1) == before and db.pending_repair(1)
    assert (await monitor.scan())["structure_notifications"] == 0
    monitor.fetch.return_value = Sheet(json.loads(before))
    assert (await monitor.scan())["structure_notifications"] == 1
    assert db.pending_repair(1) is None
    assert (await monitor.scan())["structure_notifications"] == 0


async def test_explicit_all_tracks_renamed_headers_and_skips_contacts(setup) -> None:
    """An all-grades setup survives a renamed header without a fake grade alert."""
    db, monitor = setup
    db.execute("UPDATE sheets SET parser_options=? WHERE id=1",
               (json.dumps(dict(header_start=1, grade_columns=[2])),))
    rows = json.loads(db.cached_rows(1))
    rows[0] = ["ФИО", "Почта", "Работа"]
    rows[1].insert(1, "")
    monitor.fetch.return_value = Sheet(rows, 1, (1,), 1, (2,))
    result = await monitor.scan()
    assert result["updated"] == 1 and result["notifications"] == 0
    assert json.loads(db.sheet(1, "approved")["parser_options"])["grade_columns"] == [3]
    assert db.pending_repair(1) is None


async def test_pending_repair_superseded_by_next_change(setup) -> None:
    """Reject saving an earlier wizard after a new header replaced its draft."""
    from gradebot.sheets import SheetError

    db, monitor = setup
    before = db.cached_rows(1)
    monitor.fetch.return_value = Sheet([["ФИО", "A"], ["Alpha Beta", ""]])
    await monitor.scan()
    revision = db.pending_repair(1)["revision"]
    monitor.fetch.return_value = Sheet([["ФИО", "B"], ["Alpha Beta", ""]])
    await monitor.scan()
    assert db.pending_repair(1)["revision"] != revision
    with pytest.raises(SheetError):
        db.confirm_repair(1, revision, {})
    assert db.cached_rows(1) == before


async def test_form_response_tabs_skip_refresh_and_reports(setup) -> None:
    """Renamed Forms tabs stay dormant until the original grade tab is restored."""
    db, monitor = setup
    await monitor.scan()
    monitor.fetch.reset_mock()
    notice = db.queue(123, ["Pending"], grade_sections={1: ["Pending"]})
    monitor.discover.return_value = tabs("Копия — ОТВЕТЫ  НА ФОРМУ (1)", "Ответы на форму 2")
    result = await monitor.scan()
    assert result["updated"] == result["structure_notifications"] == result["notifications"] == 0
    monitor.fetch.assert_not_called()
    assert not db.all("SELECT id FROM outbox WHERE id=?", (notice,))
    assert not await monitor.inspect_user(123)
    assert not db.approved_sheets_with_cache_time()
    assert not list(db.mcp_sheet_rows(None))
    monitor.discover.return_value = tabs("Лист 1")
    assert (await monitor.scan())["updated"] == 1
    assert len(await monitor.inspect_user(123)) == 1


async def test_shortened_headers_recover_from_trusted_roster(setup) -> None:
    """An unnamed identity column stays usable after optional columns disappear."""
    from gradebot.sheets import SheetError

    db, monitor = setup
    old = [["Поток", "A", "B", "C"], ["Alpha Beta", "", "", ""], ["Gamma Delta", "", "", ""]]
    db.cache(1, Sheet(old, 1, (1,), 1, (2, 4)))
    db.execute("UPDATE sheets SET parser_options=? WHERE id=1",
               (json.dumps(dict(header_start=1, grade_columns=[2, 4])),))
    err = SheetError()
    err.rows = [["Поток", "A", "B"], ["Other Person", "", ""], ["Gamma Delta", "", ""]]
    monitor.fetch.side_effect = err
    assert (await monitor.scan())["updated"] == 0
    assert db.pending_repair(1)
    err.rows = [row[:3] for row in old]
    assert (await monitor.scan())["updated"] == 1
    assert db.pending_repair(1) is None
    assert json.loads(db.sheet(1, "approved")["parser_options"])["grade_columns"] == [2]


async def test_styled_padding_is_not_a_layout_change(setup) -> None:
    """Changing only trailing blank XLSX cells must not quarantine a CSV-backed sheet."""
    db, monitor = setup
    rows = json.loads(db.cached_rows(1))
    padded = [rows[0] + [""] * 20, rows[1] + [" "] * 30]
    assert header_signature(rows, 1) == header_signature(padded, 1)
    assert header_signature(rows, 1) != header_signature([rows[0], rows[1] + ["x"]], 1)
    monitor.fetch.return_value = Sheet(padded)
    assert (await monitor.scan())["structure_notifications"] == 0
    with db.conn:
        db.stage_repair(1, padded, "a" * 16)
        db.conn.execute("UPDATE sheet_structure SET invalid=1 WHERE sheet_id=1")
    monitor.fetch.return_value = Sheet(rows)
    assert (await monitor.scan())["updated"] == 1
    assert db.pending_repair(1) is None


async def test_multiple_paused_sheets_share_one_notice(setup) -> None:
    """Keep both revision-bound buttons in a single leader notification."""
    from gradebot.presentation import view_markup

    db, monitor = setup
    db.add_sheet("Other", BASE + "/edit#gid=2", 1, (1,), 999, "approved", parsed=monitor.fetch.return_value)
    monitor.fetch.return_value = Sheet([["Student", "A"], ["Alpha Beta", ""]])
    assert (await monitor.scan())["structure_notifications"] == 1
    alerts = db.all("SELECT view_id FROM outbox WHERE kind='structure'")
    assert len(alerts) == 1
    keyboard = view_markup(db, alerts[0]["view_id"])
    assert [row[0].callback_data for row in keyboard.inline_keyboard] == [
        f"repair:{i}:{db.pending_repair(i)['revision']}" for i in (1, 2)]
    assert (await monitor.scan())["structure_notifications"] == 0


async def test_recover_student_group_swap_with_repeated_exam_headers(setup) -> None:
    """Legacy settings pointed at Group while Student was selected as a score."""
    db, monitor = setup
    db.register(123, "Alpha Beta")
    db.register(124, "Gamma Delta")
    rows = [["", "", "Part", "Part"], ["Студент", "Группа", "A", "A"],
            ["Alpha Beta", "G1", "", ""], ["Gamma Delta", "G1", "", ""]]
    bad = Sheet(rows, 2, (2,), 1, (1, 3, 4))
    db.cache(1, bad)
    db.execute("UPDATE sheets SET header_row=2,name_columns='[2]',parser_options=? WHERE id=1",
               (json.dumps(dict(header_start=1, grade_columns=[1, 3, 4])),))
    monitor.fetch.return_value = bad
    assert (await monitor.scan())["updated"] == 1
    sheet = db.sheet(1, "approved")
    assert json.loads(sheet["name_columns"]) == [1]
    assert json.loads(sheet["parser_options"])["grade_columns"] == [3, 4]
    monitor.fetch.return_value = Sheet(rows, 2, (1,), 1, (3, 4))
    assert (await monitor.scan())["structure_notifications"] == 0


def test_preserve_manual_selection_on_shorter_export() -> None:
    """The selected columns are stable even when unrelated columns vanish."""
    from gradebot.repair import repair_layout

    old = [["Группа", "ФИО", "A", "B", "C"], ["G", "Alpha Beta"], ["G", "Gamma Delta"]]
    previous = Sheet(old, 1, (2,), 1, (1, 3))
    repaired = repair_layout(previous, [["Группа", "ФИО", "A", "B"], *old[1:]], [])
    assert repaired and repaired.grade_columns == (3,)


async def test_reparse_problems_from_scratch(setup, monkeypatch) -> None:
    """Rebuild one quarantined layout, keep an ambiguous one, and skip healthy sheets."""
    db, monitor = setup
    db.register(123, "Alpha Beta")
    db.register(124, "Gamma Delta")
    good_rows = [["Группа", "Студент", "Тест"], ["G1", "Alpha Beta", "7"], ["G1", "Gamma Delta", "3"]]
    bad_rows = [["Работа"], ["x"]]
    old = json.loads(db.cached_rows(1))
    db.add_sheet("Ambiguous", BASE + "/edit#gid=2", 1, (1,), 999, "approved", parsed=Sheet(old))
    db.add_sheet("Healthy", BASE + "/edit#gid=3", 1, (1,), 999, "approved", parsed=Sheet(old))
    with db.conn:
        for sheet_id in (1, 2):
            db.stage_repair(sheet_id, old, "a" * 16)
            db.conn.execute("INSERT INTO sheet_structure VALUES(?,'{}',1)", (sheet_id,))
    download = AsyncMock(side_effect=[good_rows, bad_rows])
    monkeypatch.setattr("gradebot.monitor.fetch_sheet", download)

    assert not await monitor.reparse_problem_sheets(123)
    download.assert_not_awaited()
    result = await monitor.reparse_problem_sheets(999)
    assert [(sheet_id, ok) for sheet_id, _, ok in result] == [(1, True), (2, False)]
    assert download.await_count == 2
    assert json.loads(db.sheet(1, "approved")["name_columns"]) == [2]
    assert json.loads(db.sheet(1, "approved")["parser_options"])["grade_columns"] == [3]
    assert db.pending_repair(1) is None and db.pending_repair(2) is not None
    assert json.loads(db.cached_rows(2)) == old
    assert len(db.all("SELECT 1 FROM snapshots WHERE sheet_id=1")) == 2
    assert not db.all("SELECT 1 FROM outbox WHERE kind='grades'")


async def test_reparse_survives_scheduled_xlsx_refresh(setup, monkeypatch) -> None:
    """Reopening an inconsistent XLSX export must not undo a valid CSV reparse."""
    from gradebot.xlsx import Export

    db, monitor = setup
    db.register(123, "Alpha Beta")
    db.register(124, "Gamma Delta")
    monitor.session = MagicMock()
    monitor.discover.return_value = tabs("Лист 1")
    rows = [["ФИО", "Тест"], ["Alpha Beta", "7"], ["Gamma Delta", "3"]]
    with db.conn:
        db.stage_repair(1, rows, "a" * 16)
        db.conn.execute("INSERT INTO sheet_structure VALUES(1,'{}',1)")
    csv = AsyncMock(return_value=rows)
    xlsx = AsyncMock(return_value=Export("Синтетическая таблица", {"Лист 1": [["ФИО"], *rows[1:]]}))
    monkeypatch.setattr("gradebot.monitor.fetch_sheet", csv)
    monkeypatch.setattr("gradebot.monitor.download_export", xlsx)

    assert (await monitor.reparse_problem_sheets(999))[0][2]
    result = await monitor.scan(scheduled=True)
    assert result["updated"] == 1
    assert result["failed"] == []
    assert result["structure_notifications"] == result["notifications"] == 0
    assert db.pending_repair(1) is None
    assert csv.await_count == 2
    xlsx.assert_awaited_once()
