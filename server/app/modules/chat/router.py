"""对话的接口。地址、字段、事件名都照老后端（ChatController、QaSessionsController），聊天页原样能用。

- ``POST /api/chat/completions``：问一句，SSE 流式返回。事件见 docs/架构.md 的对照表。
  停止 = 网页把这条连接断开（聊天页就是这么做的）；服务端收到断开让 goose 停下、把做到哪存下来。
  助手停下来问「让不让用这个工具」时发 ``ask`` 然后这一段结束；用户点的选项会当成下一句话再发到这个接口。
- ``POST /api/chat/stop``、``POST /api/chat/answer``、``GET /api/chat/pending``：给不走上面那两条默认路子的界面用的明确接口。
- ``/api/qa-sessions…``：对话清单、历史（timeline）、改名、删除（只是从自己的清单里拿掉）、归项目、反馈、画图栏存图。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import StreamingResponse
from pydantic import Field
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.goose.translate import OPTION_LABELS, match_option, replay_turns
from app.modules.chat import service
from app.modules.chat.turns import _END, AskGone, Segment, TurnRun, manager
from app.modules.local_goose import gate
from app.modules.local_goose.service import check_local

router = APIRouter()

MSG_NO_QA = "你的角色没有问答权限。本次请求已被记录。"
PING_SECONDS = 15.0


# ── 问一句（SSE）────────────────────────────────────────────

class LocalBody(CamelModel):
    device_id: str = Field(max_length=64)


class AskBody(CamelModel):
    """聊天页发来的一问。除了 question 都可以不给；用不上的字段也照收（界面是沿用的）。"""

    session_id: uuid.UUID | None = None
    question: str
    filters: dict[str, Any] | None = None           # {query, kbIds, docCategory}
    forced_intent: str | None = None
    attachment_ids: list[uuid.UUID] | None = None
    skill_test: dict[str, Any] | None = None        # 后台试技能：{code, on}
    level: str | None = None
    browser_tab: str | None = None
    project_id: uuid.UUID | None = None
    skill: str | None = None
    ppt_template: uuid.UUID | None = None
    off: list[str] | None = None
    drawing: str | None = None
    pc: bool | None = False
    agent: str | None = None
    local: LocalBody | None = None                  # 新对话在哪台电脑上跑；老对话以存着的为准，不看这里


def sse_frame(kind: str, payload: Any) -> str:
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


async def _listen(run: TurnRun, seg: Segment) -> AsyncIterator[str]:
    """把一段回答的事件写成 SSE。连接断了（点了停止、网络断了）就让这一轮停下、存好。"""
    q = seg.listen()
    try:
        while True:
            try:
                out = await asyncio.wait_for(q.get(), PING_SECONDS)
            except asyncio.TimeoutError:
                yield ": ping\n\n"                  # 一直没东西发时垫一下，中间的代理不会把连接掐掉
                continue
            if out is _END:
                return
            yield sse_frame(out.kind, out.payload)
    finally:
        seg.unlisten(q)
        if not seg.closed and not seg.listeners and run.state in ("starting", "running"):
            manager.spawn(run.stop())


def _stream(run: TurnRun, seg: Segment) -> StreamingResponse:
    return StreamingResponse(_listen(run, seg), media_type="text/event-stream; charset=utf-8",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _require_chat(me: CurrentUser, path: str) -> None:
    if not service.can_chat(me):
        await service.in_thread(write_audit, "authz.denied", "Denied", user=me,
                                detail={"permission": "qa.*", "path": path})
        raise ApiError(403, "FORBIDDEN", MSG_NO_QA)


@router.post("/api/chat/completions")
async def completions(body: AskBody, me: CurrentUser = Depends(current_user)) -> StreamingResponse:
    await _require_chat(me, "/api/chat/completions")
    question = body.question.strip()
    if not question:
        raise ApiError.rule("QUESTION_REQUIRED", "请输入问题")
    data = body.model_dump(by_alias=True, mode="json")
    if body.local is not None and me.is_customer:
        raise ApiError(403, "FORBIDDEN", "客户账号不能用本机助手")
    old, local = await service.in_thread(service.stored_local, me, body.session_id)
    if local is not None or (not old and body.local is not None):
        # 在同事电脑上跑的：那台电脑现在能用才往下走，不行就什么都不动
        local = await check_local(me, local, body.local.device_id if body.local else None)
    session = await service.in_thread(service.open_session, me, body.session_id, question,
                                      project_id=body.project_id, agent=body.agent, skill=body.skill, local=local)
    run = manager.run_of(session["id"])
    if run is not None and run.state == "asking" and run.pending is not None:
        # 本机助手的确认卡只认 /api/chat/answer：这里发来的字不当同意，哪怕正好是「允许这一次」
        action = run.action_id is not None
        option = None if action else match_option(question, run.pending)
        if option is not None:                       # 点了确认卡上的选项：接着刚才那一问做
            with contextlib.suppress(AskGone):
                return _stream(run, await run.answer(option, question))
        # 回了别的话：刚才那一步当不同意，这句当新的一问
        await run.abandon_ask(service.MSG_NOT_AGREED if action else question)
    run = await manager.begin(me, session, question, data)
    return _stream(run, run.segment)


@router.get("/api/chat/levels")
def levels(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:  # noqa: ARG001
    """输入框里的「思考」：默认档位、能不能自己选、深度档开没开，以及现在的模型有哪几档（options，从低到高）。"""
    from app.modules.chat import levels as lv

    return lv.load(db).view()


@router.get("/api/chat/plugins")
def plugins(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> list[dict[str, str]]:
    """「＋ → 插件」里的开关：这个人能用的联网搜索、内置浏览器这类。"""
    return service.plugins_for(db, me)


class SessionBody(CamelModel):
    session_id: uuid.UUID


class AnswerBody(CamelModel):
    session_id: uuid.UUID
    option_id: str | None = None        # goose 给的选项编号（allow_once / allow_always / reject_once / reject_always）
    answer: str | None = None           # 或者选项上的字
    ask_id: str | None = None           # 本机助手的确认卡：正在显示的那张的编号，必须对上


async def _own(me: CurrentUser, session_id: uuid.UUID) -> None:
    def check() -> None:
        from app.core.db import session_scope

        with session_scope() as db:
            service.require_session(db, me, session_id)

    await service.in_thread(check)


@router.post("/api/chat/stop")
async def stop(body: SessionBody, me: CurrentUser = Depends(current_user)) -> dict[str, bool]:
    """让这条对话正在答的那一轮停下（做完的部分存着，可以「接着做」）。"""
    await _own(me, body.session_id)
    run = manager.run_of(body.session_id)
    if run is None:
        return {"stopped": False}
    if run.state == "asking":
        await run.abandon_ask("（点了停止，这一步没有做）")
    else:
        await run.stop()
    return {"stopped": True}


@router.get("/api/chat/pending")
async def pending(session_id: uuid.UUID = Query(alias="sessionId"), me: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """这条对话是不是正等着用户确认；等着的话是哪张确认卡、有哪些选项。"""
    await _own(me, session_id)
    run = manager.run_of(session_id)
    if run is None or run.state != "asking" or run.pending is None:
        return {"running": run is not None, "ask": None, "options": []}
    return {"running": True, "ask": run.ask,
            "options": [{"optionId": o.option_id, "kind": o.kind,
                         "label": OPTION_LABELS.get(o.kind, (o.name or o.option_id, None))[0]}
                        for o in run.pending.options if run.action_id is None or o.kind in gate.ANSWERS]}


@router.post("/api/chat/answer")
async def answer(body: AnswerBody, me: CurrentUser = Depends(current_user)) -> StreamingResponse:
    """回答确认卡（让不让用这个工具），接着收后面的回答（SSE，和 completions 一样的事件）。"""
    await _require_chat(me, "/api/chat/answer")
    await _own(me, body.session_id)
    run = manager.run_of(body.session_id)
    if run is None or run.state != "asking" or run.pending is None:
        raise ApiError(409, "NO_PENDING_ASK", "现在没有在等你确认的事")
    req, action_id = run.pending, run.action_id
    if action_id is not None:
        if body.option_id not in gate.ANSWERS:
            raise ApiError.rule("BAD_OPTION", "没有这个选项")
        if body.ask_id != action_id:
            raise ApiError(409, "ASK_CHANGED", "要确认的已经不是这一件了，请看最新的那张卡片")
    option = next((o for o in req.options if body.option_id and body.option_id in (o.option_id, o.kind)), None)
    option_id = option.option_id if option else match_option(body.answer or "", req)
    if option_id is None:
        raise ApiError.rule("BAD_OPTION", "没有这个选项")
    chosen = next(o for o in req.options if o.option_id == option_id)
    text = (body.answer or "").strip() or OPTION_LABELS.get(chosen.kind, (chosen.name or option_id, None))[0]
    if action_id is not None:
        text = OPTION_LABELS[chosen.kind][0]
    try:
        return _stream(run, await run.answer(option_id, text, action_id))
    except AskGone:
        raise ApiError(409, "ASK_CHANGED", "要确认的已经不是这一件了，请看最新的那张卡片") from None


# ── 对话清单和历史 ──────────────────────────────────────────

class HideBody(CamelModel):
    ids: list[uuid.UUID] | None = None


class ProjectBody(CamelModel):
    project_id: uuid.UUID | None = None


class RenameBody(CamelModel):
    title: str


class FeedbackBody(CamelModel):
    helpful: bool
    reason: str | None = None
    comment: str | None = None
    notify: bool = False


class BlockBody(CamelModel):
    data: dict[str, Any] | None = None
    note: str | None = None


@router.get("/api/qa-sessions")
def list_sessions(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    return service.list_sessions(db, me)


@router.post("/api/qa-sessions/hide")
def hide(body: HideBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, int]:
    """侧栏「批量删除」：从自己的清单里拿掉。问答记录本身留着（回答质量、审计还要用）。"""
    ids = list(dict.fromkeys(body.ids or []))
    if not ids or len(ids) > 500:
        raise ApiError(400, "BAD_REQUEST", "没有选要删的任务")
    return {"hidden": service.hide_sessions(db, me, ids)}


@router.post("/api/qa-sessions/messages/{message_id:uuid}/feedback", status_code=204)
def feedback(message_id: uuid.UUID, body: FeedbackBody, me: CurrentUser = Depends(current_user),
             db: Session = Depends(get_db)) -> Response:
    service.feedback(db, me, message_id, body.helpful, body.reason, body.comment, body.notify)
    return Response(status_code=204)


@router.get("/api/qa-sessions/{session_id:uuid}")
def messages(session_id: uuid.UUID, me: CurrentUser = Depends(current_user),
             db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    return service.messages_view(db, me, session_id)


@router.put("/api/qa-sessions/{session_id:uuid}")
@router.patch("/api/qa-sessions/{session_id:uuid}")
def rename(session_id: uuid.UUID, body: RenameBody, me: CurrentUser = Depends(current_user),
           db: Session = Depends(get_db)) -> dict[str, Any]:
    """改标题。"""
    return service.session_row(service.rename_session(db, me, session_id, body.title))


@router.delete("/api/qa-sessions/{session_id:uuid}", status_code=204)
async def delete(session_id: uuid.UUID, me: CurrentUser = Depends(current_user)) -> Response:
    """删除一条对话：和批量删除一样，只是从自己的清单里拿掉；正在答的那一轮停下。"""
    def do() -> int:
        from app.core.db import session_scope

        with session_scope() as db:
            service.require_session(db, me, session_id)
            return service.hide_sessions(db, me, [session_id])

    await service.in_thread(do)
    run = manager.run_of(session_id)
    if run is not None:
        manager.spawn(run.stop())
    return Response(status_code=204)


@router.put("/api/qa-sessions/{session_id:uuid}/project", status_code=204)
def set_project(session_id: uuid.UUID, body: ProjectBody, me: CurrentUser = Depends(current_user),
                db: Session = Depends(get_db)) -> Response:
    """把对话放进项目、或移出来（projectId 为空）。"""
    service.set_project(db, me, session_id, body.project_id)
    return Response(status_code=204)


@router.get("/api/qa-sessions/{session_id:uuid}/timeline")
async def timeline(session_id: uuid.UUID, source: str | None = None,
                   me: CurrentUser = Depends(current_user)) -> dict[str, Any]:
    """一条对话的完整时间线（聊天页打开历史用）。聊天内容让 goose 重发一遍，转成和当时一样的形状；
    编号、反馈、用时用我们存的。goose 这会儿用不了就全按我们存的。``?source=saved`` 只按我们存的。"""
    data = await service.in_thread(service.timeline_inputs, me, session_id)
    replay = None
    # 在同事电脑上跑的一律按我们存的给：在哪都能看，不去问那台电脑
    if data["goose_session_id"] and source != "saved" and data["local"] is None:
        events = await manager.load_history(me, session_id, data["goose_session_id"])
        if events is not None:
            replay = replay_turns(events)
    return {"turns": service.build_timeline(data["rows"], replay, data["created_at"]), "resume": None,
            "local": data["local"]}


@router.put("/api/qa-sessions/{session_id:uuid}/blocks/{draft}")
def save_block(session_id: uuid.UUID, draft: str, body: BlockBody, me: CurrentUser = Depends(current_user),
               db: Session = Depends(get_db)) -> dict[str, int]:
    """画图栏改了图：存回对话里那张卡片。"""
    return {"rev": service.save_block(db, me, session_id, draft, body.data, body.note)}


@router.get("/api/qa-sessions/{session_id:uuid}/blocks/{draft}/history")
def block_history(session_id: uuid.UUID, draft: str, me: CurrentUser = Depends(current_user),
                  db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    return service.block_history(db, me, session_id, draft)


async def on_shutdown(app: Any) -> None:
    """应用退出：正在答的都停下存好，起过的 goose 都关掉。"""
    await manager.shutdown()
