"""「电脑助手」的接口（照搬老系统 PcController）：桌面端的小窗口里说一件事，助手替用户在那台电脑上一步一步做。

- ``GET  /api/pc/status``：这个人能不能用
- ``POST /api/pc/run``：做一件事（SSE）。服务器要桌面端截屏、动手、问用户时发 ``need``；网页一收到先用 seen 回一声「收到了」，
  让桌面端做完，再用 reply 把结果送回来。另有 ``step`` / ``end`` / ``error``
- ``POST /api/pc/seen``、``POST /api/pc/reply``：桌面端的回话（对话里「交给电脑助手」那一段也走这两个）
- ``POST /api/pc/stop``：问答助手正在替用户操作电脑时，只停电脑上的这一段，回答接着写完

等回话的号只在内存里，后端只能开一个进程（见 ``bridge.py``）。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.db import get_db, session_scope
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.chat import service as chat
from app.modules.pc import agent as pc
from app.modules.pc.bridge import Reply, bridge
from app.modules.pc.memory import memory

log = logging.getLogger("rtqen.pc")
router = APIRouter(prefix="/api/pc")

PING_SECONDS = 15.0
MAX_TASK = 2000
MAX_REPLY_BYTES = 12 * 1024 * 1024       # 回话里带着截屏
_running: set[asyncio.Task] = set()


def _allowed(me: CurrentUser) -> bool:
    return me.has("qa.internal") or me.has("qa.public")


def _bad(message: str) -> ApiError:
    return ApiError(400, "BAD_REQUEST", message)


def make_agent(me: CurrentUser) -> pc.PcAgent:
    return pc.PcAgent(me, bridge, memory)


@router.get("/status")
def status(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, bool]:
    """这个人能不能用（后台开着、有问答权限）。"""
    return {"enabled": _allowed(me) and pc.enabled(db)}


class RunBody(CamelModel):
    what: str | None = None
    # 页面会不会对每个 need 先回一声「收到了」（新页面带 true；没带的是服务器更新前就开着的旧页面）
    ack: bool = False


def _is_on() -> bool:
    with session_scope() as db:
        return pc.enabled(db)


@router.post("/run")
async def run(body: RunBody, me: CurrentUser = Depends(current_user)) -> StreamingResponse:
    if not _allowed(me) or not await chat.in_thread(_is_on):
        raise ApiError(403, "FORBIDDEN", "电脑助手没有开，或者你的账号用不了。")
    what = (body.what or "").strip()
    if not what:
        raise _bad("先说要做什么。")
    if len(what) > MAX_TASK:
        raise _bad("话太长了，说短一点。")
    return StreamingResponse(_events(me, what, body.ack), media_type="text/event-stream; charset=utf-8",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _events(me: CurrentUser, what: str, ack: bool) -> AsyncIterator[str]:
    """做事的是另一个任务，这里只管往外发。连接断了（用户按了停下、关了小窗口）就让它停，它自己记好做到哪。"""
    q: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        q.put_nowait((kind, payload))

    async def work() -> None:
        try:
            await make_agent(me).run(what, ack, emit)
        except Exception:  # noqa: BLE001 流已经开始了，错只能当事件发出去
            log.exception("电脑助手中断")
            q.put_nowait(("error", {"message": "服务出错了，这件事中断了。"}))
        finally:
            q.put_nowait(None)

    task = asyncio.create_task(work(), name=f"pc-{me.id}")
    _running.add(task)
    task.add_done_callback(_running.discard)
    try:
        while True:
            try:
                out = await asyncio.wait_for(q.get(), PING_SECONDS)
            except asyncio.TimeoutError:
                yield ": ping\n\n"                     # 在等用户回答、等模型：垫一下，中间的代理不会把连接掐掉
                continue
            if out is None:
                return
            yield f"event: {out[0]}\ndata: {json.dumps(out[1], ensure_ascii=False)}\n\n"
    finally:
        task.cancel()


class SeenBody(CamelModel):
    id: str | None = None


@router.post("/seen")
def seen(body: SeenBody, me: CurrentUser = Depends(current_user)) -> dict[str, bool]:
    """桌面端说「这件事收到了，正在做」。服务器靠它分清「那台电脑联系不上了」和「那一步做得慢」。"""
    return {"ok": bool(body.id) and bridge.mark_seen(me.id, body.id or "")}


@router.post("/stop")
def stop(me: CurrentUser = Depends(current_user)) -> dict[str, bool]:
    """问答助手正在替用户操作电脑时，用户在小窗口里点了「停下」或按了 Esc：只停电脑上的这一段，回答接着写完。"""
    return {"ok": bridge.stop(me.id)}


def _read_reply(raw: bytes) -> tuple[str, Reply]:
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise _bad("回话读不了")

    def text_of(key: str) -> str | None:
        return body[key] if isinstance(body.get(key), str) else None

    id_ = text_of("id")
    if not id_:
        raise _bad("少了编号")
    image: bytes | None = None
    if encoded := text_of("image"):
        try:
            image = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise _bad("截屏读不了") from None
    text = text_of("text")
    return id_, Reply(body.get("ok") is True, text_of("error"), image or None, body.get("moved") is True,
                      text[:2000] if text is not None else None)


@router.post("/reply")
async def reply(request: Request, me: CurrentUser = Depends(current_user)) -> dict[str, bool]:
    """桌面端的回话 ``{id, ok, error, image, moved, text}``。image 是截屏（JPEG 的 base64），所以整个放宽到 12MB。

    自己读请求体：先认人再收，边收边数，太大的不等它传完。"""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_REPLY_BYTES:
            raise ApiError(413, "TOO_LARGE", "截屏太大了")
    id_, answer = await asyncio.to_thread(_read_reply, bytes(data))
    if not bridge.answer(me.id, id_, answer):
        raise ApiError.not_found("NOT_FOUND", "这一步已经过了（等太久，或者已经回过了）")
    return {"ok": True}


def on_startup(app: Any) -> None:  # noqa: ARG001
    """接到对话那块上：告诉助手「你现在开在用户的桌面端里」；一轮结束时电脑上的操作跟着停。"""
    from app.tools import pc_tools

    pc_tools.wire()


async def on_shutdown(app: Any) -> None:  # noqa: ARG001
    for task in list(_running):
        task.cancel()
    if _running:
        await asyncio.wait(list(_running), timeout=5)
