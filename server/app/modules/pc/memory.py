"""「电脑助手」的记性（照搬老系统 PcMemory）：每个人最近让它做过的几件事（说了什么、做了哪几步、结果怎样）。

下一句话进来时带给模型，「继续」「就行」「文件夹少了一层」这种接着前面说的话它才听得懂。
只在内存里（后端开多个进程时各记各的），只留最近几件、两小时以内的；重启就忘了。截屏不留。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Callable

from app.modules.pc import rules

KEEP_SECONDS = 2 * 3600        # 多久以前的事就不带了


class PcMemory:
    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self.now = now
        self._lock = threading.Lock()
        self._runs: dict[uuid.UUID, list[tuple[float, rules.Past]]] = {}

    def recall(self, user: uuid.UUID) -> list[rules.Past]:
        """这个人之前做过的事，从早到晚。"""
        since = self.now() - KEEP_SECONDS
        with self._lock:
            kept = [r for r in self._runs.get(user, []) if r[0] >= since]
            if kept:
                self._runs[user] = kept
            else:
                self._runs.pop(user, None)
            return [past for _, past in kept]

    def remember(self, user: uuid.UUID, past: rules.Past) -> None:
        """记下刚做的这一件。"""
        with self._lock:
            self._runs[user] = [*self._runs.get(user, []), (self.now(), past)][-rules.PAST_KEEP:]


memory = PcMemory()
