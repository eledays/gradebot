from collections.abc import Sequence

from ..messages import messages
from ..sheets import SheetError, export_url


def parse_layout(fields: Sequence[str]) -> tuple[int, tuple[int, ...]]:
    """Validate optional header row and name-column fields."""
    if len(fields) > 2:
        raise SheetError(messages.render("layout.format"))
    try:
        header = int(fields[0]) if fields else 1
        columns = tuple(int(v.strip()) for v in fields[1].split(",")) if len(fields) > 1 else (1,)
    except ValueError as exc:
        raise SheetError(messages.render("layout.numbers")) from exc
    if not 1 <= header <= 100 or not columns or min(columns) < 1 or len(set(columns)) != len(columns):
        raise SheetError(messages.render("layout.range"))
    return header, columns


def parse_spec(text: str) -> tuple[str, str, int, tuple[int, ...]]:
    """Parse a manually entered sheet specification."""
    pieces = [part.strip() for part in text.split("|")]
    if len(pieces) not in (2, 3, 4) or not pieces[0] or len(pieces[0]) > 200:
        raise SheetError(messages.render("layout.format"))
    url = export_url(pieces[1])
    header, columns = parse_layout(pieces[2:])
    return pieces[0], url, header, columns
