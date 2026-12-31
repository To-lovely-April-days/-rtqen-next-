"""后台循环的小架子（文献任务、跑测试题、取中文期刊都用它）。

启动时（各块的 ``on_startup``）在应用的事件循环里起一个任务，隔一阵叫一次 ``tick``；
接口那边（普通函数，跑在线程里）有新活了就 ``kick()`` 叫醒它，不用等下一次轮到。
``tick`` 返回 True 表示「刚做了一件，可能还有」，马上再来一次。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger("rtqen.bg")


class BackgroundLoop:
    def __init__(self, name: str, tick: Callable[[], Awaitable[bool]], interval: float, *, first_delay: float = 0.0) -> None:
        self.name = name
        self.tick = tick
        self.interval = interval
        self.first_delay = first_delay
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """在当前的事件循环里起（要在 async 的启动钩子里调）。已经起着就不重复起。"""
        if self.running:
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._task = self._loop.create_task(self._run(), name=f"bg-{self.name}")

    def kick(self) -> None:
        """叫醒它（哪个线程调都行）。没起着就什么都不做。"""
        loop, wake = self._loop, self._wake
        if loop is None or wake is None or loop.is_closed() or not self.running:
            return
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(wake.set)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _run(self) -> None:
        assert self._wake is not None
        if self.first_delay > 0:
            await self._sleep(self.first_delay)
        while True:
            try:
                busy = bool(await self.tick())
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 一次出错不让整个循环停掉
                log.exception("后台循环 %s 出错", self.name)
                busy = False
            if not busy:
                await self._sleep(self.interval)

    async def _sleep(self, seconds: float) -> None:
        assert self._wake is not None
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._wake.wait(), seconds)
        self._wake.clear()
