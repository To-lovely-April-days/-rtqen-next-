"""对话附件和助手做的文件：上传、读字、绑到对话上、下载前核对是不是本人的。

规则照老系统 ChatAttachmentService：
- 只有本人看得到、撤得掉；别人的按「不存在」处理。
- 单个文件不超过 20MB，没发出去的最多 5 个，格式见 ``extract.EXTENSIONS``；老格式（.doc/.xls/.ppt/.wps）请另存再传。
- 随问题发出去以后就跟着对话保存，不能单独撤回。
- 不进知识库，密级按内部。

和老系统不一样的一处：老系统上传后排队、后台解析；这里上传时当场读出文字（Python 读 Office 文件很快），
所以返回时状态已经是 Parsed 或 Failed，聊天页照旧轮询也没问题。扫描件 PDF 读不了（没有 OCR），明说。
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any, BinaryIO

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.config import settings
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.attachments import extract
from app.modules.attachments.models import ChatAttachment, MadeFile
from app.modules.documents.storage import FileStorage

log = logging.getLogger("rtqen.attachments")

MAX_BYTES = 20 * 1024 * 1024
MAX_PER_MESSAGE = 5
MADE_MAX_BYTES = 200 * 1024 * 1024
KEEP_DAYS_KEY = "assistant.file.keep_days"          # 助手做的文件留几天（老系统同名的设置，默认 7，1 到 90）

MSG_EXPIRED = "这个文件已经过了保留期，删掉了。可以让助手再做一份。"


def storage() -> FileStorage:
    """存原件的地方（settings.files_dir）。每次按当下的配置取，测试里会换目录。"""
    return FileStorage(settings.files_dir)


def clean_name(file_name: str | None) -> str:
    """只留文件名本身（去掉浏览器、Windows 带上来的路径）。"""
    name = PurePosixPath((file_name or "").replace("\\", "/")).name.strip()
    return re.sub(r"[\x00-\x1f]", "", name)


# ── 附件 ────────────────────────────────────────────────

def view(a: ChatAttachment) -> dict[str, Any]:
    """聊天页认的样子（types.ts 的 ChatAttachment）。"""
    return {"id": str(a.id), "fileName": a.file_name, "size": a.size, "status": a.status, "error": a.error,
            "charCount": a.char_count, "qaSessionId": str(a.qa_session_id) if a.qa_session_id else None,
            "createdAt": a.created_at.isoformat()}


def check_upload(name: str, size: int) -> None:
    if not name:
        raise ApiError.rule("ATTACH_NAME", "文件名为空")
    ext = extract.ext_of(name)
    if ext not in extract.EXTENSIONS:
        if ext in extract.OLD_EXTENSIONS:
            raise ApiError.rule("ATTACH_FORMAT", f"「{name}」是老格式，读不了——用 Office 另存为 .docx / .xlsx / .pptx 再传")
        raise ApiError.rule("ATTACH_FORMAT", f"「{name}」的格式不支持，可以传 Word、Excel、PowerPoint、PDF 或图片")
    if size <= 0:
        raise ApiError.rule("ATTACH_EMPTY", f"「{name}」是空文件")
    if size > MAX_BYTES:
        raise ApiError.rule("ATTACH_SIZE", f"「{name}」超过 20MB，传不了——可以拆成几份，或只传需要的章节")


def parse_into(a: ChatAttachment, data: bytes) -> None:
    """读出文字，结果记在这一行上（不提交）。"""
    a.started_at = utcnow()
    try:
        got = extract.extract(a.file_name, data)
    except extract.NeedsOcr as e:
        a.status, a.error, a.chunks, a.char_count = "Failed", str(e), None, 0
        return
    except extract.ExtractError as e:
        a.status, a.error, a.chunks, a.char_count = "Failed", f"「{a.file_name}」读不了：{e}", None, 0
        return
    except Exception:  # noqa: BLE001 读文件的库各种错都可能抛
        log.exception("读附件出错：%s", a.file_name)
        a.status, a.error, a.chunks, a.char_count = "Failed", f"「{a.file_name}」读不了：文件可能坏了", None, 0
        return
    if not extract.is_image(a.file_name) and got.char_count == 0:
        a.status, a.error, a.chunks, a.char_count = "Failed", f"「{a.file_name}」里没有读到文字", None, 0
        return
    a.status, a.error = "Parsed", got.note
    a.chunks = got.chunks or None
    a.char_count = got.char_count
    a.parsed_at = utcnow()


def upload(db: Session, me: CurrentUser, file_name: str | None, content_type: str | None,
           content: BinaryIO | bytes, *, project_id: uuid.UUID | None = None, audit_name: str | None = None) -> ChatAttachment:
    """上传一个文件并当场读出文字。提交后返回。``audit_name``：操作记录里不写真名时写什么。"""
    name = clean_name(file_name)
    data = content if isinstance(content, (bytes, bytearray)) else content.read(MAX_BYTES + 1)
    check_upload(name, len(data))
    pending = db.scalar(select(func.count()).select_from(ChatAttachment).where(
        ChatAttachment.uploader_id == me.id, ChatAttachment.qa_session_id.is_(None),
        ChatAttachment.project_id.is_(None))) or 0
    if pending >= MAX_PER_MESSAGE:
        raise ApiError.rule("ATTACH_COUNT", f"一次最多带 {MAX_PER_MESSAGE} 个文件，先发出这一轮再传")
    key, size, _ = storage().save(bytes(data), name)
    if extract.is_image(name):
        mime = extract.image_type(name, content_type)
    else:
        mime = (content_type or "").strip() or "application/octet-stream"
    a = ChatAttachment(id=new_id(), uploader_id=me.id, company_id=me.company_id, file_name=name, content_type=mime,
                       size=size, file_key=key, classification="Internal", status="Parsing", created_at=utcnow(),
                       project_id=project_id)
    parse_into(a, bytes(data))
    db.add(a)
    db.commit()
    write_audit("chat.attachment.upload", user=me, target_type="chat_attachment", target_id=a.id,
                detail={"name": audit_name or name, "size": size})
    return a


def mine(db: Session, me: CurrentUser, attachment_id: uuid.UUID) -> ChatAttachment | None:
    a = db.get(ChatAttachment, attachment_id)
    return a if a is not None and a.uploader_id == me.id and a.company_id == me.company_id else None


def delete(db: Session, me: CurrentUser, attachment_id: uuid.UUID) -> None:
    """撤回还没发出的文件。"""
    a = mine(db, me, attachment_id)
    if a is None:
        raise ApiError.rule("ATTACH_NOT_FOUND", "附件不存在")
    if a.qa_session_id is not None:
        raise ApiError.rule("ATTACH_BOUND", "已经随对话发出的文件跟着对话保存，不能单独撤回")
    key = a.file_key
    db.delete(a)
    db.commit()
    try:
        storage().delete(key)
    except OSError:
        pass                                   # 孤儿文件不挡撤回
    write_audit("chat.attachment.delete", user=me, target_type="chat_attachment", target_id=attachment_id)


def remove_row(db: Session, a: ChatAttachment) -> None:
    """删一行连同原件（项目资料用；不提交）。"""
    key = a.file_key
    db.delete(a)
    try:
        storage().delete(key)
    except OSError:
        pass


def _session_of(db: Session, me: CurrentUser, session_id: uuid.UUID) -> Any | None:
    from app.modules.chat.models import QaSession

    s = db.get(QaSession, session_id)
    return s if s is not None and s.user_id == me.id else None


def for_session(db: Session, me: CurrentUser, session_id: uuid.UUID, *, with_project: bool = False) -> list[ChatAttachment]:
    """这条对话里传过的文件（对话不是本人的就是空的）。``with_project``：对话归在项目里时把项目资料也算上。"""
    s = _session_of(db, me, session_id)
    if s is None:
        return []
    cond = ChatAttachment.qa_session_id == session_id
    if with_project and s.project_id is not None:
        cond = cond | (ChatAttachment.project_id == s.project_id)
    return list(db.scalars(select(ChatAttachment).where(cond, ChatAttachment.uploader_id == me.id)
                           .order_by(ChatAttachment.created_at, ChatAttachment.id)).all())


def bind(db: Session, me: CurrentUser, session_id: uuid.UUID, ids: list[uuid.UUID]) -> int:
    """把这句话带的附件绑到对话上，返回新绑上的个数。别人的、已绑到别的对话上的、项目资料一律不认。不提交。"""
    take = list(dict.fromkeys(ids))[:MAX_PER_MESSAGE]
    if not take:
        return 0
    rows = db.scalars(select(ChatAttachment).where(
        ChatAttachment.id.in_(take), ChatAttachment.uploader_id == me.id,
        ChatAttachment.qa_session_id.is_(None), ChatAttachment.project_id.is_(None))).all()
    for a in rows:
        a.qa_session_id = session_id
    db.flush()
    return len(rows)


def text_of(a: ChatAttachment, max_chars: int | None = None) -> str:
    """附件的全文：一块接一块，换了章节 / 页时先写一行「【第 3 页】」。"""
    parts: list[str] = []
    last: Any = object()
    for c in a.chunks or []:
        if not isinstance(c, dict):
            continue
        text = str(c.get("text") or "")
        if not text:
            continue
        section = c.get("section")
        if section and section != last:
            parts.append(f"【{section}】")
        last = section
        parts.append(text)
    out = "\n\n".join(parts)
    if max_chars is not None and max_chars >= 0 and len(out) > max_chars:
        out = out[:max_chars]
    return out


# ── 助手做的文件 ──────────────────────────────────────────

MADE_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "pdf": "application/pdf", "csv": "text/csv", "png": "image/png", "jpg": "image/jpeg", "svg": "image/svg+xml",
    "dxf": "application/dxf", "step": "model/step", "md": "text/markdown", "txt": "text/plain",
    "html": "text/html", "json": "application/json", "zip": "application/zip",
}
_ZIP_KINDS = ("xlsx", "docx", "pptx")


def made_kind(file_name: str) -> str | None:
    """文件名 → 种类（老系统 MadeFiles.KindOf，多认了几种图片和文本）；不认的返回 None。"""
    ext = extract.ext_of(file_name).lstrip(".")
    if ext == "stp":
        return "step"
    if ext == "jpeg":
        return "jpg"
    return ext if ext in MADE_TYPES else None


def basic_problems(data: bytes, kind: str) -> list[str]:
    """不依赖外部服务的检查：是不是这种文件（老系统 MadeFiles.BasicProblems 的头一道）。"""
    if not data:
        return ["文件是空的"]
    if kind in _ZIP_KINDS and not data.startswith(b"PK"):
        return [f"不是合法的 {kind} 文件（打不开）"]
    if kind == "pdf" and not data.lstrip()[:5].startswith(b"%PDF"):
        return ["不是合法的 PDF 文件（打不开）"]
    if kind == "png" and not data.startswith(b"\x89PNG"):
        return ["不是合法的 PNG 图片"]
    return []


def keep_days(db: Session) -> int:
    return max(1, min(90, runtime_config.get_int(db, KEEP_DAYS_KEY, 7)))


def save_made(db: Session, me: CurrentUser, session_id: uuid.UUID, name: str, data: bytes, mime: str | None = None,
              *, info: dict[str, Any] | None = None, message_id: uuid.UUID | None = None) -> MadeFile:
    """存一份助手做的文件（检查过是这种文件才存）。提交后返回。"""
    if _session_of(db, me, session_id) is None:
        raise ApiError.not_found("NOT_FOUND", "没有这条对话")
    file_name = clean_name(name)[:200]
    if not file_name:
        raise ApiError.rule("MADE_NAME", "文件名为空")
    kind = made_kind(file_name)
    if kind is None:
        kind = next((k for k, t in MADE_TYPES.items() if mime and t == mime.split(";")[0].strip().lower()), None)
    if kind is None:
        raise ApiError.rule("MADE_FORMAT", f"「{file_name}」这种文件不能当成做好的文件交给用户")
    if len(data) > MADE_MAX_BYTES:
        raise ApiError.rule("MADE_SIZE", f"「{file_name}」太大了，存不下")
    problems = basic_problems(data, kind)
    if problems:
        raise ApiError.rule("MADE_BAD_FILE", f"「{file_name}」" + "；".join(problems))
    row_id = new_id()
    st = storage()
    key = f"made/{row_id.hex}_{st._safe(file_name)}"
    size, _ = st.save_at(key, data)
    now = utcnow()
    row = MadeFile(id=row_id, company_id=me.company_id, user_id=me.id, session_id=session_id, message_id=message_id,
                   file_name=file_name, kind=kind, size=size, file_key=key, ok=True, info=info, created_at=now,
                   expires_at=now + timedelta(days=keep_days(db)))
    db.add(row)
    db.commit()
    write_audit("qa.file.made", user=me, target_type="made_file", target_id=row.id,
                detail={"kind": kind, "size": size})          # 不记名字：可能是照没分享的文件起的
    return row


def made_of(db: Session, me: CurrentUser, made_id: uuid.UUID) -> MadeFile | None:
    """只有让助手做文件的那个人拿得到。"""
    f = db.get(MadeFile, made_id)
    return f if f is not None and f.user_id == me.id and f.company_id == me.company_id and f.ok else None


def require_made(db: Session, me: CurrentUser, made_id: uuid.UUID, missing: str = "找不到这个文件") -> MadeFile:
    f = made_of(db, me, made_id)
    if f is None:
        raise ApiError.not_found("NOT_FOUND", missing)
    if f.file_key is None or f.expires_at < utcnow() or not storage().exists(f.file_key):
        raise ApiError(410, "EXPIRED", MSG_EXPIRED)
    return f


def page_key(made_id: uuid.UUID, n: int) -> str:
    """PPT 每页的预览图存在哪（和老系统同一个键）。"""
    return f"made/{made_id.hex}-p{n}.jpg"


def made_view(f: MadeFile) -> dict[str, Any]:
    gone = f.file_key is None or f.expires_at < utcnow()
    return {"id": str(f.id), "sessionId": str(f.session_id), "messageId": str(f.message_id) if f.message_id else None,
            "fileName": f.file_name, "kind": f.kind, "size": f.size, "url": f"/api/chat/made-files/{f.id}",
            "createdAt": f.created_at.isoformat(), "expiresAt": f.expires_at.isoformat(), "expired": gone}


def list_made(db: Session, me: CurrentUser, session_id: uuid.UUID | None = None) -> list[MadeFile]:
    q = select(MadeFile).where(MadeFile.user_id == me.id, MadeFile.company_id == me.company_id, MadeFile.ok.is_(True))
    if session_id is not None:
        q = q.where(MadeFile.session_id == session_id)
    return list(db.scalars(q.order_by(MadeFile.created_at.desc()).limit(200)).all())


def purge_expired(db: Session) -> int:
    """过了保留期的：删文件和预览图，行留着（file_key 置空）。返回删了几份。提交。"""
    rows = db.scalars(select(MadeFile).where(MadeFile.file_key.isnot(None), MadeFile.expires_at < utcnow())).all()
    st = storage()
    for f in rows:
        try:
            st.delete(f.file_key or "")
            for n in range(1, 61):
                key = page_key(f.id, n)
                if not st.exists(key):
                    break
                st.delete(key)
            mesh = f"made/{f.id.hex}-mesh.json"
            if st.exists(mesh):
                st.delete(mesh)
        except OSError:
            log.warning("删过期文件没成：%s", f.file_key)
        f.file_key = None
    db.commit()
    return len(rows)
