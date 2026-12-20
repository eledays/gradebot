from typing import NotRequired, TypedDict


class WorkbookTab(TypedDict):
    """A discoverable tab in a Google workbook."""

    name: str
    url: str


class ConfiguredSheet(TypedDict):
    """A validated tab selected for storage."""

    title: str
    tab_name: str
    url: str
    rows: list[list[str]]
    header: int
    header_start: int | None
    columns: list[int]
    grade_columns: list[int]


class WorkbookDraft(TypedDict):
    """Validated workbook setup persisted by the database layer."""

    configured: list[ConfiguredSheet]
    tabs: list[WorkbookTab]
    title: str
    url: NotRequired[str]
    proposer: NotRequired[int]
    proposal_id: NotRequired[int]
    extension_source: NotRequired[int]
    all_tabs: NotRequired[list[WorkbookTab]]
    waiting_urls: NotRequired[list[str]]
    excluded_urls: NotRequired[list[str]]


class ExtensionWorkbook(TypedDict):
    """An existing workbook and its tabs already stored in the database."""

    id: int
    title: str
    url: str
    existing_urls: list[str]


class WorkbookRemoval(TypedDict):
    """A workbook and the exact set of sheets awaiting deletion."""

    id: int
    title: str
    sheet_ids: list[int]


class RemovedSheet(TypedDict):
    """The parent workbook left after removing an approved sheet."""

    workbook_id: int
    workbook_title: str
    workbook_empty: bool


class DuplicateTitleError(ValueError):
    pass


def normalized_title(title: str) -> str:
    """Normalize a sheet title for duplicate detection."""
    return " ".join(title.casefold().replace("ё", "е").split())
