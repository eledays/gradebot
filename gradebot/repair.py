"""Reconcile a changed sheet against the last trusted column selection."""

import re

from .autosetup import Roster, service_label
from .messages import messages
from .sheets import Sheet, SheetError, column_letter, detect_layout, valid_name
from .xlsx import Rows


def student_column(rows: Rows, start: int, end: int) -> int | None:
    """Recognize a single explicit full-name header in the saved header band."""
    candidates = {i for row in rows[start - 1:end] for i, cell in enumerate(row, 1)
                  if cell.strip().casefold() in {"студент", "фио", "ф.и.о.", "фамилия имя отчество"}}
    return candidates.pop() if len(candidates) == 1 else None


def identities(sheet: Sheet) -> set[str]:
    """Compare distinct complete names against the last trusted export."""
    names = (" ".join(row[i - 1].strip() for i in sheet.name_columns)
             for row in sheet.rows[sheet.header_row:] if len(row) >= max(sheet.name_columns))
    return {name.casefold() for name in names if valid_name(name)}


def trusted_layout(previous: Sheet, rows: Rows, names: list[str]) -> Sheet | None:
    """Recover known headers using continuity of names or an explicit roster-backed move."""
    start = previous.header_start or previous.header_row
    end = previous.header_row
    old = Sheet(previous.rows, end, previous.name_columns, start)
    column = student_column(rows, start, end)
    columns = (column,) if column and len(old.name_columns) == 1 else old.name_columns
    current = Sheet(rows, end, columns, start)
    moved = columns != old.name_columns
    if moved or len(identities(old) & identities(current)) < 2:
        if not column or not names:
            return None
        hits, _ = Roster(names).evidence(rows[end - 1:])
        count = sum(n == 1 for n in hits.get(columns, {}).values())
        if count < min(2, len(names)):
            return None

    # Compare complete paths. Repeated labels are safe only at unchanged positions.
    selected = set(previous.labels.values())
    old_labels = set(old.labels.values())
    new_labels = set(current.labels.values())
    duplicate = re.compile(r" \[столбец [A-Z]+\]$")
    for index, label in current.labels.items():
        if duplicate.search(label) and old.labels.get(index) != label:
            return None
    narrowed = any(label not in selected and not service_label(label) for label in old_labels)
    if not new_labels.issubset(old_labels) and not selected.issubset(new_labels):
        if narrowed or not moved:
            return None
        # A previously misconfigured identity column may have been selected as a grade.
        if any(label not in new_labels and index not in columns and not service_label(label)
               for index, label in previous.labels.items()):
            return None
    if not narrowed and any(label not in old_labels and not service_label(label) for label in new_labels):
        return None
    grades = tuple(i for i, label in current.labels.items()
                   if label in selected and not service_label(label))
    if not grades:
        return None
    return Sheet(rows, end, columns, start, grades)


def repair_layout(previous: Sheet | None, rows: Rows, names: list[str]) -> Sheet | None:
    """Transfer only unambiguous header paths, never old physical positions."""
    if previous:
        try:
            reduced = trusted_layout(previous, rows, names)
        except SheetError:
            reduced = None
        if reduced:
            return reduced
    try:
        if names:
            layout = Roster(names).suggest(rows).layout
            if not layout:
                return None
        else:
            layout = detect_layout(rows)
        current = Sheet(rows, layout["header"], layout["columns"], layout["header_start"])
        old = None
        if previous:
            old = Sheet(previous.rows, previous.header_row, previous.name_columns,
                        previous.header_start or previous.header_row)
        # Sheet disambiguates duplicates using physical letters, unsafe after a move.
        if any(re.search(r" \[столбец [A-Z]+\]$", label)
               for table in (old, current) if table for label in table.labels.values()):
            return None
        selected = set(previous.labels.values()) if previous else set()
        if old and previous and previous.grade_columns is not None:
            # Keep explicit exclusions. A manually narrowed selection stays narrow.
            narrowed = any(label not in selected and not service_label(label)
                           for label in old.labels.values())
            if narrowed and not selected.issubset(current.labels.values()):
                return None
        else:
            narrowed = False
        grades = tuple(index for index, label in current.labels.items()
                       if label in selected or (not narrowed and not service_label(label)))
        if not grades:
            return None
        return Sheet(rows, current.header_row, current.name_columns, current.header_start, grades)
    except SheetError:
        return None


def repair_summary(previous: Sheet | None, current: Sheet) -> list[str]:
    """Describe the result without sending row values to the leader."""
    old = set(previous.labels.values()) if previous else set()
    new = set(current.labels.values())
    start = current.header_start or current.header_row
    headers = str(start) if start == current.header_row else f"{start}–{current.header_row}"
    return [
        messages.render("structure.details", headers=headers,
                        names=", ".join(map(column_letter, current.name_columns)), count=len(new)),
        messages.render("structure.changes", kept=len(old & new), added=len(new - old),
                        removed=len(old - new)),
    ]
