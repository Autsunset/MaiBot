from concurrent.futures import ThreadPoolExecutor

from src.common.image_cache import ImagePayloadCache


def test_cache_respects_both_budgets_and_preserves_hot_entries() -> None:
    cache = ImagePayloadCache[str, bytes](max_bytes=8, max_entries=2)
    cache.put_if_absent("first", b"abc", 3)
    cache.put_if_absent("second", b"def", 3)
    assert cache.get("first") == b"abc"
    cache.put_if_absent("third", b"xy", 2)
    assert cache.get("second") is None
    assert cache.total_bytes == 5
    assert cache.put_if_absent("oversized", b"0" * 9, 9) == b"0" * 9
    assert cache.get("oversized") is None
    assert cache.total_bytes == 5
    assert cache.get("first") == b"abc"
    cache.put_if_absent("large", b"1" * 6, 6)
    assert cache.get("third") is None
    assert cache.get("first") is None
    assert cache.total_bytes == 6


def test_concurrent_duplicate_insertions_share_one_result() -> None:
    cache = ImagePayloadCache[str, bytes](max_bytes=256, max_entries=8)

    def insert(size: int) -> bytes:
        return cache.put_if_absent("same", bytes(size), size)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(insert, range(1, 65)))
    assert all(result is results[0] for result in results)
    assert cache.total_bytes == len(results[0])
