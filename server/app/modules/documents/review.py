"""上传审核（照老系统 CorpusReviewService 和 ApprovalsController 里文件那部分）。

规则：
- 员工上传、要分享给别人的是「待审核」，通过前别人查不到；没分享的（仅自己）不用审，也不会出现在这里；
- 谁来审：资料管理员（corpus.manage）全部；部门主管只管本部门及下级部门的人交的；
- 通过 → 自动送去读，新版本通过时旧版下架；驳回 → 必须写原因，上传人看得到；
- 不归自己审的那几份悄悄跳过，返回实际处理了几份，不报错；
- 上传人自己只能撤回待审核、已驳回的（原件一起删）；别人的文件按「不存在」处理；
- 每一步写操作记录。
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway
from app.modules.accounts.models import AppUser
from app.modules.documents import access as acc
from app.modules.documents import kbsync, service
from app.modules.documents.enums import ParseStatus, ReviewStatus
from app.modules.documents.models import Document
from app.modules.documents.storage import FileStorage

log = logging.getLogger("rtqen.documents.review")


def pending_count(db: Session) -> int:
    """全部待审核的份数（后台首页待办、页签角标）。"""
    return int(db.scalar(select(func.count(Document.id)).where(
        Document.review == ReviewStatus.PENDING, Document.deleted_at.is_(None),
        Document.superseded_at.is_(None))) or 0)


def pending_for(db: Session, me: CurrentUser, scope: acc.ApprovalScope | None = None) -> list[dict[str, Any]]:
    """归我审的待审核文件。不是审批人返回空。"""
    scope = scope if scope is not None else acc.approval_scope(db, me)
    if not scope.is_approver:
        return []
    rows = service.list_documents(db, me, review=ReviewStatus.PENDING)
    return [r for r in rows if scope.covers(r["uploadedById"])]


def summary(db: Session, me: CurrentUser) -> dict[str, Any]:
    """「审批」入口要的：我是不是审批人、归我审的文件有几份。客户申请那一项归组织那块（这里不算）。"""
    scope = acc.approval_scope(db, me)
    if not scope.is_approver:
        return {"isApprover": False, "isHead": False, "files": 0}
    return {"isApprover": True, "isAdmin": scope.all, "isHead": scope.is_head,
            "files": len(pending_for(db, me, scope))}


def _pending_in_scope(db: Session, me: CurrentUser, doc_ids: Sequence[uuid.UUID]) -> list[Document]:
    scope = acc.approval_scope(db, me)
    if not scope.is_approver:
        write_audit("authz.denied", "Denied", user=me, detail={"permission": "approval", "path": "review"})
        raise ApiError.forbidden("FORBIDDEN_APPROVAL", "你没有审批权限。本次请求已被记录。")
    want = (Document.review == ReviewStatus.PENDING, acc.not_private_to_others(me.id),
            Document.deleted_at.is_(None), Document.superseded_at.is_(None))      # 被更新的版本顶掉的不用再审
    ids = [i for i, by in db.execute(select(Document.id, Document.uploaded_by_id).where(
        Document.id.in_(list(doc_ids)), *want)).all() if scope.covers(by)]
    if not ids:
        return []
    # 只锁归我审的，锁住再看一次：上传人这时正好收回去的，不能又被改成「已驳回」「已通过」
    return list(db.scalars(select(Document).where(Document.id.in_(ids), *want).order_by(Document.id)
                           .with_for_update(of=Document).execution_options(populate_existing=True)).all())


def approve(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage,
            doc_ids: Sequence[uuid.UUID]) -> int:
    pending = _pending_in_scope(db, me, doc_ids)
    if not pending:
        return 0
    now = utcnow()
    for d in pending:
        d.review = ReviewStatus.APPROVED
        d.review_note = None
        d.reviewed_by_id = me.id
        d.reviewed_at = now
    replaced = service.supersede(db, pending, now)
    db.commit()
    write_audit("doc.approve", user=me,
                detail={"count": len(pending), "titles": [d.title for d in pending[:20]]})
    # 通过即送去读，不用再点一次；找回后重新过审的已经读过，直接放开
    for d in pending:
        if d.kb_doc_id and d.parse_status == ParseStatus.PARSED:
            kbsync.apply_enabled(kb, d)
        elif d.kb_doc_id and d.parse_status in ParseStatus.BUSY:
            kbsync.refresh(db, kb, d)             # 自己先用着的，正在读：别再送一遍，读完会自己放开
        else:
            service._push_safely(db, kb, storage, d, me.id)
    for o in replaced:
        kbsync.apply_enabled(kb, o)
    db.commit()
    return len(pending)


def reject(db: Session, me: CurrentUser, doc_ids: Sequence[uuid.UUID], reason: str | None) -> int:
    reason = (reason or "").strip()
    if not reason:
        raise ApiError.rule("REJECT_REASON_REQUIRED", "驳回要写原因，上传人能看到")
    reason = reason[:500]
    pending = _pending_in_scope(db, me, doc_ids)
    if not pending:
        return 0
    now = utcnow()
    for d in pending:
        d.review = ReviewStatus.REJECTED
        d.review_note = reason
        d.reviewed_by_id = me.id
        d.reviewed_at = now
    db.commit()
    write_audit("doc.reject", user=me,
                detail={"count": len(pending), "reason": reason, "titles": [d.title for d in pending[:20]]})
    return len(pending)


def withdraw_mine(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, doc_id: uuid.UUID) -> None:
    """上传人撤回自己还没通过的文件（原件一起删）。"""
    doc = db.get(Document, doc_id)
    # 别人的文件按「不存在」处理，不透露有这份文件
    if doc is None or doc.uploaded_by_id != me.id:
        raise ApiError.rule("DOC_NOT_FOUND", "文件不存在")
    if doc.review == ReviewStatus.APPROVED:
        raise ApiError.rule("DOC_ALREADY_APPROVED", "已审核通过的文件不能自己撤回，需要删除请联系管理员")
    title, review_was = service.audit_name(doc), doc.review
    service.delete_document(db, me, kb, storage, doc_id)
    write_audit("doc.withdraw", user=me, target_type="document", target_id=doc_id,
                detail={"title": title, "review": review_was})


def history(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """我审过的文件，最近 50 份（「我处理过的」里文件那部分）。"""
    docs = db.scalars(select(Document).where(
        Document.reviewed_by_id == me.id, Document.reviewed_at.is_not(None),
        acc.not_private_to_others(me.id))
        .order_by(Document.reviewed_at.desc()).limit(50)).all()
    who = list({d.uploaded_by_id for d in docs})
    names = dict(db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(who))).all()) if who else {}
    return [{"kind": "file", "id": d.id, "title": d.title, "review": d.review, "note": d.review_note,
             "at": d.reviewed_at, "by": names.get(d.uploaded_by_id)} for d in docs]


def upload_context(db: Session, me: CurrentUser) -> dict[str, Any]:
    """上传弹窗要的：能选哪些库、这次交给谁审（主管本人则直接通过）、密级默认什么。"""
    approver = acc.approver_for(db, me.id, me.company_id)
    default = service.default_classification(db)
    allowed = [c for c in ("Confidential", "Internal", "Public") if me.can_see(c)]
    return {
        "kbs": service.selectable_kbs(db, me),
        "autoApprove": approver.auto_approve,
        "approverName": approver.approver_name,
        "customerRequests": [],   # 客户名申请随上传的信息表一起不做了；留着这个字段，界面不用改
        "defaultClassification": default if default in allowed else "Internal",
        "classifications": allowed,
    }
