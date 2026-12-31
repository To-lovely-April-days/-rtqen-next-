"""电脑助手测试共用的替身：不动真的键鼠、不问真的模型。

- ``ScriptedVision``：照顺序念回话的假模型，``prompts`` 是每一轮交给它的话；
- ``FakePage``：页面（连着桌面端）的替身，收到要做的事就照脚本回话，也兼着收操作记录。
"""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, Callable

from app.modules.pc.agent import PcAgent, Waits
from app.modules.pc.bridge import PcBridge, Reply
from app.modules.pc.memory import PcMemory

USER = uuid.uuid4()
ME: Any = SimpleNamespace(id=USER, username="测试")
JPEG = b"\xff\xd8\xff\x01"
DONE = '{"say":"做完了","action":"done","text":"写好了"}'


def step(say: str, action: str, **more: Any) -> str:
    return json.dumps({"say": say, "action": action, **more}, ensure_ascii=False)


def clicks(count: int) -> list[str]:
    """一串各不相同的点击（挨着的两步不在同一处，不算原地打转）。"""
    return [step(f"点第 {i} 处", "click", x=i * 137 % 1000, y=i * 61 % 1000) for i in range(1, count + 1)]


class ScriptedVision:
    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.prompts: list[str] = []

    async def __call__(self, image: bytes, content_type: str, system: str, user: str, max_tokens: int) -> str:
        assert image == JPEG and content_type == "image/jpeg" and "只输出一行 JSON" in user and "0 到 1000" in system
        self.prompts.append(user)
        return self.replies[min(len(self.prompts), len(self.replies)) - 1]


class FakePage:
    def __init__(self, *, acks: bool = True, shot_failures: int = 0, silent_from: int = 0, dead_from: int = 0,
                 fail_when: Callable[[int], bool] = lambda n: False, move_at: int = 0, agree: bool = True) -> None:
        self.bridge = PcBridge()
        self.acks = acks
        self.shot_failures = shot_failures       # 头几次截屏回「没成」
        self.silent_from = silent_from           # 第几次动手起：收到了，但不回结果
        self.dead_from = dead_from               # 第几次动手起：连「收到了」都不回
        self.fail_when = fail_when               # 第 n 次动手回不回「没做成」
        self.move_at = move_at                   # 第几次动手时回「用户动了鼠标」
        self.agree = agree                       # 问同不同意时点的是同意
        self.confirms: list[str] = []
        self.shots = self.acts = 0
        self.typed: list[tuple[str, bool]] = []
        self.end: dict[str, Any] | None = None
        self.states: list[tuple[int, str]] = []
        self.audit: dict[str, Any] = {}

    def _answer(self, id_: str, reply: Reply) -> None:
        self.bridge.answer(USER, id_, reply)

    async def emit(self, kind: str, p: dict[str, Any]) -> None:
        json.dumps(p)                            # 发得出去的才行
        if kind == "end":
            self.end = p
        elif kind == "step":
            self.states.append((p["n"], p["state"]))
        elif kind == "need":
            self.on_need(p)

    def on_need(self, p: dict[str, Any]) -> None:
        id_, op = p["id"], p["op"]
        if op == "act":
            self.acts += 1
            if self.dead_from and self.acts >= self.dead_from:
                return
        if self.acks:
            assert self.bridge.mark_seen(USER, id_)
        if op == "shot":
            self.shots += 1
            self._answer(id_, Reply(False, "系统不让截") if self.shots <= self.shot_failures else Reply(True, image=JPEG))
        elif op == "confirm":
            self.confirms.append(p["text"])
            self._answer(id_, Reply(self.agree))
        elif op == "ask":
            self._answer(id_, Reply(True, text="D 盘"))
        elif self.silent_from and self.acts >= self.silent_from:
            return
        elif self.acts == self.move_at:
            self._answer(id_, Reply(False, moved=True))
        elif self.fail_when(self.acts):
            self._answer(id_, Reply(False, "窗口不让输入"))
        else:
            self.typed.append((p["text"], p["enter"]))
            self._answer(id_, Reply(True))


async def no_pause(seconds: float) -> None:
    pass


def make_agent(page: FakePage, vision: Any, *, max_steps: int = 200, memory: PcMemory | None = None, wait: float = 0.3) -> PcAgent:
    def audit(me: Any, ok: bool, detail: dict[str, Any]) -> None:
        json.dumps(detail)
        page.audit = {**detail, "ok": ok}

    return PcAgent(ME, page.bridge, memory or PcMemory(), ask=vision, waits=Waits(wait, wait, wait), pause=no_pause,
                   max_steps=lambda: max_steps, audit=audit)


async def run_agent(page: FakePage, vision: Any, *, task: str = "写一段代码", **options: Any) -> dict[str, Any]:
    if isinstance(vision, list):
        vision = ScriptedVision(vision)
    await make_agent(page, vision, **options).run(task, page.acks, page.emit)
    assert page.end is not None
    return page.end
