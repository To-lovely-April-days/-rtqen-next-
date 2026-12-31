"""「电脑助手」里服务器和桌面端之间的桥（照搬老系统 PcBridge）。

服务器要桌面端做一件事（截屏、点一下、问用户同不同意）时，先在这里挂一个号，再把这件事随回答流发给网页；
网页一收到先回一声「收到了」（POST /api/pc/seen），让桌面端做完，再把结果连同这个号送回来（POST /api/pc/reply），
等着的那一头就接着往下走。分两段等，是为了分清两种情况：一声「收到了」都没有，是那台电脑联系不上了；
收到了但迟迟没有结果，是那一步做得慢。

**只在内存里，后端只能开一个进程**：号挂在哪个进程，回话就得送到哪个进程。开多个进程（或多台）时，
回话会落到别的进程上，那边找不到号就回 404，正在做的这一件事会以「联系不上」收场。重启后端也一样，用户再说一遍就是。
号只认发起的那个人，别人送来的不理。
"""
from __future__ import annotations

import asyncio
import threading
import uuid
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Reply:
    """桌面端的回话。ok：做成了（确认时是「同意」）。image：截屏（JPEG）。moved：用户自己动了鼠标，这一步没做。text：用户打的字。"""

    ok: bool
    error: str | None = None
    image: bytes | None = field(default=None, repr=False)
    moved: bool = False
    text: str | None = None


@dataclass(frozen=True)
class Waited:
    """等到了什么。reply 不是空：有结果。reply 是空、seen 是真：那边收到了，但到时间还没做完。都没有：连「收到了」都没回。"""

    reply: Reply | None
    seen: bool


class Slot:
    """挂着的一个号。在哪个事件循环里挂的就在哪里等；回话可以从任何线程来。"""

    def __init__(self, bridge: "PcBridge", user: uuid.UUID, id_: str) -> None:
        self.bridge, self.user, self.id = bridge, user, id_
        self.loop = asyncio.get_running_loop()
        self.done: asyncio.Future[Reply] = self.loop.create_future()
        self.seen: asyncio.Future[None] = self.loop.create_future()
        self.answered = False

    async def wait(self, seen_within: float | None, done_within: float) -> Waited:
        """等回话。seen_within：多少秒之内要听到「收到了」（或者直接来了结果）；None = 不分两段（页面是旧的、不会回「收到了」）。
        done_within：听到「收到了」之后，再等多少秒要有结果。等完这个号就作废。"""
        try:
            if seen_within is not None:
                await asyncio.wait({self.done, self.seen}, timeout=seen_within, return_when=asyncio.FIRST_COMPLETED)
                if not self.done.done() and not self.seen.done():
                    return Waited(None, False)
            await asyncio.wait({self.done}, timeout=done_within)
            return Waited(self.done.result(), True) if self.done.done() else Waited(None, self.seen.done())
        finally:
            self.close()

    def close(self) -> None:
        self.bridge._forget(self)


class PcBridge:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting: dict[str, Slot] = {}
        self._running: dict[uuid.UUID, tuple[asyncio.AbstractEventLoop, asyncio.Task]] = {}

    # ── 挂号、回话 ──

    def open(self, user: uuid.UUID, id_: str) -> Slot:
        """挂号。要先挂号、再把事情发出去、最后 ``await slot.wait(...)``：回话可能来得很快。"""
        slot = Slot(self, user, id_)
        with self._lock:
            self._waiting[id_] = slot
        return slot

    def _forget(self, slot: Slot) -> None:
        with self._lock:
            if self._waiting.get(slot.id) is slot:
                del self._waiting[slot.id]

    def mark_seen(self, user: uuid.UUID, id_: str) -> bool:
        """桌面端说「这件事收到了，正在做」。没有这个号或不是发起的那个人，返回 False。"""
        with self._lock:
            slot = self._waiting.get(id_)
        if slot is None or slot.user != user:
            return False
        return _post(slot.loop, _resolve, slot.seen, None)

    def answer(self, user: uuid.UUID, id_: str, reply: Reply) -> bool:
        """桌面端送回话来了。没有这个号（超时了、已经答过）或不是发起的那个人，返回 False。"""
        with self._lock:
            slot = self._waiting.get(id_)
            if slot is None or slot.user != user or slot.answered:
                return False
            slot.answered = True
        return _post(slot.loop, _resolve, slot.done, reply)

    # ── 单独喊停电脑上的那一段 ──

    def begin_run(self, user: uuid.UUID, task: asyncio.Task) -> None:
        """问答助手替用户操作电脑的那一段开始了：记下来，用户点「停下」、按 Esc 时只停这一段，回答接着写完。"""
        with self._lock:
            self._running[user] = (asyncio.get_running_loop(), task)

    def end_run(self, user: uuid.UUID, task: asyncio.Task) -> None:
        with self._lock:
            cur = self._running.get(user)
            if cur is not None and cur[1] is task:
                del self._running[user]

    def stop(self, user: uuid.UUID) -> bool:
        """用户喊停电脑上的操作。这个人现在没有在操作返回 False。"""
        with self._lock:
            cur = self._running.get(user)
        return cur is not None and not cur[1].done() and _post(cur[0], cur[1].cancel)


def _resolve(fut: asyncio.Future, value: object) -> None:
    if not fut.done():
        fut.set_result(value)


def _post(loop: asyncio.AbstractEventLoop, fn, *args) -> bool:
    try:
        loop.call_soon_threadsafe(fn, *args)
        return True
    except RuntimeError:            # 那个事件循环已经关了
        return False


bridge = PcBridge()
