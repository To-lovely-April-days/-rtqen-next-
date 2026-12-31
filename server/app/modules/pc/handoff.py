"""问答助手把「要在这台电脑上办的那几步」交给电脑助手去做（照搬老系统 PcHandoff）。

顺序：先在对话里问用户允不允许（一次回答里同意过就不再问）→ 页面把要用的文件存到这台电脑的「下载」文件夹、把主窗口收成小窗口
→ 电脑助手照常一步一步做（``agent.PcAgent``，发送、删除这类照旧每次再问）→ 做完页面把窗口还原，结果交回问答助手接着写回答。
随问答的那条流发出去的事件：``pc_allow``（问允不允许）、``pc_start``（开始：存文件、收窗口）、``pc_need`` / ``pc_step``（电脑助手的每一步）、
``pc_end``（结束：还原窗口）。页面的回话走 /api/pc/reply，和电脑助手是同一座桥。用户在小窗口里喊停只停这一段（/api/pc/stop），回答接着写完。
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from app.modules.pc import rules
from app.modules.pc.agent import Emit, PcAgent
from app.modules.pc.bridge import Waited

log = logging.getLogger("rtqen.pc")

MSG_GONE = "这台电脑上的 RTQEN 桌面端联系不上（窗口可能被关了，或者网络断了），电脑上的这一步没有做。"


@dataclass(frozen=True)
class LocalFile:
    """要先存到这台电脑上的文件：url 是助手做的文件的下载地址，text 是助手直接写的文本（HTML、txt 这类），两个给一个。"""

    name: str
    url: str | None = None
    text: str | None = None


@dataclass(frozen=True)
class Result:
    """allowed：用户同意了。for_model：交回问答助手的话。short：步骤上显示的一句。"""

    ok: bool
    allowed: bool
    for_model: str
    short: str


@dataclass
class HandoffWaits:
    """等页面多久（秒）。seen：多久要听到「收到了」；allow：等用户点允许；start：等页面存好文件、收好窗口。"""

    seen: float = rules.SEEN_SECONDS
    allow: float = 300
    start: float = 90


class PcHandoff:
    def __init__(self, agent: PcAgent, waits: HandoffWaits | None = None) -> None:
        self.agent, self.waits = agent, waits or HandoffWaits()

    async def _wait(self, emit: Emit, kind: str, within: float, payload: dict[str, Any]) -> Waited:
        id_ = uuid.uuid4().hex
        slot = self.agent.bridge.open(self.agent.me.id, id_)
        try:
            await emit(kind, {"id": id_, **payload})
            return await slot.wait(self.waits.seen, within)
        finally:
            slot.close()

    async def run(self, task: str, files: Sequence[LocalFile], already_allowed: bool, emit: Emit) -> Result:
        names = [f.name for f in files]

        # 1. 先问用户允不允许
        if not already_allowed:
            got = await self._wait(emit, "pc_allow", self.waits.allow, {"text": rules.clip(task, 400), "files": names})
            if got.reply is None:
                if got.seen:
                    return Result(False, False, "等了 5 分钟，用户没有回答允不允许操作这台电脑，这一步没有做。在回答里告诉用户：要做的话再说一声。", "没等到回答")
                return Result(False, False, MSG_GONE, "联系不上")
            if not got.reply.ok:
                return Result(False, False, "用户没有允许操作这台电脑，这一步没有做。不要再试；在回答里把这一步怎么做告诉用户，请他自己做。", "用户没允许")

        # 2. 页面把文件存到这台电脑上、把主窗口收成小窗口
        got = await self._wait(emit, "pc_start", self.waits.start, {
            "task": rules.clip(task, 400), "files": [{"name": f.name, "url": f.url, "text": f.text} for f in files]})
        if got.reply is None or not got.reply.ok:
            await emit("pc_end", {"ok": False, "text": "没有开始"})
            if got.reply is not None:
                why = f"电脑上的这一步没有开始：{rules.clip(got.reply.error or '这台电脑没准备好', 200)}"
            else:
                why = "这台电脑没准备好（文件没存下来，或者窗口没收起来），电脑上的这一步没有做。" if got.seen else MSG_GONE
            return Result(False, True, why, "没开始")

        # 3. 电脑助手一步一步做。用户在小窗口里喊停只停这一段
        ok, text = False, ""
        steps: list[str] = []

        async def relay(kind: str, payload: dict[str, Any]) -> None:
            nonlocal ok, text
            if kind == "need":
                await emit("pc_need", payload)
            elif kind == "step":
                await emit("pc_step", payload)
                note = {"done": "", "failed": "（没做成）", "skipped": "（没有做）"}.get(payload["state"])
                if note is not None:
                    steps.append(payload["say"] + note)
            elif kind == "end":
                ok, text = payload["ok"], payload["text"]

        me = self.agent.me.id
        job = asyncio.create_task(self.agent.run(rules.handoff_task(task, names), True, relay), name="pc-handoff")
        self.agent.bridge.begin_run(me, job)
        try:
            await job
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise                                   # 整条回答停了，不只是这一段
            ok, text = False, "用户让停下了。"
        except Exception:  # noqa: BLE001 没料到的错：窗口要还原，结果要照实交回去
            log.exception("电脑助手中断")
            ok, text = False, "服务出错了，这件事中断了。"
        finally:
            self.agent.bridge.end_run(me, job)
        text = text or ("做完了。" if ok else "没做完。")
        await emit("pc_end", {"ok": ok, "text": text})
        return Result(ok, True, rules.handoff_outcome(ok, text, steps), "做完了" if ok else "没做完")
