"""给做工具的人用的固定接口（别的块只引这个文件，里面的函数名和参数不会变）。

    from app.modules.attachments import api as attachments

    attachments.list_for_session(db, user, session_id) -> list[AttachmentInfo]
    attachments.read_text(db, user, attachment_id, max_chars=None) -> str
    attachments.read_bytes(db, user, attachment_id) -> bytes
    attachments.save_made_file(db, user, session_id, name, data, mime) -> MadeFile
    attachments.read_made_bytes(db, user, made_id) -> bytes          （读回助手之前做的文件；过了保留期抛 410）

- ``user`` 是 ``CurrentUser``（工具里就是 ``ctx.me``）；``session_id`` 是我们的对话编号（qa_session.id，
  工具里从 ``chat.service.session_for_tool(db, me)`` 拿）。
- 只认本人的：别人的附件、别人的对话，一律按「没有」处理（抛 404 的 ``ApiError``）。
- ``list_for_session`` 把这条对话的附件和它所在项目的项目资料一起列出来（老系统两样都用读附件的工具读）。
- ``AttachmentInfo.kind``：``image`` / ``pdf`` / ``word`` / ``excel`` / ``ppt`` / ``text``。
  ``ready``：文字读出来了（图片是原件在就算）。没 ready 的 ``read_text`` 会抛 ``ApiError``，话里写着为什么
  （扫描件 PDF 的 code 是 ``NEEDS_OCR``）。
- ``save_made_file`` 存好就提交（卡片上的链接马上能下），返回的 ``url`` 直接放进文件卡：
  ``{"kind": "file", "title": name, "url": made.url, "detail": "…", "ok": True}``。
  只有本人能下；过了保留期（系统设置 ``assistant.file.keep_days``，默认 7 天）文件删掉、链接回 410。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.attachments import extract, service
from app.modules.attachments.models import ChatAttachment


@dataclass(frozen=True)
class AttachmentInfo:
    id: uuid.UUID
    name: str
    mime: str
    size: int
    kind: str          # image / pdf / word / excel / ppt / text
    ready: bool


@dataclass(frozen=True)
class MadeFile:
    id: uuid.UUID
    url: str           # /api/chat/made-files/<id>
    name: str
    size: int


def _uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except ValueError as e:
        raise ApiError.not_found("NOT_FOUND", "没有这个文件") from e


def _info(a: ChatAttachment) -> AttachmentInfo:
    return AttachmentInfo(id=a.id, name=a.file_name, mime=a.content_type, size=a.size,
                          kind=extract.kind_of(a.file_name), ready=a.status == "Parsed")


def _mine(db: Session, user: CurrentUser, attachment_id: Any) -> ChatAttachment:
    a = service.mine(db, user, _uuid(attachment_id))
    if a is None:
        raise ApiError.not_found("NOT_FOUND", "没有这个附件")
    return a


def list_for_session(db: Session, user: CurrentUser, session_id: Any) -> list[AttachmentInfo]:
    """这条对话能读的文件：随对话发出的附件 + 对话所在项目的项目资料。对话不是本人的返回空列表。"""
    return [_info(a) for a in service.for_session(db, user, _uuid(session_id), with_project=True)]


def read_text(db: Session, user: CurrentUser, attachment_id: Any, max_chars: int | None = None) -> str:
    """附件里读出来的文字（换章节 / 页的地方有一行「【第 3 页】」）。图片、扫描件、没读成的抛 ``ApiError``。"""
    a = _mine(db, user, attachment_id)
    if extract.is_image(a.file_name):
        raise ApiError.rule("ATTACH_IMAGE", f"「{a.file_name}」是图片，没有文字可读；要看图里的内容用看图的工具")
    if a.status != "Parsed":
        code = "NEEDS_OCR" if a.error == extract.MSG_NEEDS_OCR else "ATTACH_NOT_READY"
        raise ApiError.rule(code, a.error or f"「{a.file_name}」还没读出文字")
    return service.text_of(a, max_chars)


def read_bytes(db: Session, user: CurrentUser, attachment_id: Any) -> bytes:
    """附件的原件。"""
    a = _mine(db, user, attachment_id)
    try:
        return service.storage().read(a.file_key)
    except (OSError, ValueError) as e:
        raise ApiError.not_found("NOT_FOUND", f"「{a.file_name}」的原件找不到了") from e


def save_made_file(db: Session, user: CurrentUser, session_id: Any, name: str, data: bytes, mime: str | None = None) -> MadeFile:
    """把助手做好的文件存下来，返回能放进文件卡的链接。对话不是本人的、不是这种文件、空文件都抛 ``ApiError``。"""
    row = service.save_made(db, user, _uuid(session_id), name, data, mime)
    return MadeFile(id=row.id, url=f"/api/chat/made-files/{row.id}", name=row.file_name, size=row.size)


def read_made_bytes(db: Session, user: CurrentUser, made_id: Any) -> bytes:
    """读回助手之前做的一个文件（「接着改这张图」要用）。只有本人的拿得到；过了保留期抛 410。"""
    row = service.require_made(db, user, _uuid(made_id))
    try:
        return service.storage().read(row.file_key or "")
    except (OSError, ValueError) as e:
        raise ApiError.not_found("NOT_FOUND", f"「{row.file_name}」找不到了") from e


def save_made_page(made_id: Any, n: int, jpeg: bytes) -> None:
    """（可选）存做好的 PPT 第 n 页的预览图（JPEG，1 到 60），文件卡上那一排图取它。"""
    if not 1 <= n <= 60:
        raise ApiError.rule("MADE_PAGE", "预览图的页码要在 1 到 60 之间")
    service.storage().save_at(service.page_key(_uuid(made_id), n), jpeg)


__all__ = ["AttachmentInfo", "MadeFile", "list_for_session", "read_text", "read_bytes", "save_made_file",
           "read_made_bytes", "save_made_page"]
