"""正在答的每一轮（接 goose 的那一头）。

一轮回答是一个后台任务（``TurnRun``），不跟着网页的那条连接走：

- 网页连接只是「在听」。连接断了（点了停止、网络断了）→ 让 goose 停下，把做到哪存下来（可以「接着做」）。
- goose 停下来问「让不让用这个工具」→ 发一张确认卡（``ask``），这一段回答先结束；goose 那边的这一问还挂着。
  用户点了选项（聊天页会把选项上的字当成下一句话发来）→ 回给 goose，新开一段回答接着收后面的事件。
  回的不是选项里的话 → 当成不同意、这一问作罢，再把这句话当新的一问。过了时间没人答也作罢。
- 工具自己要问用户（ask_user、内置浏览器点提交之前；工具结果里的 ``rtqen.ask``）→ 发一张问题卡（``ask``），这一段回答结束，
  并让 goose 把这一问停下：模型不再往下写、往下做。用户的回答（点的选项、或者自己写的话）就是下一问，
  goose 那边的会话里留着刚才的工具调用和结果，模型接着做。和上面那种不一样：这里 goose 没有东西挂着等回话。
  同时来了好几个「让不让用」就排队，一次只出一张；等着的时候到的事件留到下一段。
- 在同事自己电脑上跑的对话（``session["local"]``）：goose 是那根线那头的（``app/modules/local_goose``），跑命令、写文件每次都问，
  线断了这一轮就停在那里（``LOCAL_LINK_LOST``）。
- 中途出错 → 发 ``error`` 事件，做完的部分照样存。

工具那边要知道「这一问带了什么设置」（只查哪几个库、关了哪些插件……）用 ``turn_context(对话编号)``。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.core.config import settings as core_settings
from app.core.db import new_id
from app.core.deps import CurrentUser
from app.goose.acp import (THINKING_OPTION, AcpClient, AcpClosed, AcpError, PermissionRequest, PromptDone,
                           ToolCallUpdate, option_values)
from app.goose.runner import GooseInstance, GooseUnavailable, get_runner
from app.goose.settings import goose_settings
from app.goose.translate import Out, Translator, ask_from_permission, short_tool_name
from app.goose.workdir import WorkdirError
from app.core.audit import write_audit
from app.modules.chat import levels, service
from app.modules.local_goose import gate
from app.modules.local_goose.link import MAX_QUEUED, MSG_UNASKED, LocalGoose, links

log = logging.getLogger("rtqen.chat.turns")

MSG_INTERNAL = "服务处理出错，这一轮中断了。可以点「接着做」从断的地方继续，或稍后重试。"
MSG_MODEL_DOWN = "连不上公司的模型，这一轮没有做完。请稍后再试；一直不行请联系管理员。"
MSG_LOST = "这条对话之前的上下文找不到了，这一问从头开始。"
MSG_PARTLY = "这条对话助手那边的记录找不到了，已经把最近几轮重新告诉它，更早的它不记得。"
MSG_WORKDIR = "助手这一轮要用的公司规矩和技能没有备好，所以没有作答。请稍后再试；一直不行请联系管理员。"
MSG_NO_TOOLS = "公司的工具这次没有连上，助手只能直接回答。"
MSG_ASK_EXPIRED = "（过了时间没有回答，这一步没有做）"

MSG_LINK_LOST = "和你的电脑断开了，做到这里为止。连上以后可以接着做。"
MSG_ASK_LOST = "（和电脑断开了，这一步没有做）"
MSG_NOT_ASKING = "没能确认助手跑命令、改文件前会先问你，所以没有作答。请重新打开 RTQEN 再试；一直不行请联系管理员。"

_END = object()


class AskGone(Exception):
    """要答的那张确认卡已经不在了（答过了、作罢了、换成下一张了）。"""


_MODEL_DOWN_WORDS = ("network error", "could not connect", "connection refused", "timed out", "timeout",
                     "dns error", "connection reset", "service unavailable")


def _model_unreachable(e: AcpError) -> bool:
    text = f"{e.message} {e.data or ''}".lower()
    return any(w in text for w in _MODEL_DOWN_WORDS)


def pick_level(body: dict[str, Any], question: str) -> tuple[levels.LevelChoice, levels.LevelSettings]:
    """这一问用哪一档思考（照老规矩：输入框里选的 / 后台的默认档位 / 按问题自动定）和这一档的参数。"""
    from app.core.db import session_scope

    with session_scope() as db:
        config = levels.load(db)
    requested = body.get("level") if isinstance(body.get("level"), str) else None
    choice = config.choose(requested, question, bool(body.get("attachmentIds")))
    return choice, config.levels[choice.level]


async def apply_level(acp: Any, goose_session_id: str | None, effort: str) -> tuple[str | None, bool]:
    """把这一档的思考强度设到 goose 的会话上。返回（设成了什么, 设上没有）。
    goose 报不出「思考强度」这一项、或者这个模型只有一个值可选：不设，返回 (None, False)。"""
    options = getattr(acp, "session_options", None)
    setter = getattr(acp, "set_config_option", None)
    if not goose_session_id or not isinstance(options, dict) or setter is None:
        return None, False
    current, values = option_values(options.get(goose_session_id) or [], THINKING_OPTION)
    want = levels.goose_effort(effort, values)
    if want is None:
        return None, False
    if want == current:
        return want, True
    try:
        after = await setter(goose_session_id, THINKING_OPTION, want)
    except (AcpError, AcpClosed) as e:
        log.warning("思考强度没设上（%s）：%s", want, e)
        return None, False
    now, _ = option_values(after, THINKING_OPTION)
    return (want, True) if now == want else (None, False)       # goose 不认的值会原样不动（实测）


async def use_model(inst: GooseInstance, acp: Any, goose_session_id: str) -> None:
    """老对话重开以后，把现在该用的模型设上去。goose 把模型名记在每个会话里，换了设置、重起以后
    老会话还是报老的；设一遍才换成新的（1.64.0 实测）。"""
    model = inst.model
    options = (getattr(acp, "session_options", None) or {}).get(goose_session_id) or []
    provider, _ = option_values(options, "provider")
    if model is None or not model.name or option_values(options, "model")[0] is None:
        return
    try:
        if provider is not None and provider != model.provider:
            await acp.set_config_option(goose_session_id, "provider", model.provider)
        await acp.set_config_option(goose_session_id, "model", model.name)
    except AcpError as e:
        log.warning("对话 %s 没换成现在的模型 %s，还用它原来的：%s", goose_session_id, model.name, e)


@dataclass
class Segment:
    """一段回答：网页的一次请求听到的那一串事件，对应存下来的一条 qa_message。"""

    message_id: uuid.UUID
    question: str
    events: list[Out] = field(default_factory=list)
    listeners: list[asyncio.Queue] = field(default_factory=list)
    closed: bool = False
    saved: bool = False

    def emit(self, kind: str, payload: Any) -> None:
        if self.closed:
            return
        out = Out(kind, payload)
        self.events.append(out)
        for q in self.listeners:
            q.put_nowait(out)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            for q in self.listeners:
                q.put_nowait(_END)

    def listen(self) -> asyncio.Queue:
        """开始听：已经发过的先补上。"""
        q: asyncio.Queue = asyncio.Queue()
        for out in self.events:
            q.put_nowait(out)
        if self.closed:
            q.put_nowait(_END)
        self.listeners.append(q)
        return q

    def unlisten(self, q: asyncio.Queue) -> None:
        with contextlib.suppress(ValueError):
            self.listeners.remove(q)


class TurnRun:
    def __init__(self, manager: "ChatManager", me: CurrentUser, session_id: uuid.UUID, goose_session_id: str | None,
                 question: str, prompt_no: int, body: dict[str, Any], local: dict[str, str] | None = None) -> None:
        self.manager = manager
        self.me = me
        self.session_id = session_id
        self.goose_session_id = goose_session_id
        self.question = question
        self.prompt_no = prompt_no
        self.body = body                          # 这一问的请求体（工具按它知道带了什么设置）
        self.state = "starting"                   # starting → running ⇄ asking → done
        self.segment = Segment(new_id(), question)
        self.translator = Translator()
        self.pending: PermissionRequest | None = None
        self.ask: dict[str, Any] | None = None
        self.stopping = False
        self.task: asyncio.Task | None = None
        self._acp: AcpClient | None = None
        self._ask_timer: asyncio.TimerHandle | None = None
        self._ask_message_id: uuid.UUID | None = None
        self._ask_marked = False                  # 那张卡写过结果了
        self._slot: asyncio.Semaphore | None = None      # 占着的并发名额（等用户确认时让出来）
        self.level: str | None = None             # 这一问定下来的思考档位（fast / standard / deep / max）
        self.local = local                        # 在哪台同事电脑上跑（deviceId / deviceName / folder）；None = 服务器上
        self.goose: LocalGoose | None = None      # 那台电脑上的 goose
        self._queue: list[PermissionRequest] = []          # 后面还等着问的
        self._held: list[Any] = []                # 等确认的时候到的事件，留到下一段
        self._held_bytes = 0
        self._lock = asyncio.Lock()               # 收事件、答确认卡一个一个来
        self.asked = False                        # 工具停下来问用户了：问题卡已发、这一段已存，只等 goose 收住

    # 给外面用的 ----------------------------------------------------------

    @property
    def active(self) -> bool:
        return self.state != "done"

    def start(self) -> None:
        self.task = asyncio.create_task(self._main(), name=f"turn-{self.session_id}")

    async def stop(self, wait: float = 20.0) -> None:
        """让这一轮停下（点了停止、连接断了、又来了新的一问）。等它收好尾再返回。"""
        if self.state == "done" or self.task is None:
            return
        self.stopping = True
        self._cancel_ask_timer()
        try:
            waiting = [*([self.pending] if self.pending is not None else []), *self._queue]
            self.pending, self._queue = None, []
            for req in waiting:
                await self._reply(req, None)
            if self._acp is not None and self.goose_session_id and self.state in ("running", "asking"):
                await self._acp.cancel(self.goose_session_id)
        except AcpClosed:
            pass
        try:
            await asyncio.wait_for(asyncio.shield(self.task), wait)
        except asyncio.TimeoutError:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
        except asyncio.CancelledError:
            me_task = asyncio.current_task()
            if me_task is not None and me_task.cancelling():
                raise                               # 是等的人自己被取消了
        except Exception:  # noqa: BLE001 那一轮自己出的错它自己记过了
            pass

    async def answer(self, option_id: str, text: str, ask_id: str | None = None) -> Segment:
        """用户点了确认卡上的选项：回给 goose，新开一段回答接着做；后面还排着的，接着出下一张。
        ``ask_id``：本机助手的卡要对上编号。那张卡已经不在了抛 ``AskGone``。"""
        shown = self.pending
        async with self._lock:
            req = self.pending
            if (req is None or req is not shown or self.state != "asking" or self.stopping or self._acp is None
                    or ask_id != self.action_id):
                raise AskGone
            self._cancel_ask_timer()
            if self._ask_message_id is not None:
                await service.in_thread(service.mark_answered, self._ask_message_id, text)
            await self._note_decision(req, option_id)
            self.pending, self.ask = None, None
            self.segment = Segment(new_id(), text)
            self.state = "running"
            await self._take_slot()
            if self.state == "done":             # 排队等名额的时候这一轮已经结束了
                self._free_slot()
                return self.segment
            self._meta()
            for out in self.translator.resume_after_ask():
                self.segment.emit(out.kind, out.payload)
            segment = self.segment
            with contextlib.suppress(AcpClosed):     # 断了的话收事件的那一头会收场
                await self._reply(req, None if self.stopping else option_id)
                held, self._held, self._held_bytes = self._held, [], 0
                for ev in held:
                    await self._take(ev)
                if self._queue and not self.asked and not self.stopping:
                    await self._show_ask(self._queue.pop(0))
            return segment

    @property
    def action_id(self) -> str | None:
        """正在显示的那张确认卡的编号（只有本机助手的卡有）。"""
        return ((self.ask or {}).get("action") or {}).get("askId")

    async def abandon_ask(self, text: str | None) -> None:
        """确认卡不答了（回了别的话、点了停止、过了时间）：当成不同意，这一问作罢。"""
        async with self._lock:
            if self.state != "asking" or self.stopping:
                return
            if self.action_id is not None and self.pending is not None:
                await self._note_decision(self.pending, None)
            if self._ask_message_id is not None:
                await service.in_thread(service.mark_answered, self._ask_message_id, text or MSG_ASK_EXPIRED)
                self._ask_marked = True
            self.stopping = True
        await self.stop()

    # 里面 ---------------------------------------------------------------

    def _meta(self) -> None:
        self.segment.emit("meta", {"sessionId": str(self.session_id), "intent": "assistant", "mode": "assistant",
                                   "local": self.local})

    def _emit_all(self, outs: list[Out]) -> None:
        for out in outs:
            self.segment.emit(out.kind, out.payload)

    async def _take_slot(self) -> None:
        if self._slot is None:
            sem = self.manager.slot()
            await sem.acquire()
            self._slot = sem

    def _free_slot(self) -> None:
        sem, self._slot = self._slot, None
        if sem is not None:
            sem.release()

    def _cancel_ask_timer(self) -> None:
        timer, self._ask_timer = self._ask_timer, None
        if timer is not None:
            timer.cancel()

    async def _instance(self) -> GooseInstance:
        """这一问用哪份 goose。对话在哪跑就在哪跑，那台电脑没连着就报断线，绝不改到服务器上。"""
        if self.local is None:
            return await get_runner().ensure(self.me.id)
        self.goose = await links.goose_for_turn(self.me.id, self.local["deviceId"])
        return self.goose

    async def _prepare_files(self, inst: GooseInstance) -> None:
        wd = await service.in_thread(service.prepare_workdir, self.me, self.session_id, self.body, inst)
        if self.goose is not None and wd is not None:
            try:
                await self.goose.link.put_files(wd.files)
            except WorkdirError as e:
                raise service.WorkdirNotReady(str(e)) from e

    async def _main(self) -> None:
        tr = self.translator
        stop_reason, usage = "end_turn", {}
        try:
            self._meta()
            self._emit_all(tr.start())
            await service.in_thread(service.begin_turn, self.me, self.session_id)
            context = await service.in_thread(service.prompt_context, self.me, self.session_id, self.body)
            # 前几轮查到的依据：追问时模型会直接引前面的号，这一轮也要认
            prior, cut = await service.in_thread(service.prior_evidence, self.me, self.session_id)
            tr.seed_evidence(prior, cut)
            choice, settings = await service.in_thread(pick_level, self.body, self.question)
            self.level = choice.level
            tr.level_head = levels.describe(choice, False, 0).split(" · ", 1)[0]
            await self._take_slot()
            inst = await self._instance()
            with inst.using():
                # 这个人现在能用的技能、要守的规矩：每一问之前都重写一遍（goose 每次提问都重新读），改了角色马上生效
                # 放不进去（比如容器里的卷写不了）这一问就不答：没带规矩的助手不能作答
                await self._prepare_files(inst)
                acp = await inst.acp()
                self._acp = acp
                before = self.goose_session_id
                notice = await self.manager.open_goose_session(inst, acp, self)
                if self.goose_session_id != before:      # goose 那边是新开的：前面聊过的要告诉它
                    earlier = await service.in_thread(service.earlier_turns, self.session_id)
                    if earlier:
                        context = "\n\n".join(p for p in (earlier, context) if p)
                        notice = MSG_PARTLY if notice == MSG_LOST else notice
                if notice:
                    self.segment.emit("notice", {"message": notice})
                effort, applied = await apply_level(acp, self.goose_session_id, settings.effort)
                self.segment.emit("level", {"level": choice.level, "auto": choice.auto, "reason": choice.reason,
                                            "effort": effort, "applied": applied})
                if self.stopping:
                    stop_reason = "cancelled"
                else:
                    self.state = "running"
                    assert self.goose_session_id is not None
                    async for ev in acp.prompt(self.goose_session_id,
                                               service.prompt_blocks(self.question, context)):
                        inst.touch()
                        async with self._lock:
                            if isinstance(ev, PromptDone):
                                stop_reason, usage = ev.stop_reason, ev.usage
                                break
                            if isinstance(ev, PermissionRequest):
                                await self._on_permission(ev)
                            elif self.state == "asking":
                                await self._hold(ev)
                            else:
                                await self._take(ev)
            await self._finish(stop_reason, usage)
        except GooseUnavailable as e:
            log.error("goose 用不了：%s", e)
            await self._fail("GOOSE_UNAVAILABLE", str(e))
        except service.WorkdirNotReady as e:
            log.error("对话 %s 的技能和规矩没放进工作文件夹，这一问没有作答：%s", self.session_id, e)
            await self._fail("GOOSE_UNAVAILABLE", MSG_WORKDIR)
        except AcpError as e:
            log.error("goose 报错（对话 %s）：%s", self.session_id, e)
            # goose 会把出错的英文原话当成回答发出来：那不是回答，清掉
            head = (e.message or "").strip()[:40]
            if head and head in tr.answer:
                tr.answer = ""
                self.segment.emit("replace", {"text": ""})
            if _model_unreachable(e):
                await self._fail("MODEL_UNAVAILABLE", MSG_MODEL_DOWN)
            else:
                await self._fail("INTERNAL_ERROR", MSG_INTERNAL)
        except AcpClosed as e:
            log.error("和 goose 的连接断了（对话 %s）：%s", self.session_id, e)
            if self.local is None:
                await self._fail("INTERNAL_ERROR", MSG_INTERNAL)
            else:
                unasked = self.goose is not None and self.goose.link.code == "UNASKED"
                await self._fail("LOCAL_LINK_LOST", MSG_UNASKED if unasked else MSG_LINK_LOST)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await asyncio.shield(self._save(interrupted=True, only_if_progress=True))
            raise
        except Exception:  # noqa: BLE001 流已经开始了，错只能当事件发出去
            log.exception("这一轮回答出错（对话 %s）", self.session_id)
            await self._fail("INTERNAL_ERROR", MSG_INTERNAL)
        finally:
            self._free_slot()
            self._cancel_ask_timer()
            with contextlib.suppress(Exception):
                await self._close_ask()
            self.pending, self._queue, self._held = None, [], []
            self.state = "done"
            self.segment.close()
            self.manager.forget(self)
            service.notify_turn_end(self.session_id)

    async def _close_ask(self) -> None:
        """这一轮结束时确认卡还没答：卡片写明没做；等着的时候别的步骤做完了的，补进那张卡所在的那一段。"""
        if self.state != "asking" or self._ask_message_id is None:
            return
        if self.local is not None and not self._ask_marked:
            if self.pending is not None:
                await self._note_decision(self.pending, None)
            await service.in_thread(service.mark_answered, self._ask_message_id,
                                    service.MSG_NOT_AGREED if self.stopping else MSG_ASK_LOST)
        if self._held:
            for ev in self._held:
                self.translator.feed(ev)
            await service.in_thread(service.save_steps, self._ask_message_id, self.translator.step_rows())

    async def _take(self, ev: Any) -> None:
        """收下一个事件：转成聊天页的发出去。"""
        tr = self.translator
        self._emit_all(tr.feed(ev))
        if self.asked:
            return                                       # 已经停下来问用户了：等 goose 收住，后面的不要
        if tr.tool_ask is not None:
            await self._on_tool_ask(tr.tool_ask)
            queue, self._queue = self._queue, []
            with contextlib.suppress(AcpClosed):
                for req in queue:
                    await self._reply(req, None)
                assert self._acp is not None and self.goose_session_id is not None
                await self._acp.cancel(self.goose_session_id)
            return
        if isinstance(ev, ToolCallUpdate) and ev.status in ("completed", "failed"):
            await self._save(interrupted=True)           # 做完一步存一次进度：后端这时候挂了也不白做

    async def _hold(self, ev: Any) -> None:
        """正等用户确认：到的事件先留着，下一段再发。"""
        self._held.append(ev)
        self._held_bytes += getattr(ev, "wire_size", 0)
        if self._held_bytes > MAX_QUEUED:
            assert self._acp is not None and self.goose_session_id is not None
            for req in [self.pending, *self._queue]:
                if req is not None:
                    await self._reply(req, None)
            await self._acp.cancel(self.goose_session_id)
            raise RuntimeError("等用户确认的时候，goose 发来的东西太多")

    async def _reply(self, req: PermissionRequest, option_id: str | None) -> None:
        if self.goose is not None:
            self.goose.book.answered(req, option_id == "allow_once")
        if self._acp is not None:
            await self._acp.respond_permission(req.request_id, option_id)

    async def _on_permission(self, req: PermissionRequest) -> None:
        """goose 问让不让用这个工具：直接放行的放行，要问人的出确认卡（正显示着一张的话先排队）。"""
        if self.stopping or self.asked:
            await self._reply(req, None)
            return
        # 加载技能只是让模型看一份答题指南，不碰任何东西：「每个工具都问」的模式下也不拿它去问用户
        verdict = self.goose.book.judge(req) if self.goose is not None else (
            gate.AUTO if self._loads_skill(req) else gate.ASK)
        if verdict != gate.ASK:
            want = "allow_once" if verdict == gate.AUTO else "reject_once"
            option = next((o.option_id for o in req.options if o.kind == want), None)
            if verdict == gate.REFUSE:
                await self._note_decision(req, option, auto=True)
            if option is not None or verdict == gate.REFUSE:
                await self._reply(req, option)
                return
        if self.state == "asking":
            self._queue.append(req)
            if self.action_id is not None:
                self.ask["action"]["waiting"] = len(self._queue)        # type: ignore[index]
            return
        await self._show_ask(req)

    def _tool_of(self, req: PermissionRequest) -> tuple[str, str]:
        info = self.translator.known_tool(req.tool_call_id) or {}
        return req.tool_name or info.get("short", ""), info.get("extension", "")

    def _loads_skill(self, req: PermissionRequest) -> bool:
        return (short_tool_name(self._tool_of(req)[0], req.extension) in ("load_skill", "load")
                and req.extension != "steward")

    async def _show_ask(self, req: PermissionRequest) -> None:
        """发一张确认卡，这一段先结束，等用户回话。"""
        self.pending = req
        if self.goose is not None and self.local is not None:
            await asyncio.sleep(0.1)              # 模型一次叫了几个工具时，几个问题是挨着来的：等一下，好写明后面还有几件
            if self.stopping:
                if self.pending is req:       # 点停止的那一头还没回过它
                    self.pending = None
                    await self._reply(req, None)
                return
            self.ask = self.goose.book.card(req, ask_id=str(uuid.uuid4()), device_name=self.local["deviceName"],
                                            folder=self.local["folder"], platform=self.goose.link.platform)
        else:
            self.ask = ask_from_permission(req, *self._tool_of(req))
        seg = self.segment
        seg.emit("ask", self.ask)
        # 本机助手的记在答的时候（qa.local.ask，带完整的命令）
        await self._save(ask=self.ask, audit=None if self.goose is not None else "qa.assistant.ask",
                         audit_detail={"question": self.ask["question"][:200], "options": len(self.ask["options"]),
                                       "questions": 1})
        self._ask_message_id, self._ask_marked = seg.message_id, False
        self.state = "asking"
        seg.emit("done", {"messageId": str(seg.message_id)})
        seg.close()
        self._free_slot()
        loop = asyncio.get_running_loop()
        self._ask_timer = loop.call_later(
            max(0.05, goose_settings.chat_ask_minutes * 60),
            lambda: self.manager.spawn(self.abandon_ask(None)))

    async def _note_decision(self, req: PermissionRequest, option_id: str | None, *, auto: bool = False) -> None:
        """本机助手的每一问都记操作记录：要做什么、答了什么。文件内容不记，只记多长。"""
        if self.goose is None or self.local is None:
            return
        action = (self.ask or {}).get("action") if not auto else None
        card = action or self.goose.book.card(req, ask_id="", device_name="", folder=self.local["folder"],
                                              platform=self.goose.link.platform)["action"]
        raw = req.raw_input if isinstance(req.raw_input, dict) else {}
        sizes = {k: len(raw[k]) for k in ("content", "before", "after") if isinstance(raw.get(k), str)}
        decision = "太长，没有问，直接拒绝" if auto else {"allow_once": "同意", "reject_once": "不同意"}.get(option_id or "", "没有答")
        command = card["command"]
        await service.in_thread(
            write_audit, "qa.local.ask", "Success" if option_id == "allow_once" else "Denied", user=self.me,
            target_type="qa_session", target_id=str(self.session_id), detail={
                "tool": card["kind"], "command": command[:gate.MAX_COMMAND] if command else None, "path": card["path"],
                "commandLength": len(command) if command else None, "contentLength": sizes or None,
                "decision": decision, "deviceId": self.local["deviceId"], "deviceName": self.local["deviceName"],
                "askId": card["askId"] or None})

    async def _on_tool_ask(self, ask: dict[str, Any]) -> None:
        """工具自己停下来问用户：发问题卡，这一段到此结束（存成等回答的一轮）。用户的回答是下一问。"""
        self.asked = True
        seg = self.segment
        self._emit_all(self.translator.finish("ask"))
        seg.emit("ask", ask)
        # 操作记录由工具自己记过了（qa.assistant.ask），这里不再记
        await self._save(ask=ask)
        seg.emit("done", {"messageId": str(seg.message_id)})
        seg.close()

    async def _finish(self, stop_reason: str, usage: dict[str, Any]) -> None:
        tr = self.translator
        if self.state == "asking" or self.segment.closed:
            return                                   # 确认卡没人答就作罢了：那一段早就存过、结束了
        cancelled = stop_reason == "cancelled"
        self._emit_all(tr.finish(stop_reason, usage))
        verify = tr.final_verify or {}
        completed = None
        detail: dict[str, Any] = {"steps": max(0, len(tr.steps) - 1), "evidence": len(tr.evidence),
                                  "cited": verify.get("cited", 0), "unverified": len(verify.get("issues") or [])}
        if tr.final_verify is not None:              # 正常答完的（喊停、出错的没有核对结果）
            completed = service.AnswerInfo(verify=dict(verify), evidence=dict(tr.final_evidence or {}),
                                           searches=list(dict.fromkeys(tr.searches))[:10],
                                           cited=int(verify.get("cited", 0)))
            if completed.searched:                   # 查过资料的多记一项：答上了没有（老系统一样）
                detail["answered"] = completed.cited > 0
        await self._save(interrupted=cancelled, final=True, completed=completed,
                         audit=None if cancelled else "qa.assistant.complete", audit_detail=detail)
        self.segment.emit("done", {"messageId": str(self.segment.message_id)})

    async def _fail(self, code: str, message: str) -> None:
        seg = self.segment
        if not seg.closed:
            with contextlib.suppress(Exception):
                self.translator.finish("error")
                await self._save(interrupted=True, only_if_progress=True)
            seg.emit("error", {"code": code, "message": message})

    async def _save(self, *, interrupted: bool = False, final: bool = False, ask: dict[str, Any] | None = None,
                    only_if_progress: bool = False, audit: str | None = None,
                    audit_detail: dict[str, Any] | None = None,
                    completed: "service.AnswerInfo | None" = None) -> None:
        tr, seg = self.translator, self.segment
        has_progress = bool(tr.answer.strip()) or len(tr.steps) > 1 or bool(tr.artifacts)
        if only_if_progress and not has_progress and not seg.saved:
            return
        level = self.level or (self.body.get("level") if isinstance(self.body.get("level"), str) else None)
        payload = tr.payload(interrupted=interrupted, ask=ask, level=level, extra={"prompt": self.prompt_no})
        answer = service.ask_text(ask) if ask is not None else tr.answer
        if final and not interrupted and not answer.strip():
            answer = "这次没能整理出回答，请换个说法再问一次。"
        try:
            await service.in_thread(
                service.save_message, session_id=self.session_id, message_id=seg.message_id, question=seg.question,
                answer=answer, payload=payload, me=self.me, audit=audit, audit_detail=audit_detail,
                completed=completed)
            seg.saved = True
        except Exception:  # noqa: BLE001
            if final or ask is not None:
                raise
            log.exception("存进度失败（不耽误回答，最后还会再存）")


class ChatManager:
    """所有正在答的轮次。一条对话同一时刻只有一轮。"""

    def __init__(self) -> None:
        self.runs: dict[uuid.UUID, TurnRun] = {}
        self._sem: asyncio.Semaphore | None = None
        self._sem_loop: asyncio.AbstractEventLoop | None = None
        self._background: set[asyncio.Task] = set()
        self._begin_locks: dict[uuid.UUID, asyncio.Lock] = {}

    def run_of(self, session_id: uuid.UUID) -> TurnRun | None:
        run = self.runs.get(session_id)
        if run is not None and (run.task is None or run.task.done()):
            self.runs.pop(session_id, None)        # 任务已经没了（比如它所在的事件循环关了）
            return None
        return run

    def forget(self, run: TurnRun) -> None:
        if self.runs.get(run.session_id) is run:
            del self.runs[run.session_id]

    def slot(self) -> asyncio.Semaphore:
        """同时在答的有上限，多的排队。"""
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(max(1, goose_settings.chat_max_running))
            self._sem_loop = loop
        return self._sem

    def spawn(self, coro: Any) -> asyncio.Task:
        """丢到后台去做（留着引用，免得做到一半被回收）。"""
        task = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def begin(self, me: CurrentUser, session: dict[str, Any], question: str, body: dict[str, Any]) -> TurnRun:
        """开始新的一轮。这条对话上一轮还没完就先让它停下、存好。"""
        sid = session["id"]
        lock = self._begin_locks.setdefault(sid, asyncio.Lock())       # 同一条对话同时来两问：一个一个来
        try:
            async with lock:
                old = self.run_of(sid)
                if old is not None:
                    await old.stop()
                # 上一轮是工具停下来问用户的：这一句就是回答（打开历史时那张卡显示「已回答」）
                await service.in_thread(service.answer_open_ask, sid, question)
                prompt_no, goose_session_id = await service.in_thread(service.turn_start, sid)
                local = session.get("local")
                if local:                    # 规矩和技能是那台电脑上整份 goose 共用的：后台试技能只在服务器上试
                    body = {k: v for k, v in body.items() if k != "skillTest"}
                run = TurnRun(self, me, sid, goose_session_id, question, prompt_no, body, local)
                self.runs[sid] = run
                run.start()
                return run
        finally:
            if not lock.locked():
                self._begin_locks.pop(sid, None)

    async def open_goose_session(self, inst: GooseInstance, acp: AcpClient, run: TurnRun) -> str | None:
        """让 goose 那边的会话就绪：没有就新建（点名只开哪些工具，附上身份令牌）；有就确认它在这份 goose 里开着、
        令牌还新鲜（不新鲜就重开一下，把新令牌换进去）。返回要提示用户的话（没有就是 None）。"""
        if isinstance(inst, LocalGoose):
            return await self._open_local(inst, acp, run)
        cwd = str(inst.session_dir(str(run.session_id)))
        notice: str | None = None
        gid = run.goose_session_id
        if gid:
            expires = inst.opened.get(gid, 0.0)
            if (expires - time.time() > core_settings.tool_token_minutes * 30      # 还剩一半以上的时间
                    and inst.logins.get(gid) == run.me.session_id):                # 还是那次登录发的
                return None
            try:
                await self._load(inst, acp, gid, cwd, run.me, run.session_id)
                return None
            except AcpError as e:
                if not e.not_found:
                    raise
                notice = MSG_LOST
        # goose 自带的跑命令、写文件：配置里开了也不给客户账号
        exts, expires = service.enabled_extensions(run.me, run.session_id, developer=not run.me.is_customer)
        return await self._new_goose_session(inst, acp, run, cwd, exts, expires, notice)

    @staticmethod
    async def _new_goose_session(inst: GooseInstance, acp: AcpClient, run: TurnRun, cwd: str, exts: list[dict[str, Any]],
                                 expires: float, notice: str | None) -> str | None:
        created = await acp.new_session(cwd, enabled_extensions=exts)
        if not created.session_id:
            raise AcpError(-32000, "goose 没有给出会话编号", method="session/new")
        failed = [r for r in created.extension_results if isinstance(r, dict) and r.get("success") is False]
        if failed:
            log.warning("goose 会话有工具没连上：%s", failed)
            if any(r.get("name") == "steward" for r in failed):
                notice = MSG_NO_TOOLS if notice is None else notice
        run.goose_session_id = created.session_id
        inst.opened[created.session_id] = expires or (time.time() + 3600)
        inst.logins[created.session_id] = run.me.session_id
        await service.in_thread(service.set_goose_session, run.session_id, created.session_id)
        return notice

    async def _open_local(self, inst: LocalGoose, acp: AcpClient, run: TurnRun) -> str | None:
        """同上，goose 在同事的电脑上。每根新线上第一问都要重开（换上新令牌、新的工具地址）；重开后它可能自己接着做
        上次没做完的，先收住；「每次都问」每一问都重新设一遍并核对，设不上就不答。"""
        assert run.local is not None
        cwd, notice, gid = run.local["folder"], None, run.goose_session_id
        fresh = (gid is not None and inst.opened.get(gid, 0.0) - time.time() > core_settings.tool_token_minutes * 30)
        if gid and not fresh:
            server, expires = service.steward_server(run.me, run.session_id, inst.mcp_url)
            try:
                await inst.reopen(gid, cwd, [server] if server else [])
                inst.opened[gid] = expires
            except AcpError as e:
                if not e.not_found:
                    raise
                gid, notice = None, MSG_LOST
        if not gid:
            exts, expires = service.enabled_extensions(run.me, run.session_id, tools=list(gate.RISKY), url=inst.mcp_url)
            notice = await self._new_goose_session(inst, acp, run, cwd, exts, expires, notice)
            gid = run.goose_session_id
        assert gid is not None
        await inst.settle(gid)
        if not fresh:
            await use_model(inst, acp, gid)
        after = await acp.set_config_option(gid, "mode", "approve")
        if option_values(after, "mode")[0] != "approve":
            log.error("本机助手的会话 %s 没能设成每次都问", gid)
            raise GooseUnavailable(MSG_NOT_ASKING)
        return notice

    @staticmethod
    async def _load(inst: GooseInstance, acp: AcpClient, gid: str, cwd: str, me: CurrentUser, session_id: uuid.UUID,
                    **kw: Any) -> list[Any]:
        """重开一条老会话：换上新的身份令牌、现在该用的模型。返回重放的历史。"""
        server, expires = service.steward_server(me, session_id)
        events = await acp.load_session(gid, cwd, mcp_servers=[server] if server else [], **kw)
        await use_model(inst, acp, gid)
        inst.opened[gid] = expires or (time.time() + 3600)
        inst.logins[gid] = me.session_id
        return events

    async def load_history(self, me: CurrentUser, session_id: uuid.UUID, goose_session_id: str,
                           timeout: float = 20.0) -> list[Any] | None:
        """让 goose 把这条对话的历史重发一遍。goose 用不了、会话正忙、找不到，都返回 None（改用我们存的）。"""
        if self.run_of(session_id) is not None:
            return None
        try:
            inst = await get_runner().ensure(me.id)
            with inst.using():
                acp = await inst.acp()
                if acp.busy(goose_session_id):
                    return None
                return await self._load(inst, acp, goose_session_id, str(inst.session_dir(str(session_id))), me,
                                        session_id, timeout=timeout)
        except (GooseUnavailable, AcpError, AcpClosed, NotImplementedError) as e:
            log.warning("从 goose 取历史没成（对话 %s）：%s", session_id, e)
            return None

    async def shutdown(self) -> None:
        """应用退出：正在答的都停下、存好，再把 goose 都关掉（同事电脑上的只断线，由那头的客户端关）。"""
        for run in list(self.runs.values()):
            with contextlib.suppress(Exception):
                await run.stop(wait=5.0)
        self.runs.clear()
        links.end_all()
        for task in list(self._background):
            task.cancel()
        with contextlib.suppress(Exception):
            await get_runner().shutdown()


manager = ChatManager()


def turn_context(session_id: uuid.UUID | str) -> dict[str, Any] | None:
    """这条对话正在答的这一问带的设置（请求体原样，camelCase 的键：filters、attachmentIds、off、level、
    pptTemplate、drawing、browserTab、projectId、skill、pc……）。没有在答返回 None。工具里用。"""
    try:
        sid = session_id if isinstance(session_id, uuid.UUID) else uuid.UUID(str(session_id))
    except ValueError:
        return None
    run = manager.runs.get(sid)
    return dict(run.body) if run is not None and run.active else None


__all__ = ["ChatManager", "Segment", "TurnRun", "manager", "turn_context", "_END"]
