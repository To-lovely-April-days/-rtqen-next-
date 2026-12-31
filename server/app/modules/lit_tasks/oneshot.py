"""后台问模型一句（不带工具）：首页问候、学术速览、文献任务的筛选 / 摘条件 / 写结论都走这里。

新系统里模型只通过 goose 接：这里让 **这个人自己的那份 goose** 开一个不带任何工具的临时会话，问一句、收回答的字。
这种会话不记在我们的 qa_session 表里，所以对话清单里看不到；goose 那边也标成隐藏的（``hidden``），不进它自己的会话清单。和在线问答共用同一个并发上限（``CHAT_MAX_RUNNING``），不抢。

要知道的两件事（都是 goose 自己的行为）：
- goose 有自己的系统提示词，我们的要求只能放在这一句话的开头；
- 每开一个会话 goose 会自己起个标题（多问模型一次），会话留在这个人的 goose 数据目录里。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import Any

from app.goose.acp import AcpClosed, AcpError, MessageChunk, PermissionRequest, PromptDone
from app.goose.runner import GooseUnavailable, get_runner

log = logging.getLogger("rtqen.oneshot")

# 这些临时会话的工作文件夹（在这个人的 goose 工作目录下）
WORK_DIR = "_background"


class ModelError(Exception):
    """模型这次没回（goose 起不来、连不上模型、超时）。话是给日志看的。"""


def _slot() -> asyncio.Semaphore:
    from app.modules.chat.turns import manager

    return manager.slot()


class Conversation:
    """一个不带工具的临时 goose 会话，可以连着问几句（模型记得前面的）。"""

    def __init__(self, user_id: uuid.UUID | str) -> None:
        self.user_id = user_id
        self._inst: Any = None
        self._acp: Any = None
        self._sid: str | None = None

    async def _open(self) -> None:
        if self._sid is not None and self._acp is not None and getattr(self._acp, "connected", True):
            return
        try:
            self._inst = await get_runner().ensure(self.user_id)
            self._acp = await self._inst.acp()
            # enabled_extensions=[]：一样工具都不开（「加载技能」关不掉，用不上）
            created = await self._acp.new_session(str(self._inst.session_dir(WORK_DIR)), enabled_extensions=[],
                                                      hidden=True)
        except (GooseUnavailable, AcpError, AcpClosed, NotImplementedError, OSError) as e:
            raise ModelError(str(e) or type(e).__name__) from e
        if not created.session_id:
            raise ModelError("goose 没有给出会话编号")
        self._sid = created.session_id

    async def ask(self, prompt: str, *, timeout: float = 120.0) -> str:
        """问一句，返回回答的全文。超时、出错抛 ModelError。"""
        async with _slot():
            await self._open()
            inst, acp, sid = self._inst, self._acp, self._sid
            parts: list[str] = []

            async def run() -> None:
                async for ev in acp.prompt(sid, prompt):
                    inst.touch()
                    if isinstance(ev, MessageChunk):
                        parts.append(ev.text)
                    elif isinstance(ev, PermissionRequest):
                        # 没开工具本不该问；真问了一律不同意
                        await acp.respond_permission(ev.request_id, None)
                    elif isinstance(ev, PromptDone):
                        return

            with inst.using():
                task = asyncio.ensure_future(run())
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout)
                except asyncio.TimeoutError as e:
                    with contextlib.suppress(Exception):
                        await acp.cancel(sid)
                    with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                        await asyncio.wait_for(task, 10.0)
                    if not task.done():
                        task.cancel()
                    self._sid = None                      # 这个会话不要了，下次重新开
                    raise ModelError(f"等了 {int(timeout)} 秒模型没回完") from e
                except (AcpError, AcpClosed) as e:
                    self._sid = None
                    raise ModelError(str(e) or type(e).__name__) from e
                except asyncio.CancelledError:
                    task.cancel()
                    with contextlib.suppress(Exception):
                        await acp.cancel(sid)
                    raise
            return "".join(parts)


async def ask_model(user_id: uuid.UUID | str, prompt: str, *, timeout: float = 120.0) -> str:
    """问一句就完（每次一个新的临时会话，前后不相干）。"""
    return await Conversation(user_id).ask(prompt, timeout=timeout)


def strip_think(text: str) -> str:
    """有的模型把思考写在 <think>…</think> 里一起吐出来：去掉。"""
    i = text.lower().rfind("</think>")
    return text[i + 8:] if i >= 0 else text
