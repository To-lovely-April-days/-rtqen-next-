"""对话项目的规则（照老后端 ChatProjectsController）。只有建的人自己能看：别人的一律按「找不到」。

台账（项目台账那一块）还没搬过来，所以留了一个口子：

    from app.modules.chat_projects import service as chat_projects
    chat_projects.register_ledger_lookup(fn)     # fn(db, me, 项目号) -> dict | None；没权限抛 ApiError

``fn`` 返回的字典要有这些键（没有的给 None）：``no``、``customer``、``year``、``device``、``model``、``status``、
``owner``，可以多给 ``params``（规格参数，只给模型看）。没人登记时，关联台账项目号会被明确拒绝。
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.attachments import service as attachments
from app.modules.attachments.models import ChatAttachment
from app.modules.chat.models import QaMessage, QaSession
from app.modules.chat_projects.models import ChatProject

MAX_COPY_BYTES = 25 * 1024 * 1024
MSG_NOT_FOUND = "找不到这个项目"

LedgerLookup = Callable[[Session, CurrentUser, str], "dict[str, Any] | None"]
_ledger_lookup: LedgerLookup | None = None


def register_ledger_lookup(fn: LedgerLookup | None) -> None:
    global _ledger_lookup
    _ledger_lookup = fn


def _clean(s: str | None) -> str | None:
    s = (s or "").strip()
    return s or None


def check_ledger(db: Session, me: CurrentUser, no: str | None) -> str | None:
    """台账项目号能不能关联：能返回 None，不能返回原因。"""
    no = _clean(no)
    if no is None:
        return None
    if _ledger_lookup is None:
        return "项目台账这一块还没接上，暂时关联不了台账项目号"
    try:
        if _ledger_lookup(db, me, no) is not None:
            return None
    except Exception:  # noqa: BLE001 老系统：查台账出什么错都当没权限
        return "你没有查台账的权限，关联不了台账项目号"
    return f"台账里没有项目号「{no}」"


def ledger_of(db: Session, me: CurrentUser, no: str | None) -> dict[str, Any] | None:
    """关联的台账（没有查台账权限、台账里没了、台账没接上：都不给）。"""
    if not no or _ledger_lookup is None:
        return None
    try:
        return _ledger_lookup(db, me, no)
    except Exception:  # noqa: BLE001
        return None


def mine(db: Session, me: CurrentUser, project_id: uuid.UUID) -> ChatProject | None:
    p = db.get(ChatProject, project_id)
    return p if p is not None and p.owner_id == me.id else None


def require(db: Session, me: CurrentUser, project_id: uuid.UUID) -> ChatProject:
    p = mine(db, me, project_id)
    if p is None:
        raise ApiError.not_found("NOT_FOUND", MSG_NOT_FOUND)
    return p


def usable(db: Session, me: CurrentUser, project_id: uuid.UUID) -> bool:
    """对话那块问的：这个项目是不是本人的、还没归档。"""
    p = mine(db, me, project_id)
    return p is not None and p.archived_at is None


def list_mine(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    count = (select(func.count()).select_from(QaSession)
             .where(QaSession.project_id == ChatProject.id, QaSession.hidden_at.is_(None)).scalar_subquery())
    rows = db.execute(select(ChatProject, count).where(ChatProject.owner_id == me.id, ChatProject.archived_at.is_(None))
                      .order_by(ChatProject.updated_at.desc())).all()
    return [{"id": str(p.id), "name": p.name, "ledgerNo": p.ledger_no, "updatedAt": p.updated_at.isoformat(),
             "count": int(n or 0)} for p, n in rows]


def create(db: Session, me: CurrentUser, name: str | None, description: str | None, ledger_no: str | None) -> ChatProject:
    name = (name or "").strip()
    if not name:
        raise ApiError.rule("NAME", "给项目起个名字")
    bad = check_ledger(db, me, ledger_no)
    if bad is not None:
        raise ApiError.rule("LEDGER", bad)
    now = utcnow()
    p = ChatProject(id=new_id(), company_id=me.company_id, owner_id=me.id, name=name[:80],
                    description=_clean(description), ledger_no=_clean(ledger_no), created_at=now, updated_at=now)
    db.add(p)
    db.commit()
    write_audit("chat.project.create", user=me, target_type="chat_project", target_id=p.id,
                detail={"name": p.name, "ledger": p.ledger_no})
    return p


def file_row(a: ChatAttachment) -> dict[str, Any]:
    return {"id": str(a.id), "fileName": a.file_name, "size": a.size, "status": a.status, "error": a.error,
            "createdAt": a.created_at.isoformat()}


def files_of(db: Session, project_id: uuid.UUID) -> list[ChatAttachment]:
    return list(db.scalars(select(ChatAttachment).where(ChatAttachment.project_id == project_id)
                           .order_by(ChatAttachment.created_at, ChatAttachment.id)).all())


def detail(db: Session, me: CurrentUser, project_id: uuid.UUID) -> dict[str, Any]:
    """项目首页：项目本身、这个项目的对话、项目资料、关联的台账。"""
    p = require(db, me, project_id)
    messages = (select(func.count()).select_from(QaMessage).where(QaMessage.session_id == QaSession.id)
                .scalar_subquery())
    sessions = db.execute(select(QaSession, messages).where(
        QaSession.project_id == project_id, QaSession.user_id == me.id, QaSession.hidden_at.is_(None))
        .order_by(QaSession.updated_at.desc())).all()
    led = ledger_of(db, me, p.ledger_no)
    return {
        "project": {"id": str(p.id), "name": p.name, "description": p.description, "ledgerNo": p.ledger_no,
                    "createdAt": p.created_at.isoformat(), "updatedAt": p.updated_at.isoformat()},
        "sessions": [{"id": str(s.id), "title": s.title, "updatedAt": s.updated_at.isoformat(), "messages": int(n or 0)}
                     for s, n in sessions],
        "files": [file_row(a) for a in files_of(db, project_id)],
        "ledger": None if led is None else {k: led.get(k) for k in
                                            ("no", "customer", "year", "device", "model", "status", "owner")},
    }


def edit(db: Session, me: CurrentUser, project_id: uuid.UUID, name: str | None, description: str | None,
         ledger_no: str | None) -> None:
    p = require(db, me, project_id)
    name = (name or "").strip()
    if not name:
        raise ApiError.rule("NAME", "项目名字不能空")
    if (ledger_no or "").strip() != (p.ledger_no or ""):
        bad = check_ledger(db, me, ledger_no)
        if bad is not None:
            raise ApiError.rule("LEDGER", bad)
    p.name = name[:80]
    p.description = _clean(description)
    p.ledger_no = _clean(ledger_no)
    p.updated_at = utcnow()
    db.commit()


def archive(db: Session, me: CurrentUser, project_id: uuid.UUID) -> None:
    """归档：侧栏里不显示了；对话移出项目、还在「最近」里，项目资料留着。"""
    p = require(db, me, project_id)
    p.archived_at = utcnow()
    db.execute(update(QaSession).where(QaSession.project_id == project_id).values(project_id=None))
    db.commit()


def add_file(db: Session, me: CurrentUser, project_id: uuid.UUID, file_name: str | None, content_type: str | None,
             data: Any, audit_name: str | None = None) -> ChatAttachment:
    """传项目资料：和对话附件一样读出文字，只在这个项目里用（不进公司知识库、不用审核）。"""
    p = require(db, me, project_id)
    a = attachments.upload(db, me, file_name, content_type, data, project_id=project_id, audit_name=audit_name)
    p.updated_at = utcnow()
    db.commit()
    return a


def _file(db: Session, me: CurrentUser, project_id: uuid.UUID, file_id: uuid.UUID) -> tuple[ChatProject, ChatAttachment]:
    p = require(db, me, project_id)
    a = db.get(ChatAttachment, file_id)
    if a is None or a.project_id != project_id:
        raise ApiError.not_found("NOT_FOUND", "找不到这个文件")
    return p, a


def delete_file(db: Session, me: CurrentUser, project_id: uuid.UUID, file_id: uuid.UUID) -> None:
    _, a = _file(db, me, project_id, file_id)
    attachments.remove_row(db, a)
    db.commit()


_BAD_NAME_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


def rename_file(db: Session, me: CurrentUser, project_id: uuid.UUID, file_id: uuid.UUID, name: str | None) -> None:
    """项目资料改名：只改显示的名字，扩展名不让丢。"""
    p, a = _file(db, me, project_id, file_id)
    name = _BAD_NAME_CHARS.sub("_", (name or "").strip())
    if not name:
        raise ApiError.rule("NAME", "文件名不能空")
    dot = a.file_name.rfind(".")
    ext = a.file_name[dot:] if dot > 0 else ""
    if ext and not name.lower().endswith(ext.lower()):
        name += ext
    a.file_name = name[:200]
    p.updated_at = utcnow()
    db.commit()


def copy_from_drive(db: Session, me: CurrentUser, project_id: uuid.UUID, doc_id: uuid.UUID) -> ChatAttachment:
    """资料夹里的文件复制一份进项目。按下载原件同一套权限查：看不到的拿不到。"""
    from app.modules.documents import service as documents
    from app.modules.documents.access import is_private
    from app.modules.documents.storage import get_storage

    require(db, me, project_id)
    doc, path = documents.open_for_download(db, me, get_storage(), doc_id)
    name, content_type = doc.file_name, doc.content_type
    audit_name = documents.PRIVATE_NAME if is_private(doc) else None
    with open(path, "rb") as f:
        data = f.read(MAX_COPY_BYTES + 1)
    if len(data) > MAX_COPY_BYTES:
        raise ApiError.rule("TOO_BIG", f"「{name}」超过 25 MB，放不进项目")
    return add_file(db, me, project_id, name, content_type, data, audit_name)


def copy_from_made(db: Session, me: CurrentUser, project_id: uuid.UUID, made_id: uuid.UUID) -> ChatAttachment:
    """助手做的文件放进项目资料（报价单、修订版……）。"""
    require(db, me, project_id)
    f = attachments.made_of(db, me, made_id)
    st = attachments.storage()
    if f is None or f.file_key is None or not st.exists(f.file_key):
        raise ApiError.not_found("NOT_FOUND", "这个文件已经没了")
    return add_file(db, me, project_id, f.file_name, "application/octet-stream", st.read(f.file_key))


def prompt_context(db: Session, me: CurrentUser, session: Any, body: dict[str, Any]) -> str | None:  # noqa: ARG001
    """在项目里提问：把项目说明、关联的台账、项目资料告诉模型（话照老系统 ProjectPromptAsync）。"""
    pid = getattr(session, "project_id", None)
    if pid is None:
        return None
    p = mine(db, me, pid)
    if p is None:
        return None
    out = f"这个对话属于项目「{p.name}」。"
    if p.description and p.description.strip():
        out += f"项目说明（用户写给你的背景，回答要照顾到）：{p.description.strip()}"
    led = ledger_of(db, me, p.ledger_no)
    if led is not None:
        out += (f"\n关联台账 {led.get('no')}：客户 {led.get('customer')}，{led.get('year')} 年，设备 {led.get('device')}"
                + (f" {led['model']}" if led.get("model") else "")
                + (f"，参数 {led['params']}" if led.get("params") else "")
                + (f"，状态 {led['status']}" if led.get("status") else "")
                + (f"，负责人 {led['owner']}" if led.get("owner") else "") + "。")
    files = files_of(db, pid)
    if files:
        names = "、".join(f"《{a.file_name}》" + ("" if a.status == "Parsed" else "（没读出文字）") for a in files)
        out += f"\n项目资料（和附件一样用读附件的工具读；找资料先看这些，再搜公司知识库）：{names}。"
    return out
