"""在用户这台电脑上操作（use_computer）：问答助手把要在他电脑上办的那几步交给电脑助手（``app/modules/pc``）。

只有这一问是在桌面端里说的（请求带了 ``pc``）才做得了。做的过程随这一轮回答的那条流发给页面（pc_allow / pc_start /
pc_need / pc_step / pc_end），页面叫桌面端做完再走 /api/pc/reply 送回来——所以这些事件不能等工具结束才发，
也不走工具结果里的 ``events``，而是直接塞进正在答的那一段（和 ``live.py`` 一个办法）。

**一次调用最多等 ``WAIT_SLICE`` 秒。** goose 对一次工具调用有总时限（默认 5 分钟，到点就当失败，中途报进度也不延长；
goose 1.64.0 实测），而操作电脑常常要更久。所以做事的是后台的一个任务，这里只是等它：等满一段还没做完就告诉模型
「还在做，再调一次接着等」，电脑上的操作不中断。这一轮回答一停（用户点了停止、连接断了、答完了），电脑上的操作跟着停。

工具清单 goose 只在开会话时取一次，所以不按「这一问是不是在桌面端里」决定列不列，而是调用时再看。
正在做的事只在内存里，后端只能开一个进程（见 ``app/modules/pc/bridge.py``）。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.modules.pc import agent as pc
from app.modules.pc import rules
from app.modules.pc.bridge import bridge
from app.modules.pc.handoff import LocalFile, PcHandoff, Result
from app.modules.pc.memory import memory
from app.tools import base, pc_files
from app.tools.base import ToolContext, ToolOutcome, arg_str, boolean, obj, string, tool

log = logging.getLogger("rtqen.tools")

WAIT_SLICE = 240.0          # 一次调用最多等多少秒（要比 goose 的 5 分钟短）
WATCH_SECONDS = 0.25        # 隔多久看一眼这一轮还在不在

MSG_NOT_DESKTOP = ("用户这一问不是在 Windows 电脑的 RTQEN 桌面端里说的（或者那台电脑现在操作不了），没法替他操作电脑。不要再调这个工具；"
                   "在回答里把这一步怎么做告诉用户，请他自己做，或者请他在 RTQEN 桌面端里再说一遍。")
STOPPED = Result(False, False, "这一轮回答已经停了，电脑上的操作也跟着停了。", "停下了")

PROMPT = """你现在开在用户自己电脑上的 RTQEN 桌面端里，能用 use_computer 替他操作这台电脑上的软件（微信、钉钉、邮件、浏览器、VS Code、文件夹……）。用户要的事里有要在他电脑上办的步骤（发给某个人、用某个软件打开、存到某个文件夹、在某个软件里填写），就用 use_computer 去办：不要说「没有这个工具」「平台没有通道」「需要你手动」，也不要在计划里把这种步骤标成暂缓或跳过。
查资料、算数、做文件这些照旧用别的工具先做完，再用 use_computer 办电脑上的那几步，能一次办完的写在一个 task 里。要用到你做的文件就写进 files（做出来的 Excel、Word、PPT、PDF）或 save（你写的 HTML、文本、代码）。用户没允许、或者没做成的，在回答里照实说，不要说成做完了。"""


@dataclass
class Job:
    """电脑上正在做的一件事。"""

    task: str
    run: Any                                             # 正在答的那一轮（chat 的 TurnRun）
    future: "concurrent.futures.Future[Result] | None" = None
    steps: int = 0
    last: str = ""
    stage: str = "正在等用户点「允许」"

    async def emit(self, kind: str, payload: dict[str, Any]) -> None:
        if kind == "pc_start":
            self.stage = "正在把文件存到那台电脑上"
        elif kind == "pc_need" and payload.get("op") in ("confirm", "ask"):
            self.stage = "正在等用户在小窗口里回答"
        elif kind in ("pc_need", "pc_step"):
            self.stage = "正在操作"
        if kind == "pc_step":
            self.steps, self.last = max(self.steps, int(payload["n"])), str(payload["say"])
        self.run.segment.emit(kind, payload)


@dataclass
class _Turn:
    """一轮回答里的：用户同意过操作这台电脑没有（同意过就不再问）、正在做的那一件。"""

    run: Any
    allowed: bool = False
    job: Job | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


_turns: dict[uuid.UUID, _Turn] = {}
_turns_lock = threading.Lock()


def _run_alive(run: Any) -> bool:
    """这一轮还在答、页面还在听。问了用户问题（这一段已经收了）也算停。"""
    return bool(run.active and not run.stopping and not run.asked and not run.segment.closed)


def _turn_of(ctx: ToolContext) -> _Turn | None:
    """这次调用在哪一轮里。这一问不是在桌面端里说的、是后台试技能、这一轮已经停了：返回 None。"""
    try:
        from app.modules.chat.turns import manager

        sid = uuid.UUID(str(ctx.session_id))
    except (ImportError, ValueError):
        return None
    run = manager.runs.get(sid)
    if run is None or run.task is None or run.me.id != ctx.me.id or not _run_alive(run):
        return None
    if run.body.get("pc") is not True or run.body.get("skillTest"):
        return None
    with _turns_lock:
        turn = _turns.get(sid)
        if turn is None or turn.run is not run:
            turn = _turns[sid] = _Turn(run)
        return turn


def make_handoff(me: CurrentUser) -> PcHandoff:
    """测试里换成等得短的。"""
    return PcHandoff(pc.PcAgent(me, bridge, memory))


async def _work(me: CurrentUser, job: Job, files: list[LocalFile], allowed: bool) -> Result:
    """跑在对话那块的事件循环上。隔一会儿看一眼这一轮还在不在，不在了就停手：用户点了停止，鼠标不能还在动。"""
    inner = asyncio.create_task(make_handoff(me).run(job.task, files, allowed, job.emit), name="pc-use-computer")
    try:
        while True:
            done, _ = await asyncio.wait({inner}, timeout=WATCH_SECONDS)
            if done:
                return inner.result()
            if not _run_alive(job.run):
                return STOPPED
    finally:
        if not inner.done():
            inner.cancel()
            await asyncio.wait({inner}, timeout=10)          # 等它把做到哪记好


@tool(
    "use_computer", label="操作这台电脑",
    description="在用户这台电脑上动鼠标键盘办一件事（只有用户在自己 Windows 电脑的 RTQEN 桌面端里提问时才能用）：打开软件，在微信、钉钉、邮件里找人发消息发文件，"
                "在浏览器或别的软件里点和填，整理文件夹……"
                "做之前系统会在对话里问用户允不允许；发送、删除、提交这类，做的时候还会再问一遍。做的时候主窗口会收成小窗口，做完回来，结果交还给你。"
                "task 把要做的事一次说全、说具体：哪个软件、找谁、发什么话、用哪个文件；能一次办完的不要拆成几次调用，也不要同时调两次。"
                "注意：你运行代码的工作区（out/ 目录）在服务器上，用户的电脑上看不到。要用到你做的文件，把文件名写进 files，系统会先存到那台电脑的「下载」文件夹；"
                "task 里不要写 out/ 这种路径，直接写文件名。"
                "时间长的事会先告诉你「还在做」：这时马上用同样的 task、wait=true 再调一次接着等结果。",
    schema=obj({
        "task": string("要在这台电脑上做的事，一次说全"),
        "files": {"type": "array", "items": {"type": "string"},
                  "description": "要用到的、这条对话里做出来的文件的文件名（Excel、Word、PPT、PDF 等，以及 run_python 写到 out/、结果里说「留着了」的网页、文字、代码文件）。系统会先把它们存到这台电脑的「下载」文件夹"},
        "save": {"type": "array",
                 "items": obj({"name": string("文件名，带扩展名，如 页面.html"), "text": string("文件的全部内容")}, "name", "text"),
                 "description": "你直接写的文本类文件（一段话、一个网页、一段代码）：给文件名和全部内容，系统会先存到这台电脑的「下载」文件夹"},
        "wait": boolean("上一次说「还在做」时填 true：不开始新的事，接着等那一件的结果"),
    }, "task"),
    allowed=pc_files.allowed, slow=True, private=("task", "files", "save"),
)
def use_computer(ctx: ToolContext, args: dict) -> ToolOutcome:
    task = arg_str(args, "task") or ""
    detail = rules.clip(task, 60)
    turn = _turn_of(ctx)
    if turn is None:
        return ToolOutcome(MSG_NOT_DESKTOP, summary="不在桌面端里", detail=detail, failed=True)
    with turn.lock:
        job = turn.job
        if job is None:
            if args.get("wait") is True:
                return ToolOutcome("电脑上没有正在做的事，不用等。要做新的一件就不要填 wait。", summary="没有正在做的事", detail=detail, empty=True)
            found = pc_files.collect(ctx, task, args)
            job = turn.job = Job(task, turn.run)
            job.future = asyncio.run_coroutine_threadsafe(_work(ctx.me, job, found, turn.allowed), turn.run.task.get_loop())
        elif args.get("wait") is not True and job.task != task:
            return ToolOutcome(f"电脑上正在做另一件事（{rules.clip(job.task, 100)}），这一件没有开始。"
                               "先用 wait=true 再调一次，等那一件的结果；做完了再办这一件。", summary="上一件还没做完", detail=detail, failed=True)
    detail = rules.clip(job.task, 60)
    base.release_db()                                    # 要等好几分钟：数据库连接先还回去
    assert job.future is not None
    concurrent.futures.wait([job.future], timeout=WAIT_SLICE)
    if not job.future.done():
        did = f"，做到第 {job.steps} 步：{job.last}" if job.steps else ""
        return ToolOutcome(f"电脑上还在做，没有停（{job.stage}{did}）。现在马上用同样的 task、wait=true 再调一次 use_computer 接着等结果；"
                           "在这之前不要写回答，也不要说做完了。", summary="还在做", detail=detail)
    try:
        result = job.future.result()
    except concurrent.futures.CancelledError:
        result = STOPPED
    except Exception:
        with turn.lock:
            turn.job = None
        raise
    with turn.lock:
        if turn.job is job:
            turn.job = None
        turn.allowed = turn.allowed or result.allowed
    return ToolOutcome(result.for_model, summary=result.short, detail=detail, failed=not result.ok)


# ── 接到对话那块上 ───────────────────────────────────

def _context(db: Session, me: CurrentUser, session: Any, body: dict[str, Any]) -> str | None:  # noqa: ARG001
    """这一问是在桌面端里说的：告诉助手它能操作这台电脑（老系统写在系统提示里的那一段）。"""
    return PROMPT if body.get("pc") is True and not body.get("skillTest") and pc_files.allowed(me, db) else None


def _on_turn_end(session_id: uuid.UUID) -> None:
    with _turns_lock:
        turn = _turns.pop(session_id, None)
    if turn is not None and turn.job is not None and turn.job.future is not None:
        turn.job.future.cancel()


def wire() -> None:
    """反复调没关系。"""
    from app.modules.chat import service as chat

    chat.register_prompt_context(_context)
    chat.register_turn_end_listener(_on_turn_end)
