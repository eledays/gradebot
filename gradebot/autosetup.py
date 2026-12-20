"""Conservative per-group suggestions for new Google sheets."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import combinations

from .sheets import DetectedLayout, Sheet, SheetError, detect_layout, tokens, valid_name
from .xlsx import Rows

_SERVICE = re.compile(
    r"^(?:№|номер|п/п|№\s*п/п|id|фио|фамилия|имя|отчество|ф\.и\.о\.?)$"
    r"|\b(?:группа|подгруппа|почта|email|e-mail|телефон|telegram|телеграм|логин|"
    r"дата рождения|идентификатор|номер студента|номер зачетной книжки|контакты|снилс|студенческий|зач[её]тка|комментарии?|комментарий|username)\b",
    re.I,
)


@dataclass
class Suggestion:
    """A layout and its supporting evidence, without personal data."""

    layout: DetectedLayout | None
    matches: int = 0
    excluded: int = 0
    review: bool = False


def signatures(name: str) -> set[tuple[str, ...]]:
    """Index exact names and two-word forms without guessing spelling."""
    words = sorted(tokens(name).elements())
    return {tuple(words), *combinations(words, 2)}


def service_label(label: str) -> bool:
    """Check every level of a header path for service fields."""
    return any(_SERVICE.search(part.strip()) for part in label.split(" → "))


class Roster:
    """Index only names from the current group for this import."""

    def __init__(self, names: list[str]) -> None:
        """Retain duplicate signatures to detect ambiguous matches."""
        self.size = len(names)
        self.index: dict[tuple[str, ...], set[int]] = defaultdict(set)
        self.words: set[str] = set()
        self.short_names: set[tuple[str, ...]] = set()
        for i, name in enumerate(names):
            if valid_name(name):
                self.words.update(tokens(name))
                if sum(tokens(name).values()) == 2:
                    self.short_names.update(signatures(name))
                for key in signatures(name):
                    self.index[key].add(i)

    def evidence(self, rows: Rows) -> tuple[dict[tuple[int, ...], Counter[int]], bool]:
        """Locate unique roster names in one cell or adjacent split fields."""
        hits: dict[tuple[int, ...], Counter[int]] = defaultdict(Counter)
        possible = False
        for row in rows[1:]:
            for col, cell in enumerate(row):
                if not cell or len(cell) > 150 or not cell.strip()[:1].isalpha():
                    continue
                if not self.words.intersection(tokens(cell)):
                    continue
                possible = True
                for size in range(1, min(3, len(row) - col) + 1):
                    parts = row[col:col + size]
                    if size > 1 and any(len(part) > 150 or len(part.split()) != 1 for part in parts):
                        break
                    name = " ".join(parts)
                    if not valid_name(name):
                        continue
                    key = tuple(sorted(tokens(name).elements()))
                    ids = self.index.get(key, set())
                    if len(key) == 3 and not ids and size == 1:
                        ids = set().union(*(self.index.get(k, set()) for k in combinations(key, 2)
                                            if k in self.short_names))
                    if len(ids) == 1:
                        hits[tuple(range(col + 1, col + size + 1))][next(iter(ids))] += 1
        return hits, possible

    def suggest(self, rows: Rows) -> Suggestion:
        """Require independent roster support before selecting a tab."""
        hits, possible = self.evidence(rows)
        try:
            layout = detect_layout(rows)
        except SheetError:
            layout = None
        if not hits:
            return Suggestion(None, review=possible or (not self.index and layout is not None))
        candidates = sorted(hits, key=lambda c: (len(hits[c]), len(c)), reverse=True)
        columns = candidates[0]
        if any(not set(c).issubset(columns) for c in candidates[1:]):
            return Suggestion(None, review=True)
        count = sum(n == 1 for n in hits[columns].values())
        if count < (2 if self.size >= 3 else 1):
            return Suggestion(None, review=True)
        try:
            if layout and set(columns) < set(layout["columns"]):
                # A two-word registration can match a sheet with a separate patronymic.
                columns = layout["columns"]
            if layout is None or layout["columns"] != columns:
                # Start at the first student, even when only later students have registered.
                first = next(i for i, row in enumerate(rows[:101]) if len(row) >= max(columns)
                             and valid_name(" ".join(row[c - 1] for c in columns)))
                if not first:
                    return Suggestion(None, review=True)
                start = first
                while start > 1 and sum(bool(v.strip()) for v in rows[start - 2]) >= 2:
                    start -= 1
                layout = dict(header=first, header_start=start, columns=columns, grade_columns=())
            sheet = Sheet(rows, layout["header"], columns, layout["header_start"])
        except (StopIteration, SheetError):
            return Suggestion(None, review=True)
        grades = tuple(c for c, label in sheet.labels.items()
                       if not service_label(label))
        if not grades:
            return Suggestion(None, review=True)
        layout["grade_columns"] = grades
        return Suggestion(layout, count, len(sheet.labels) - len(grades))
