from __future__ import annotations

import asyncio

import pytest

from school_discovery.fallback import LastKnownGoodCache


@pytest.mark.asyncio
async def test_last_known_good_cache_expires_using_monotonic_clock() -> None:
    now = [25.0]
    cache: LastKnownGoodCache[str] = LastKnownGoodCache(
        ttl_seconds=5,
        max_entries=3,
        monotonic=lambda: now[0],
    )
    await cache.put(("student", 1), "previous-success")
    now[0] += 4
    entry = await cache.get(("student", 1))
    assert entry is not None
    assert entry.value == "previous-success"
    assert entry.age_seconds == 4

    now[0] += 1
    assert await cache.get(("student", 1)) is None


@pytest.mark.asyncio
async def test_last_known_good_cache_is_bounded_and_lru_isolated_by_key() -> None:
    cache: LastKnownGoodCache[str] = LastKnownGoodCache(
        ttl_seconds=60,
        max_entries=2,
    )
    await cache.put(("student", 1), "one")
    await cache.put(("student", 2), "two")
    assert (await cache.get(("student", 1))).value == "one"  # type: ignore[union-attr]
    await cache.put(("student", 3), "three")
    snapshot = await cache.snapshot()

    assert await cache.get(("student", 2)) is None
    assert (await cache.get(("student", 1))).value == "one"  # type: ignore[union-attr]
    assert (await cache.get(("student", 3))).value == "three"  # type: ignore[union-attr]
    assert snapshot == {"entries": 2, "max_entries": 2}


@pytest.mark.asyncio
async def test_cache_returns_copies_for_mutable_validated_responses() -> None:
    class MutableValue:
        def __init__(self, value: list[int]) -> None:
            self.value = value

        def copy(self) -> MutableValue:
            return MutableValue(list(self.value))

    cache: LastKnownGoodCache[MutableValue] = LastKnownGoodCache(
        ttl_seconds=60,
        max_entries=2,
        copy_value=lambda value: value.copy(),
    )
    await cache.put("record", MutableValue([1]))
    returned = await cache.get("record")
    returned.value.value.append(2)  # type: ignore[union-attr]
    cached = await cache.get("record")

    assert cached.value.value == [1]  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_cache_access_is_safe_for_concurrent_writes_and_reads() -> None:
    cache: LastKnownGoodCache[int] = LastKnownGoodCache(
        ttl_seconds=60,
        max_entries=100,
    )
    await asyncio.gather(
        *(
            cache.put(index, index)
            for index in range(50)
        )
    )
    results = await asyncio.gather(
        *(cache.get(index) for index in range(50))
    )
    assert [entry.value for entry in results if entry is not None] == list(range(50))
