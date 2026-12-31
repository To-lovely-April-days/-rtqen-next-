"""把资料这块接到别的块上（启动时调一次 ``wire()``）。

- 组织那块的「审批」（/api/approvals/files…）：待审文件、通过、驳回、我审过的，由这里登记进去；
- 工具那块查资料的范围（app/tools/access.py）：换成按密级、公司、部门可见、审核状态、下架来算的真实现。

别的块没装也不要紧，跳过就是。测试里要用时自己调 ``wire()``，用完 ``unwire()``。
"""
from __future__ import annotations

import importlib
import logging
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.core.kb_gateway import get_kb_gateway
from app.modules.documents import access as acc
from app.modules.documents import review, service
from app.modules.documents.enums import ReviewStatus
from app.modules.documents.models import DocMetadata
from app.modules.documents.storage import get_storage

log = logging.getLogger("rtqen.documents.wiring")

DENIED_DATASET = ""   # 不认识或不让看的文件：说它在一个谁都没有的库里，工具那边的核对一定不过


# ── 给组织那块的审批 ──

def _pending(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    return service.list_documents(db, me, review=ReviewStatus.PENDING)


def _approve(db: Session, me: CurrentUser, doc_ids: list[uuid.UUID]) -> int:
    return review.approve(db, me, get_kb_gateway(), get_storage(), doc_ids)


def _reject(db: Session, me: CurrentUser, doc_ids: list[uuid.UUID], reason: str | None) -> int:
    return review.reject(db, me, doc_ids, reason)


def _history(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    return review.history(db, me)


# ── 给工具那块的查资料范围 ──

def _allowed_scope(db: Session, user: CurrentUser, *_: Any, **__: Any):
    return acc.allowed_scope(db, user)


def _describe_chunk(db: Session, user: CurrentUser, chunk: Any):
    from app.tools.access import ChunkInfo

    doc = acc.Access(db, user).document_for(getattr(chunk, "doc_id", "") or "")
    if doc is None:
        return ChunkInfo(title=getattr(chunk, "doc_name", None), file_name=getattr(chunk, "doc_name", None))
    meta = db.get(DocMetadata, doc.id)
    return ChunkInfo(doc_id=str(doc.id), title=doc.title, file_name=doc.file_name,
                     doc_category=meta.doc_category if meta else None, classification=doc.classification,
                     project_no=meta.project_no if meta else None, year=meta.year if meta else None)


def _locate_document(db: Session, user: CurrentUser, kb: Any, kb_doc_id: str) -> str | None:
    """这份文件在知识库的哪个库里。这个人现在查不到它的（不认识、没审过、下架了、不让他看）一律不给。"""
    access = acc.Access(db, user)
    doc = access.document_for(kb_doc_id)
    if doc is None or not doc.kb_dataset_id or not access.can_search(doc):
        return DENIED_DATASET
    return doc.kb_dataset_id


def wire() -> dict[str, bool]:
    """返回接上了哪几样。"""
    done = {"org": False, "tools": False}
    try:
        hooks = importlib.import_module("app.modules.org.hooks")
        hooks.register_file_review(pending=_pending, approve=_approve, reject=_reject, history=_history)
        done["org"] = True
    except (ImportError, AttributeError):
        log.info("组织那块没装或没有审批的登记口，文件审批只走 /api/documents/review/*")
    try:
        tools_access = importlib.import_module("app.tools.access")
        tools_access.install(allowed_scope=_allowed_scope, describe_chunk=_describe_chunk,
                             locate_document=_locate_document)
        done["tools"] = True
    except (ImportError, AttributeError):
        log.info("工具那块没装或没有换实现的口，查资料范围没接上")
    return done


def unwire() -> None:
    """测试用：把接上的都拿掉。"""
    try:
        hooks = importlib.import_module("app.modules.org.hooks")
        hooks.clear()
    except (ImportError, AttributeError):
        pass
    try:
        tools_access = importlib.import_module("app.tools.access")
        tools_access.reset()
    except (ImportError, AttributeError):
        pass
