"""输错口令的次数限制，给桌面客户端的「登录换钥匙」入口用。

这个入口拿到客户端的人都碰得到，不能让人无限次地试口令。
同一个账号 10 分钟内错 5 次，锁 10 分钟；所有账号加起来 1 分钟内错 60 次，整个入口停 1 分钟。
记在内存里，后端重启就清零（够用：重启一次要一分多钟，靠重启来多试几次不划算）。
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

MAX_FAILS = 5
MAX_FAILS_ALL = 60
WINDOW = timedelta(minutes=10)
LOCK_FOR = timedelta(minutes=10)
_MIN = datetime.min.replace(tzinfo=timezone.utc)


@dataclass
class _Entry:
    first: datetime
    fails: int = 0
    until: datetime = _MIN


class LoginThrottle:
    def __init__(self, now=None) -> None:  # noqa: ANN001
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._by_user: dict[str, _Entry] = {}
        self._all_fails = 0
        self._all_first = _MIN
        self._all_until = _MIN

    @staticmethod
    def _key(username: str | None) -> str:
        return (username or "").strip().lower()

    def minutes_to_wait(self, username: str | None) -> int:
        """现在还要等几分钟才能再试；0 是可以试。"""
        now = self._now()
        with self._lock:
            until = self._all_until
            e = self._by_user.get(self._key(username))
            if e is not None and e.until > until:
                until = e.until
            if until <= now:
                return 0
            return max(1, math.ceil((until - now).total_seconds() / 60))

    def fail(self, username: str | None) -> None:
        now = self._now()
        with self._lock:
            if now - self._all_first > timedelta(minutes=1):
                self._all_first, self._all_fails = now, 0
            self._all_fails += 1
            if self._all_fails >= MAX_FAILS_ALL:
                self._all_until, self._all_fails = now + timedelta(minutes=1), 0

            key = self._key(username)
            e = self._by_user.get(key)
            if e is None or now - e.first > WINDOW:
                e = _Entry(first=now)
                self._by_user[key] = e
            e.fails += 1
            if e.fails >= MAX_FAILS:
                e.until, e.fails, e.first = now + LOCK_FOR, 0, now

            # 别让这张表无限长大（有人拿一堆不存在的账号名来试）
            if len(self._by_user) > 5000:
                for stale in [k for k, v in self._by_user.items() if now - v.first > WINDOW and v.until < now]:
                    del self._by_user[stale]

    def clear(self, username: str | None) -> None:
        with self._lock:
            self._by_user.pop(self._key(username), None)

    def reset(self) -> None:
        """全部清零（测试用）。"""
        with self._lock:
            self._by_user.clear()
            self._all_fails, self._all_first, self._all_until = 0, _MIN, _MIN


throttle = LoginThrottle()
