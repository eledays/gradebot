"""Validate an optional Excel birthday roster independently of grade sheets."""

import calendar
import io
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from zipfile import ZipFile

from .messages import messages
from .sheets import valid_name

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
MAX_REMINDER_DAYS = 30
MAX_REMINDER_HOURS = 72
REMINDER_KINDS = {"early": "birthday_soon", "short": "birthday_short", "today": "birthday_today"}
NAME_HEADERS = {"фио", "ф.и.о.", "фио студента", "фамилия имя", "фамилия имя отчество"}
DATE_HEADERS = {"дата рождения", "день рождения", "др"}


class BirthdayError(ValueError):
    """An import cannot safely replace the saved birthday roster."""


def name_key(name: str) -> str:
    """Match full names without case, repeated whitespace, or е/ё differences."""
    return " ".join(name.casefold().replace("ё", "е").split())


@dataclass(frozen=True)
class Birthday:
    """Only the month and day are needed for annual reminders."""

    name: str
    month: int
    day: int

    def occurrence(self, year: int) -> date:
        """Observe February 29 on February 28 in non-leap years."""
        day = 28 if (self.month, self.day) == (2, 29) and not calendar.isleap(year) else self.day
        return date(year, self.month, day)

    def next_occurrence(self, today: date) -> date:
        """Return this year's occurrence if it is today or still ahead."""
        occurrence = self.occurrence(today.year)
        return occurrence if occurrence >= today else self.occurrence(today.year + 1)


def export_birthdays(entries: Sequence[Birthday]) -> bytes:
    """Build an Excel file with names and recurring dates in importable DD.MM format."""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = messages.render("birthdays.export_sheet")
    sheet.append([messages.render("birthdays.export_name"), messages.render("birthdays.export_date")])
    sheet.freeze_panes = "A2"
    sheet.column_dimensions["A"].width = min(80, max(30, max((len(item.name) for item in entries), default=0) + 2))
    sheet.column_dimensions["B"].width = 20
    for item in entries:
        sheet.append([item.name, f"{item.day:02d}.{item.month:02d}"])
    with io.BytesIO() as output:
        workbook.save(output)
        return output.getvalue()


def _birthday_date(value: object, row: int) -> tuple[int, int]:
    """Accept Excel dates or explicit unambiguous calendar dates."""
    if isinstance(value, (datetime, date)):
        return value.month, value.day
    if isinstance(value, str):
        text = value.strip()
        match = re.fullmatch(r"(\d{1,2})[.](\d{1,2})(?:[.](\d{4}))?", text)
        iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
        if match or iso:
            if match:
                day, month, year = int(match[1]), int(match[2]), int(match[3] or 2000)
            else:
                year, month, day = map(int, iso.groups())
            try:
                date(year, month, day)
                return month, day
            except ValueError:
                pass
    raise BirthdayError(messages.render("birthdays.invalid_date", row=row))


def _read_excel(content: bytes, filename: str) -> list[list[object]]:
    """Read one nonempty sheet with bounded file size and dimensions."""
    if not content or len(content) > MAX_FILE_BYTES:
        raise BirthdayError(messages.render("birthdays.invalid_size"))
    suffix = filename.lower().rsplit(".", 1)[-1]
    try:
        if suffix == "xlsx":
            from openpyxl import load_workbook

            with ZipFile(io.BytesIO(content)) as archive:
                if sum(item.file_size for item in archive.infolist()) > 30 * 1024 * 1024:
                    raise BirthdayError(messages.render("birthdays.unpacked_size"))
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False)
            try:
                sheets = []
                for sheet in workbook:
                    if ((sheet.max_row and sheet.max_row > MAX_ROWS + 1)
                            or (sheet.max_column and sheet.max_column > 20)):
                        raise BirthdayError(messages.render("birthdays.too_many_rows"))
                    # Reset unreliable producer-supplied dimensions, then enforce limits while iterating.
                    sheet.reset_dimensions()
                    rows = []
                    for number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                        if number > MAX_ROWS + 1 or len(row) > 20:
                            raise BirthdayError(messages.render("birthdays.too_many_rows"))
                        rows.append(list(row))
                    if any(any(value is not None and value != "" for value in row) for row in rows):
                        sheets.append(rows)
            finally:
                workbook.close()
        elif suffix == "xls":
            import xlrd

            workbook = xlrd.open_workbook(file_contents=content, on_demand=True)
            try:
                sheets = []
                for sheet in workbook.sheets():
                    if sheet.nrows > MAX_ROWS + 1 or sheet.ncols > 20:
                        raise BirthdayError(messages.render("birthdays.too_many_rows"))
                    rows = []
                    for number in range(sheet.nrows):
                        row = []
                        for cell in sheet.row(number):
                            if cell.ctype == xlrd.XL_CELL_DATE:
                                row.append(xlrd.xldate_as_datetime(cell.value, workbook.datemode))
                            else:
                                row.append(cell.value)
                        rows.append(row)
                    if any(any(value is not None and value != "" for value in row) for row in rows):
                        sheets.append(rows)
            finally:
                workbook.release_resources()
        else:
            raise BirthdayError(messages.render("birthdays.file_type"))
    except BirthdayError:
        raise
    except Exception as exc:
        # Parser errors may include cell contents: never forward them to users or logs.
        raise BirthdayError(messages.render("birthdays.invalid_excel")) from exc
    if len(sheets) != 1:
        raise BirthdayError(messages.render("birthdays.sheet_count"))
    return sheets[0]


def parse_birthdays(content: bytes, filename: str) -> tuple[list[Birthday], list[int]]:
    """Return validated birthdays and row numbers skipped for missing dates."""
    rows = _read_excel(content, filename)
    result = []
    missing_dates = []
    seen: set[str] = set()
    first = True
    for number, raw in enumerate(rows, 1):
        values = [value.strip() if isinstance(value, str) else value for value in raw]
        if all(value is None or value == "" for value in values):
            continue
        if any(value is not None and value != "" for value in values[2:]):
            raise BirthdayError(messages.render("birthdays.invalid_columns", row=number))
        values = (values + [None, None])[:2]
        name, value = values
        if (first and isinstance(name, str) and name_key(name) in NAME_HEADERS
                and isinstance(value, str) and name_key(value) in DATE_HEADERS):
            first = False
            continue
        first = False
        if not isinstance(name, str) or not valid_name(name):
            raise BirthdayError(messages.render("birthdays.invalid_name", row=number))
        if value is None or value == "":
            missing_dates.append(number)
            continue
        key = name_key(name)
        if key in seen:
            raise BirthdayError(messages.render("birthdays.duplicate_name", row=number))
        month, day = _birthday_date(value, number)
        seen.add(key)
        result.append(Birthday(" ".join(name.split()), month, day))
    if not result:
        key = "birthdays.no_dated_entries" if missing_dates else "birthdays.empty"
        raise BirthdayError(messages.render(key))
    return result, missing_dates
