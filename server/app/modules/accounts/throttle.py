"""输错口令的次数限制。登录（``/api/auth/login``，界面和客户门户都走它）和桌面客户端的「登录换钥匙」共用。

``accounts.service.login`` 里按两样东西数：
- 账号：10 分钟内错 5 次，锁 10 分钟（口令对了也要等）；
- 来访地址：10 分钟内错 30 次，这个地址停 10 分钟（一个地址拿一堆账号来试的）。
「登录换钥匙」那个入口另外还有一道总闸：1 分钟内一共错 60 次，整个入口停 1 分钟（在 ``app/modules/remote``）。
平时的登录不设总闸，不然有人故意输错就能让全公司登不上。

记在内存里，后端重启就清零（够用：重启一次要一分多钟，靠重启来多试几次不划算）。开多个进程时各记各的。
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

MAX_FAILS = 5
MAX_FAILS_PER_IP = 30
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
    """按一个键（账号或来访地址）数输错的次数。``max_all`` 是所有键加起来的总闸，None = 不设。"""

    def __init__(self, now=None, *, max_fails: int = MAX_FAILS, max_all: int | None = MAX_FAILS_ALL) -> None:  # noqa: ANN001
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._max_fails, self._max_all = max_fails, max_all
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
            if self._max_all is not None:
                if now - self._all_first > timedelta(minutes=1):
                    self._all_first, self._all_fails = now, 0
                self._all_fails += 1
                if self._all_fails >= self._max_all:
                    self._all_until, self._all_fails = now + timedelta(minutes=1), 0

            key = self._key(username)
            e = self._by_user.get(key)
            if e is None or now - e.first > WINDOW:
                e = _Entry(first=now)
                self._by_user[key] = e
            e.fails += 1
            if e.fails >= self._max_fails:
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


by_user = LoginThrottle(max_all=None)
by_ip = LoginThrottle(max_fails=MAX_FAILS_PER_IP, max_all=None)


def reset() -> None:
    by_user.reset()
    by_ip.reset()
