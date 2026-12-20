"""Expire abandoned spreadsheet drafts without interrupting active handlers."""

import asyncio
from collections.abc import AsyncIterator, Hashable
from contextlib import asynccontextmanager

from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation


class DraftIsolation(SimpleEventIsolation):
    """Only idle spreadsheet dialogs retain a timer and a bounded share of memory."""

    def __init__(self, storage: MemoryStorage, ttl: float = 1800, limit: int = 128_000_000) -> None:
        """Track draft lifetimes alongside aiogram's per-chat lock."""
        super().__init__()
        self.storage = storage
        self.ttl = ttl
        self.limit = limit
        self.idle: dict[StorageKey, tuple[asyncio.TimerHandle, int]] = {}

    def discard(self, key: StorageKey) -> None:
        """Release both the data and the state so old confirmation buttons expire."""
        timer, _ = self.idle.pop(key)
        timer.cancel()
        self.storage.storage.pop(key, None)

    @asynccontextmanager
    async def lock(self, key: Hashable) -> AsyncIterator[None]:
        """Pause expiry for the entire handler, including network waits."""
        async with super().lock(key):
            if not isinstance(key, StorageKey):
                yield
                return
            if key in self.idle:
                self.idle.pop(key)[0].cancel()
            try:
                yield
            finally:
                data = await self.storage.get_data(key)
                book = data.get("snapshot")
                if book or data.get("raw_rows") or data.get("configured"):
                    weight = book.weight if book else 0
                    timer = asyncio.get_running_loop().call_later(self.ttl, self.discard, key)
                    self.idle[key] = timer, weight
                    while len(self.idle) > 1 and (len(self.idle) > 32 or
                            sum(size for _, size in self.idle.values()) > self.limit):
                        self.discard(next(iter(self.idle)))

    async def close(self) -> None:
        """Drop timers when polling ends."""
        for key in list(self.idle):
            self.discard(key)
        await super().close()
