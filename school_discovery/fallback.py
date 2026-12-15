from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Generic, TypeVar


T = TypeVar("T")


@dataclass(frozen=True)
class CachedValue(Generic[T]):
    value: T
    age_seconds: float


class LastKnownGoodCache(Generic[T]):
    """Bounded, process-local cache for previously validated successful data."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 30.0,
        max_entries: int = 256,
        monotonic: Callable[[], float] = time.monotonic,
        copy_value: Callable[[T], T] | None = None,
    ) -> None:
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be finite and positive")
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._monotonic = monotonic
        self._copy_value = copy_value or (lambda value: value)
        self._entries: OrderedDict[Hashable, tuple[T, float]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def put(self, key: Hashable, value: T) -> None:
        now = self._monotonic()
        async with self._lock:
            self._remove_expired_locked(now)
            self._entries[key] = (self._copy_value(value), now)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    async def get(self, key: Hashable) -> CachedValue[T] | None:
        now = self._monotonic()
        async with self._lock:
            self._remove_expired_locked(now)
            entry = self._entries.get(key)
            if entry is None:
                return None
            value, stored_at = entry
            self._entries.move_to_end(key)
            return CachedValue(
                value=self._copy_value(value),
                age_seconds=max(0.0, now - stored_at),
            )

    async def snapshot(self) -> dict[str, int]:
        now = self._monotonic()
        async with self._lock:
            self._remove_expired_locked(now)
            return {
                "entries": len(self._entries),
                "max_entries": self._max_entries,
            }

    def _remove_expired_locked(self, now: float) -> None:
        expired = [
            key
            for key, (_, stored_at) in self._entries.items()
            if now - stored_at >= self._ttl_seconds
        ]
        for key in expired:
            self._entries.pop(key, None)
