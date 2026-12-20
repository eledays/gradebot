"""Short-lived source data for setup, never group-specific parser choices."""

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass
from weakref import WeakValueDictionary

from .sheets import grade_tabs
from .structure import workbook_url
from .xlsx import Export

Tabs = list[dict[str, str]]


@dataclass(frozen=True)
class Snapshot:
    """Keep Google tab identities and the corresponding raw export together."""

    tabs: Tabs
    book: Export
    expires: float


class WorkbookCache:
    """Bound the retained working set independently of per-group SQLite caches."""

    def __init__(self) -> None:
        """Share a cache only among monitors belonging to one bot."""
        self.downloads = asyncio.Semaphore(4)
        self.entries: OrderedDict[str, Snapshot] = OrderedDict()
        self.locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def lock(self, url: str) -> asyncio.Lock:
        """Serialize simultaneous imports of the same file, regardless of gid."""
        return self.locks.setdefault(workbook_url(url), asyncio.Lock())

    def get(self, url: str) -> Snapshot | None:
        """Never return expired data, even when Google is unavailable."""
        base = workbook_url(url)
        entry = self.entries.get(base)
        if entry and entry.expires > time.monotonic():
            self.entries.move_to_end(base)
            return entry
        self.entries.pop(base, None)
        return None

    def invalidate(self, url: str) -> None:
        """Discard cached data on a failed refresh or changed tab list."""
        self.entries.pop(workbook_url(url), None)

    def put(self, url: str, tabs: Tabs, book: Export) -> None:
        """Only publish complete exports, never combine different revisions."""
        base = workbook_url(url)
        self.entries.pop(base, None)
        # Keep all names for the preview, but Forms rows are deliberately never parsed.
        eligible = grade_tabs(tabs)
        if not eligible or any(tab["name"] not in book.sheets for tab in eligible):
            return
        now = time.monotonic()
        for key in list(self.entries):
            if self.entries[key].expires <= now:
                del self.entries[key]
        self.entries[base] = Snapshot(tabs, book, now + 300)
        while (len(self.entries) > 32
               or sum(item.book.weight for item in self.entries.values()) > 128_000_000):
            self.entries.popitem(last=False)
