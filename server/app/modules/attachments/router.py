"""对话附件和助手做的文件的接口。地址、字段照老后端（ChatAttachmentsController、ChatController 的 made-files）。

- ``POST /api/chat/attachments``（表单字段 file）、``GET /api/chat/attachments?sessionId=``、
  ``GET /api/chat/attachments/{id}``（聊天页轮询解析状态）、``GET …/{id}/file``（原件）、``DELETE …/{id}``
- ``GET /api/chat/made-files/{id}``（下载，只有本人）、``…/{id}/mesh``（三维预览的网格）、``…/{id}/pages/{n}``（PPT 每页的图）、
  ``GET /api/chat/made-files?sessionId=``（新加的：这条对话里助手做过哪些文件）

传文件要内部问答权限：附件按内部资料处理，只有公开问答权限的账号（客户）不开放。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.db import get_db, session_scope
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.errors import ApiError
from app.modules.attachments import extract, service
from app.modules.attachments.models import ChatAttachment

log = logging.getLogger("rtqen.attachments")

router = APIRouter()

_internal = require_permission("qa.internal")


# ── 附件 ────────────────────────────────────────────────

@router.post("/api/chat/attachments")
def upload(file: UploadFile = File(...), me: CurrentUser = Depends(_internal),
           db: Session = Depends(get_db)) -> dict[str, Any]:
    """上传一个文件，返回附件信息（文字当场读出来；聊天页照旧按 id 轮询状态也行）。"""
    return service.view(service.upload(db, me, file.filename, file.content_type, file.file))


@router.get("/api/chat/attachments")
def for_session(session_id: uuid.UUID = Query(alias="sessionId"), me: CurrentUser = Depends(_internal),
                db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """这条对话里传过的文件。"""
    return [service.view(a) for a in service.for_session(db, me, session_id)]


@router.get("/api/chat/attachments/{attachment_id:uuid}")
def get(attachment_id: uuid.UUID, me: CurrentUser = Depends(_internal), db: Session = Depends(get_db)) -> dict[str, Any]:
    a = service.mine(db, me, attachment_id)
    if a is None:
        raise ApiError.not_found("NOT_FOUND", "附件不存在")
    return service.view(a)


@router.get("/api/chat/attachments/{attachment_id:uuid}/file")
def download(attachment_id: uuid.UUID, me: CurrentUser = Depends(_internal), db: Session = Depends(get_db)) -> FileResponse:
    """原件：预览面板里直接翻看。"""
    a = service.mine(db, me, attachment_id)
    st = service.storage()
    if a is None or not st.exists(a.file_key):
        raise ApiError.not_found("NOT_FOUND", "附件不存在")
    return FileResponse(st.path(a.file_key), media_type="application/octet-stream", filename=a.file_name)


@router.delete("/api/chat/attachments/{attachment_id:uuid}", status_code=204)
def delete(attachment_id: uuid.UUID, me: CurrentUser = Depends(_internal), db: Session = Depends(get_db)) -> Response:
    """撤回还没发出的文件。"""
    service.delete(db, me, attachment_id)
    return Response(status_code=204)


# ── 助手做的文件 ──────────────────────────────────────────

# 三维模型（STEP）→ 网页上能看的网格：要在计算沙箱里转。做沙箱的那块用 register_mesh_builder 接进来
_mesh_builder: Callable[[bytes, str], bytes] | None = None


def register_mesh_builder(fn: Callable[[bytes, str], bytes] | None) -> None:
    """``fn(STEP 文件的字节, 文件名) -> 网格 JSON 的字节``。转不了抛 ``ApiError``。"""
    global _mesh_builder
    _mesh_builder = fn


@router.get("/api/chat/made-files")
def made_list(session_id: uuid.UUID | None = Query(default=None, alias="sessionId"),
              me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """助手给我做过的文件（给了 sessionId 就只列那条对话的），新的在前。"""
    return [service.made_view(f) for f in service.list_made(db, me, session_id)]


@router.get("/api/chat/made-files/{made_id:uuid}")
def made_file(made_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> FileResponse:
    """下载助手做的文件。只有让助手做文件的那个人能下；过了保留期文件就删了。"""
    f = service.require_made(db, me, made_id)
    return FileResponse(service.storage().path(f.file_key or ""),
                        media_type=service.MADE_TYPES.get(f.kind, "application/octet-stream"), filename=f.file_name)


@router.get("/api/chat/made-files/{made_id:uuid}/mesh")
def made_mesh(made_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    """三维模型转成网页上能看的网格：第一次看时转，之后直接取存好的。只有做这个文件的人能看。"""
    f = service.made_of(db, me, made_id)
    if f is None or f.kind != "step":
        raise ApiError.not_found("NOT_FOUND", "找不到这个三维模型")
    f = service.require_made(db, me, made_id)
    st = service.storage()
    key = f"made/{f.id.hex}-mesh.json"
    if not st.exists(key):
        if _mesh_builder is None:
            raise ApiError(503, "SANDBOX_UNAVAILABLE", "三维预览要在计算沙箱里转换，沙箱还没接上。可以先下载 STEP 文件用 CAD 软件打开。")
        try:
            mesh = _mesh_builder(st.read(f.file_key or ""), f.file_name)
        except ApiError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("转三维网格出错：%s", f.file_name)
            raise ApiError(422, "MESH_FAILED", "这个三维模型转不成能预览的样子") from e
        st.save_at(key, mesh)
    return FileResponse(st.path(key), media_type="application/json",
                        headers={"Cache-Control": "private, max-age=86400"})


@router.get("/api/chat/made-files/{made_id:uuid}/pages/{n}")
def made_page(made_id: uuid.UUID, n: int, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> FileResponse:
    """助手做的 PPT 每页的预览图（文件卡上那一排）。"""
    f = service.made_of(db, me, made_id)
    if f is None or n < 1 or n > 60:
        raise ApiError.not_found("NOT_FOUND", "找不到这一页")
    st = service.storage()
    key = service.page_key(f.id, n)
    from app.core.db import utcnow

    if f.file_key is None or f.expires_at < utcnow() or not st.exists(key):
        raise ApiError(410, "EXPIRED", "预览图已经过了保留期")
    return FileResponse(st.path(key), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# ── 接到对话那块上 ─────────────────────────────────────────

# 没有「读附件」的工具时，把附件的文字直接附给模型，最多这么多字（有工具就只给清单，让它自己去读）
INLINE_CHARS = 24_000
READ_TOOL = "read_attachments"


def _has_read_tool() -> bool:
    try:
        from app.tools import base
    except Exception:  # noqa: BLE001 工具那块没装上
        return False
    return READ_TOOL in base.TOOLS


def _line(a: ChatAttachment) -> str:
    if a.status == "Parsed":
        note = "图片" if extract.is_image(a.file_name) else f"{a.char_count} 字"
    else:
        note = "没读出文字：" + (a.error or "还在解析")
    return f"- 《{a.file_name}》（编号 {a.id}，{note}）"


def prompt_context(db: Session, me: CurrentUser, session: Any, body: dict[str, Any]) -> str | None:
    """每一问发给模型之前：把这句话带的附件绑到对话上，再告诉模型这条对话里有哪些文件。"""
    if not me.has("qa.internal"):
        return None
    ids: list[uuid.UUID] = []
    for raw in body.get("attachmentIds") or []:
        with contextlib.suppress(ValueError, TypeError):
            ids.append(raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw)))
    new = service.bind(db, me, session.id, ids) if ids else 0
    rows = service.for_session(db, me, session.id)
    if not rows:
        return None
    head = f"用户在这条对话里上传了文件（这一问新带了 {new} 个）。问题多半和它们有关，可以先看附件：" if new \
        else "用户在这条对话里上传过这些文件："
    lines = [head, *[_line(a) for a in rows]]
    if _has_read_tool():
        lines.append(f"要看内容用读附件的工具（{READ_TOOL}）。")
        return "\n".join(lines)
    # 还没有读附件的工具：这一问新带的文件，文字直接附在下面
    left = INLINE_CHARS
    for a in rows:
        if left <= 0 or a.status != "Parsed" or not a.chunks or (new and a.id not in ids):
            continue
        text = service.text_of(a, left)
        left -= len(text)
        cut = "（后面还有，太长没放全）" if len(text) < a.char_count else ""
        lines.append(f"\n《{a.file_name}》的内容{cut}：\n{text}")
    return "\n".join(lines)


_purge_task: asyncio.Task | None = None


async def _purge_loop() -> None:
    while True:
        try:
            def run() -> int:
                with session_scope() as db:
                    return service.purge_expired(db)

            n = await asyncio.to_thread(run)
            if n:
                log.info("删掉了 %s 份过了保留期的文件", n)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("清过期文件出错")
        await asyncio.sleep(3600)


def wire() -> None:
    """接到对话那块上（启动时调；测试里不走启动流程的自己调）。反复调没关系。"""
    from app.modules.chat import service as chat

    chat.register_prompt_context(prompt_context)


async def on_startup(app: Any) -> None:  # noqa: ARG001
    wire()
    global _purge_task
    _purge_task = asyncio.create_task(_purge_loop(), name="made-files-purge")


async def on_shutdown(app: Any) -> None:  # noqa: ARG001
    global _purge_task
    task, _purge_task = _purge_task, None
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
