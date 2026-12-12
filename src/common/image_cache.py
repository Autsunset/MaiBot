"""供图片读取、上下文转码和模型请求共用的有界缓存。"""

from collections import OrderedDict
from threading import Lock
from typing import Generic, Optional, Tuple, TypeVar


_Key = TypeVar("_Key")
_Value = TypeVar("_Value")


class ImagePayloadCache(Generic[_Key, _Value]):
    """按图片载荷字节数和条目数淘汰最久未使用的结果，读盘和转码均在锁外执行。"""

    def __init__(self, *, max_bytes: int, max_entries: int) -> None:
        if max_bytes <= 0 or max_entries <= 0:
            raise ValueError("图片缓存字节数和条目数上限必须大于 0")
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._items: OrderedDict[_Key, Tuple[_Value, int]] = OrderedDict()
        self._total_bytes = 0
        self._lock = Lock()

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def get(self, key: _Key) -> Optional[_Value]:
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            self._items.move_to_end(key)
            return entry[0]

    def put_if_absent(self, key: _Key, value: _Value, size: int) -> _Value:
        """并发计算同一键时复用先写入的结果；单张超预算时直接返回，不挤掉其他图片。"""
        if size < 0:
            raise ValueError("图片载荷字节数不能为负数")
        if size > self._max_bytes:
            return value
        with self._lock:
            existing = self._items.get(key)
            if existing is not None:
                self._items.move_to_end(key)
                return existing[0]
            while len(self._items) >= self._max_entries or self._total_bytes + size > self._max_bytes:
                _, evicted = self._items.popitem(last=False)
                self._total_bytes -= evicted[1]
            self._items[key] = (value, size)
            self._total_bytes += size
            return value
