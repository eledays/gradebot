"""Local-only layout inference on fictional rows."""

from gradebot.autosetup import Roster


def test_split_names_and_service_fields() -> None:
    """Preserve empty future assignments while excluding contact columns."""
    rows = [
        ["№", "Фамилия", "Имя", "Почта", "Квизы", "", "Группа"],
        ["", "", "", "", "1", "2", ""],
        ["", "Alpha", "Beta", "", "", "", ""],
    ]
    found = Roster(["Beta Alpha"]).suggest(rows)
    assert found.matches == 1 and found.excluded == 3
    assert found.layout == dict(header_start=1, header=2, columns=(2, 3), grade_columns=(5, 6))
    assert not Roster(["Gamma Delta"]).suggest(rows).layout
    assert Roster([]).suggest(rows).review


def test_unmarked_names_and_ambiguity() -> None:
    """One surname or a duplicate row cannot justify automatic selection."""
    rows = [["Участник", "Итог"], ["Alpha Beta", ""]]
    assert Roster(["Alpha Beta"]).suggest(rows).matches == 1
    assert not Roster(["Alpha Beta", "Alpha Beta"]).suggest(rows).layout
    assert Roster(["Alpha Gamma"]).suggest(rows).review
    assert Roster(["Alpha Beta"]).suggest(rows + rows[1:]).review


def test_weak_group_match_and_third_column() -> None:
    """Avoid including arbitrary text after a split name or trusting one match in a larger group."""
    rows = [["Фамилия", "Имя", "Зачёт"], ["Alpha", "Beta", "Есть"]]
    assert Roster(["Alpha Beta"]).suggest(rows).layout["columns"] == (1, 2)
    weak = Roster(["Alpha Beta", "Gamma Delta", "Epsilon Zeta"]).suggest(rows)
    assert weak.review and weak.layout is None
