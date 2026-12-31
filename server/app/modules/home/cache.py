"""进程里的小缓存（带过期时间）。首页、天气、推荐、学术发现都用它；后端重启就没了，都是能重新算的东西。"""
from __future__ import annotations

import threading
import time
from typing import Any

_MISS = object()


class TtlCache:
    def __init__(self, max_items: int = 5000) -> None:
        self._items: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self._max = max_items

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            hit = self._items.get(key)
            if hit is None:
                return default
            if hit[0] < time.monotonic():
                del self._items[key]
                return default
            return hit[1]

    def has(self, key: str) -> bool:
        return self.get(key, _MISS) is not _MISS

    def set(self, key: str, value: Any, seconds: float) -> None:
        with self._lock:
            if len(self._items) >= self._max:
                now = time.monotonic()
                for k in [k for k, (exp, _) in self._items.items() if exp < now]:
                    del self._items[k]
                while len(self._items) >= self._max:          # 还是满的：丢最早放进来的
                    del self._items[next(iter(self._items))]
            self._items[key] = (time.monotonic() + max(0.0, seconds), value)

    def remove(self, key: str) -> None:
        with self._lock:
            self._items.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


cache = TtlCache()
