"""Reconcile a changed sheet against the last trusted column selection."""

import re

from .autosetup import Roster, service_label
from .messages import messages
from .sheets import Sheet, SheetError, column_letter, detect_layout, valid_name
from .xlsx import Rows


def reduced_layout(previous: Sheet, rows: Rows) -> Sheet | None:
    """Retain selected paths when only uniquely named columns have disappeared."""
    start = previous.header_start or previous.header_row
    old = Sheet(previous.rows, previous.header_row, previous.name_columns, start)
    current = Sheet(rows, previous.header_row, previous.name_columns, start)
    if not set(current.labels.values()) < set(old.labels.values()):
        return None
    if any(re.search(r" \[столбец [A-Z]+\]$", label)
           for table in (old, current) for label in table.labels.values()):
        return None
    # A cohort sheet may have too few registered members for initial discovery.
    # Confirm the old name coordinates independently against the trusted cache.
    def identities(sheet: Sheet) -> set[str]:
        """Compare complete names locally without persisting any extra data."""
        names = (" ".join(row[i - 1].strip() for i in sheet.name_columns)
                 for row in sheet.rows[sheet.header_row:] if len(row) >= max(sheet.name_columns))
        return {name.casefold() for name in names if valid_name(name)}

    if len(identities(old) & identities(current)) < 2:
        return None
    selected = set(previous.labels.values())
    grades = tuple(index for index, label in current.labels.items() if label in selected)
    if not grades:
        return None
    return Sheet(rows, current.header_row, current.name_columns, start, grades)


def repair_layout(previous: Sheet | None, rows: Rows, names: list[str]) -> Sheet | None:
    """Transfer only unambiguous header paths, never old physical positions."""
    if previous:
        try:
            reduced = reduced_layout(previous, rows)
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
