"""MCP grade isolation and read-only cache projections."""

from gradebot.db import Database
from gradebot.mcp_data import GradeData
from gradebot.sheets import Sheet


def test_mcp_cache_projections_and_profile_binding(tmp_path) -> None:
    """Expose one exact student's grade values and aggregate sheet diagnostics."""
    db = Database(str(tmp_path / "mcp.sqlite3"))
    db.register(100, "Тестовый Студент")
    db.register(200, "Студент Тестовый")
    first, second = [row["id"] for row in db.user_ids()]
    assert db.verify_mcp_profile(first)
    assert db.verify_mcp_profile(first)
    assert not db.verify_mcp_profile(second)
    book = "https://docs.google.com/spreadsheets/d/fake/edit"
    sheet = db.add_sheet("Курс 1", book, 1, (1,), 100, "approved", parsed=Sheet([
        ["Студент", "Работа", "Зачёт"],
        ["Студент Тестовый", "0", ""],
        ["Студент Тестовая", "7", "зачёт"],
        ["", "", ""],
    ]))
    sibling = db.add_sheet("Курс 2", book + "#gid=2", 1, (1,), 100, "approved")
    hidden = db.add_sheet("Предложение", book + "#gid=3", 1, (1,), 100, "pending")
    data = GradeData(db, 60)
    workbooks = data.list_sheets()
    assert len(workbooks) == 1
    assert [item["sheet_id"] for item in workbooks[0]["sheets"]] == [sheet, sibling]
    status = data.sheet_status(sheet)
    assert status is not None
    assert status["record_count"] == 2
    assert status["grade_columns"] == [2, 3]
    assert status["cache"]["fetched_at"] is not None
    assert data.sheet_status(hidden) is None
    grades = data.my_grades(100, [sibling, hidden, sheet, sheet])
    assert [item["status"] for item in grades] == ["no_cache", "sheet_not_found", "found"]
    assert grades[-1]["grades"] == [{"label": "Работа", "value": "0"}, {"label": "Зачёт", "value": None}]
    assert len(data.my_grades(100, None)) == 2

    with db.conn:
        db.cache(sheet, Sheet([["Студент", "Работа"], ["Студент Тестовая", "7"]]))
    assert data.my_grades(100, [sheet])[0]["status"] == "missing"
    with db.conn:
        db.cache(sheet, Sheet([["Студент", "Работа"], ["Студент Тестовый", "7"], ["Тестовый Студент", "8"]]))
    assert data.my_grades(100, [sheet])[0]["status"] == "ambiguous"
    db.execute("INSERT INTO sheet_structure VALUES(?, '{}', 1)", (sheet,))
    assert data.my_grades(100, [sheet])[0]["status"] == "invalid_structure"
    db.change_name(100, "Новое Имя")
    assert db.mcp_profile(100) is None
    assert db.verify_mcp_profile(second)
    db.close()
