"""发布到公开库（照老系统 PublishService）。

发布是复制不是移动：在公开库里另存一份、单独送去读，原来那份不变；副本密级一律是「公开」；
确认之前副本是下架的、查不到；撤回必须写原因，副本删掉，发布时存的那份快照留着。
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway
from app.modules.accounts.models import AppUser
from app.modules.accounts.permissions import Classification
from app.modules.documents import access as acc
from app.modules.documents import kbsync, service
from app.modules.documents.enums import KbTier, ParseStatus, ReviewStatus
from app.modules.documents.models import DocMetadata, DocShare, Document, DocumentKb, KnowledgeBase, ParseJob, PublishRecord
from app.modules.documents.storage import FileStorage


def _log(action: str, me: CurrentUser, record_id: uuid.UUID, detail: dict[str, Any] | None = None) -> None:
    write_audit(action, user=me, target_type="publish_record", target_id=record_id, detail=detail)


def _record(db: Session, record_id: uuid.UUID) -> PublishRecord:
    r = db.get(PublishRecord, record_id)
    if r is None:
        raise ApiError.rule("PUBLISH_NOT_FOUND", "发布记录不存在")
    return r


def _check_source(db: Session, me: CurrentUser, source: Document, confirm_confidential: bool) -> None:
    """能不能拿这份去公开。发布等于把内容交给所有人（客户、不登录的门户），所以光有「知识库管理」的权限不够：
    操作的人自己得能打开这份，而且它得是审过的、现在还在用的。"""
    service.ensure_doc_access(db, me, source.id, "publish.draft")
    if source.deleted_at is not None or source.is_withdrawn:
        raise ApiError.rule("SOURCE_NOT_ACTIVE", "这份文档已经下架或在「最近删除」里，不能发布")
    if source.superseded_at is not None:
        raise ApiError.rule("SOURCE_SUPERSEDED", "这份文档已经被新版本换下来了，请发布新版本")
    if acc.is_private(source):
        raise ApiError.rule("SOURCE_NOT_SHARED", "这份还没分享出去，没人审过，不能发布。先把它分享给全公司，审核通过后再发布")
    if source.review != ReviewStatus.APPROVED:
        raise ApiError.rule("SOURCE_NOT_APPROVED", "这份文档还没审核通过，不能发布")
    if source.classification == Classification.CONFIDENTIAL and not confirm_confidential:
        raise ApiError.rule("CONFIDENTIAL_NEEDS_CONFIRM",
                            "这份文档的密级是「机密」，不能直接发布到公开库。请去掉不能公开的内容，另外上传一份密级是「内部」或「公开」的，再发布那一份")


def create_draft(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage,
                 source_doc_id: uuid.UUID, confirm_confidential: bool = False) -> dict[str, Any]:
    source = db.get(Document, source_doc_id)
    if source is None:
        raise ApiError.rule("DOC_NOT_FOUND", "源文档不存在")
    _check_source(db, me, source, confirm_confidential)
    if source.kb.tier == KbTier.PUBLIC:
        raise ApiError.rule("ALREADY_PUBLIC", "源文档已在公开库")
    if source.parse_status != ParseStatus.PARSED:
        raise ApiError.rule("SOURCE_NOT_PARSED", "源文档尚未解析完成，无从确认要公开什么内容")
    if source.is_virtual:
        raise ApiError.rule("VIRTUAL_DOC_MANAGED", "系统维护的虚拟条目不能发布")
    public_kb = db.scalar(select(KnowledgeBase).where(
        KnowledgeBase.tier == KbTier.PUBLIC, KnowledgeBase.company_id == me.company_id,
        KnowledgeBase.is_active.is_(True)).order_by(KnowledgeBase.created_at).limit(1))
    if public_kb is None:
        raise ApiError.rule("NO_PUBLIC_KB", "本公司尚无公开库，请先在知识库管理中创建")
    if not storage.exists(source.file_key):
        raise ApiError.not_found("FILE_MISSING", "原件找不到了，发布不了")

    # 独立副本 + 内容快照：同一份复制出来的文件既是副本原件也是发布快照
    copy_key = storage.copy(source.file_key, f"pub_{source.file_name}")
    now = utcnow()
    copy = Document(
        id=new_id(), kb_id=public_kb.id, file_name=source.file_name, title=source.title, file_key=copy_key,
        file_size=source.file_size, content_type=source.content_type, sha256=source.sha256,
        classification=Classification.PUBLIC,      # 公开库只放公开内容
        parse_status=ParseStatus.NOT_PARSED,
        is_withdrawn=True,                         # 确认前不对外可见
        review=ReviewStatus.APPROVED, uploaded_by_id=me.id, uploaded_at=now,
    )
    copy.kb = public_kb
    db.add(copy)
    db.flush()
    meta = db.get(DocMetadata, source.id)
    if meta is not None:
        db.add(DocMetadata(document_id=copy.id, customer_name=meta.customer_name, year=meta.year,
                           device_type=meta.device_type, doc_category=meta.doc_category,
                           project_no=meta.project_no, doc_version=meta.doc_version))
    record = PublishRecord(id=new_id(), source_doc_id=source.id, public_doc_id=copy.id, operator_id=me.id,
                           snapshot_key=copy_key, published_at=now)
    db.add(record)
    source_title, source_level = source.title, source.classification
    try:
        db.commit()
    except Exception:
        db.rollback()
        storage.delete(copy_key)
        raise
    _log("publish.draft", me, record.id, {"source": source_title, "sourceClassification": source_level})
    # 发布即单独送去读（下架着，读完也查不到，等确认）
    service._push_safely(db, kb, storage, copy, me.id)
    db.commit()
    return {"recordId": record.id, "publicDocId": copy.id}


def confirm(db: Session, me: CurrentUser, kb: KbGateway, record_id: uuid.UUID) -> None:
    record = _record(db, record_id)
    if record.withdrawn_at is not None:
        raise ApiError.rule("PUBLISH_WITHDRAWN", "该发布已撤回")
    # 做草稿以后源文件可能收回、下架、删了：这时再确认，就把人家不想给看的放出去了
    src = db.get(Document, record.source_doc_id)
    if (src is None or src.deleted_at is not None or src.is_withdrawn or acc.is_private(src)
            or src.review != ReviewStatus.APPROVED):
        raise ApiError.rule("SOURCE_NOT_ACTIVE", "源文件已经不能发布了（可能删了、下架了或不再分享），请撤回这条发布")
    doc = db.get(Document, record.public_doc_id)
    if doc is None:
        raise ApiError.rule("COPY_MISSING", "公开副本不存在（可能已被撤回清理）")
    if doc.parse_status in ParseStatus.BUSY:
        kbsync.refresh(db, kb, doc)
    if doc.parse_status != ParseStatus.PARSED:
        db.commit()
        raise ApiError.rule("COPY_NOT_PARSED", f"副本解析未完成（当前：{doc.parse_status}），解析完再确认")
    doc.is_withdrawn = False   # 确认即对外可见
    record.confirmed_at = utcnow()
    db.commit()
    kbsync.apply_enabled(kb, doc)
    db.commit()
    _log("publish.confirm", me, record.id)


def withdraw(db: Session, me: CurrentUser, kb: KbGateway, record_id: uuid.UUID, reason: str | None) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise ApiError.rule("WITHDRAW_REASON_REQUIRED", "撤回必须写明原因（FR-2.4）")
    record = _record(db, record_id)
    if record.withdrawn_at is not None:
        raise ApiError.rule("PUBLISH_WITHDRAWN", "该发布已撤回过")
    # 撤回即删掉公开库里的副本、马上停止对外可见；快照文件留着（记录里的 snapshot_key）
    doc = db.get(Document, record.public_doc_id)
    dataset_id = kb_doc_id = None
    if doc is not None:
        dataset_id, kb_doc_id = doc.kb_dataset_id, doc.kb_doc_id
        for model, col in ((DocMetadata, DocMetadata.document_id), (DocumentKb, DocumentKb.document_id),
                           (DocShare, DocShare.document_id), (ParseJob, ParseJob.doc_id)):
            db.query(model).filter(col == doc.id).delete(synchronize_session=False)
        db.delete(doc)
    record.withdrawn_at = utcnow()
    record.withdrawn_by = me.id
    record.withdraw_reason = reason
    db.commit()
    kbsync.remove(db, kb, dataset_id, kb_doc_id)
    db.commit()
    _log("publish.withdraw", me, record.id, {"reason": reason})


def list_records(db: Session, me: CurrentUser, kb: KbGateway) -> list[dict[str, Any]]:
    records = db.scalars(select(PublishRecord).order_by(PublishRecord.published_at.desc()).limit(500)).all()
    doc_ids = list({r.source_doc_id for r in records} | {r.public_doc_id for r in records})
    docs = {d.id: d for d in db.scalars(select(Document).where(Document.id.in_(doc_ids))).all()} if doc_ids else {}
    # 「副本读完没有」要是新的：只问还没确认的那几份副本，别的不动
    service.refresh_progress(db, kb, [docs[r.public_doc_id] for r in records
                                      if r.confirmed_at is None and r.withdrawn_at is None and r.public_doc_id in docs])
    op_ids = list({r.operator_id for r in records})
    ops = dict(db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(op_ids))).all()) if op_ids else {}
    out = []
    for r in records:
        src, copy = docs.get(r.source_doc_id), docs.get(r.public_doc_id)
        if src is not None and acc.private_to_others(src, me.id):
            src = None                                    # 收回去了的：和删了一样，不露现在的名字
        out.append({
            "recordId": r.id, "sourceDocId": src.id if src else None,
            "sourceTitle": src.title if src else "（源文档已删除或不再分享）",
            "publicDocId": r.public_doc_id, "publicDocStatus": copy.parse_status if copy else None,
            "status": "已撤回" if r.withdrawn_at is not None else "已发布" if r.confirmed_at is not None else "待确认",
            "operatorName": ops.get(r.operator_id) or "-",
            "createdAt": r.published_at, "confirmedAt": r.confirmed_at, "withdrawnAt": r.withdrawn_at,
            "withdrawReason": r.withdraw_reason,
        })
    return out
