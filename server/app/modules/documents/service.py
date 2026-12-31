"""资料库和文件：建库、上传、列表、送去读、删除、下载、统计，以及文件自己的那些事（谁能看、换版本）。

规则照老系统 DocumentService / KnowledgeBaseService。文件夹、改名挪动、改分享范围、回收站在资料夹那块
（app/modules/drive/service.py），它调这里的 upload_mine / set_share / supersede / delete_document。
已定不做的：上传时那张信息表（客户、年份、设备类型、文档类别、项目编号）——上传只认「放哪个库」和「密级」。
表里已经有的（老库导过来的、项目台账登记的）还能在后台批量修正。

注意次序：先 ``db.commit()`` 再 ``write_audit``（见 app/core/audit.py 的说明）。
"""
from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, BinaryIO

from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.config import settings
from app.core.db import UtcDateTime, new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway
from app.modules.accounts.models import AppUser, Department
from app.modules.accounts.permissions import Classification
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.documents import access as acc
from app.modules.documents import formats, kbsync
from app.modules.documents import stats as upload_stats
from app.modules.documents.enums import (
    VIRTUAL_PREFIX, ChunkStrategy, ConfigKeys, DocVisibility, JobKind, KbTier, ParseStatus, ReviewStatus,
)
from app.modules.documents.models import (
    DocMetadata, DocShare, Document, DocumentKb, KnowledgeBase, ParseJob, PublishRecord,
)
from app.modules.documents.schemas import MetaBatchFilter, MetaBatchSet
from app.modules.documents.storage import FileStorage

log = logging.getLogger("rtqen.documents")

runtime_config.register_defaults({
    ConfigKeys.UPLOAD_MAX_FILE_MB: "200",
    ConfigKeys.UPLOAD_MAX_BATCH: "50",
    ConfigKeys.UPLOAD_DEFAULT_CLASSIFICATION: Classification.INTERNAL,
    ConfigKeys.RERANK_TOP_N: "8",
    ConfigKeys.SCORE_THRESHOLD: "0.62",
})

EMPTY_ID = uuid.UUID(int=0)


def is_headquarters() -> bool:
    """是不是总部那一套。不是总部的不能往共享库里写（共享库由总部下发）。"""
    return settings.is_headquarters


def _chunks(ids: Sequence[Any], size: int = 900) -> Iterable[Sequence[Any]]:
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _stem(file_name: str) -> str:
    return os.path.splitext(file_name)[0]


def _ext(file_name: str) -> str:
    return os.path.splitext(file_name)[1]


def clean_name(name: str | None, max_len: int = 160, what: str = "文件") -> str:
    """去掉斜杠和控制字符；空的不行；太长截断。"""
    n = "".join(c for c in (name or "").strip() if c not in "/\\\0" and (ord(c) >= 32 and ord(c) != 127)).strip()
    if n in ("", ".", ".."):
        raise ApiError.rule("NAME_REQUIRED", f"{what}名字不能是空的")
    return n[:max_len]


# ═══ 资料库 ═══════════════════════════════════════════════

def kb_internal_facing(me: CurrentUser) -> bool:
    """库清单是内部信息：客户账号连私有库存在不存在都不该知道。"""
    return me.has(P.QA_INTERNAL) or me.has(P.CORPUS_MANAGE) or me.has(P.KB_MANAGE)


def list_kbs(db: Session) -> list[dict[str, Any]]:
    stats = {r[0]: r for r in db.execute(
        select(Document.kb_id, func.count(Document.id), func.max(Document.uploaded_at),
               func.coalesce(func.sum(Document.chunk_count), 0)).group_by(Document.kb_id)).all()}
    # 同时挂进多个库的文件：在挂进的库里也算一份
    extra = {r[0]: r for r in db.execute(
        select(DocumentKb.kb_id, func.count(DocumentKb.document_id), func.coalesce(func.sum(Document.chunk_count), 0))
        .join(Document, Document.id == DocumentKb.document_id).group_by(DocumentKb.kb_id)).all()}
    kbs = db.scalars(select(KnowledgeBase)).all()
    order = {t: i for i, t in enumerate(KbTier.ALL)}
    kbs = sorted(kbs, key=lambda k: (order.get(k.tier, 99), k.name))
    out = []
    for k in kbs:
        s, e = stats.get(k.id), extra.get(k.id)
        out.append({
            "id": k.id, "name": k.name, "tier": k.tier, "defaultChunkStrategy": k.default_chunk_strategy,
            "description": k.description, "isActive": k.is_active,
            "docCount": (s[1] if s else 0) + (e[1] if e else 0),
            "chunkCount": int((s[3] if s else 0) or 0) + int((e[2] if e else 0) or 0),
            "lastUpdatedAt": s[2] if s else None,
        })
    return out


def _kb_fields(name: str | None, strategy: str | None) -> tuple[str, str]:
    name = (name or "").strip()
    if not name:
        raise ApiError.rule("KB_NAME_REQUIRED", "知识库要有名字")
    strategy = strategy or ChunkStrategy.GENERAL
    if strategy not in ChunkStrategy.ALL:
        raise ApiError.rule("KB_STRATEGY_INVALID", "切分策略取值不对")
    return name, strategy


def create_kb(db: Session, me: CurrentUser, name: str | None, tier: str | None, strategy: str | None,
              description: str | None) -> uuid.UUID:
    name, strategy = _kb_fields(name, strategy)
    if tier not in KbTier.ALL:
        raise ApiError.rule("KB_TIER_INVALID", "知识库层级取值不对")
    kb_row = KnowledgeBase(
        id=new_id(), name=name, tier=tier,
        company_id=None if tier == KbTier.SHARED else me.company_id,   # 共享库属集团，没有公司
        default_chunk_strategy=strategy, description=description, created_at=utcnow())
    db.add(kb_row)
    db.commit()
    write_audit("kb.create", user=me, target_type="knowledge_base", target_id=kb_row.id,
                detail={"name": name, "tier": tier})
    return kb_row.id


def update_kb(db: Session, me: CurrentUser, kb: KbGateway, kb_id: uuid.UUID, name: str | None,
              strategy: str | None, description: str | None, is_active: bool | None = None) -> None:
    """层级建好后不能改：这里根本不收这个字段。"""
    kb_row = db.get(KnowledgeBase, kb_id)
    if kb_row is None:
        raise ApiError.rule("KB_NOT_FOUND", "知识库不存在")
    name, strategy = _kb_fields(name, strategy)
    renamed = name != kb_row.name
    kb_row.name = name
    kb_row.default_chunk_strategy = strategy
    kb_row.description = description
    if is_active is not None:
        kb_row.is_active = is_active
    if renamed and kb_row.kb_dataset_id:
        try:
            kbsync.ensure_dataset(kb, kb_row)   # 知识库那边的名字跟着改
        except Exception:  # noqa: BLE001
            log.exception("知识库那边的库名没改成：%s", kb_row.id)
    db.commit()
    write_audit("kb.update", user=me, target_type="knowledge_base", target_id=kb_id,
                detail={"name": name, "defaultStrategy": strategy, "isActive": kb_row.is_active})


def selectable_kb_rows(db: Session, me: CurrentUser) -> list[KnowledgeBase]:
    """员工能选的库：本公司启用中的内部库，最早建的在前。"""
    return list(db.scalars(select(KnowledgeBase).where(
        KnowledgeBase.is_active.is_(True), KnowledgeBase.tier == KbTier.PRIVATE,
        KnowledgeBase.company_id == me.company_id).order_by(KnowledgeBase.created_at, KnowledgeBase.name)).all())


def selectable_kbs(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    kbs = selectable_kb_rows(db, me)
    ids = [k.id for k in kbs]
    counts = dict(db.execute(select(Document.kb_id, func.count(Document.id))
                             .where(Document.kb_id.in_(ids)).group_by(Document.kb_id)).all())
    extra = dict(db.execute(select(DocumentKb.kb_id, func.count(DocumentKb.document_id))
                            .where(DocumentKb.kb_id.in_(ids)).group_by(DocumentKb.kb_id)).all())
    return [{"id": k.id, "name": k.name, "description": k.description,
             "docCount": counts.get(k.id, 0) + extra.get(k.id, 0)} for k in kbs]


def ensure_kb_writable(kb_row: KnowledgeBase) -> None:
    """共享库由总部下发，本地不能直接改。"""
    if kb_row.tier == KbTier.SHARED and not is_headquarters():
        raise ApiError.rule("SHARED_KB_READONLY", "共享库由总部下发，本地不得直接修改（FR-2.2）")


# ═══ 上传 ═════════════════════════════════════════════════

@dataclass
class Incoming:
    """传上来的一个文件。"""

    filename: str
    content_type: str
    file: BinaryIO
    size: int | None = None


def default_classification(db: Session) -> str:
    v = runtime_config.get_str(db, ConfigKeys.UPLOAD_DEFAULT_CLASSIFICATION, Classification.INTERNAL)
    return v if v in Classification.ALL else Classification.INTERNAL


def _classification(db: Session, given: str | None, fallback: str | None = None) -> str:
    given = (given or "").strip()
    if not given:
        return fallback or default_classification(db)
    if given not in Classification.ALL:
        raise ApiError.rule("CLASSIFICATION_INVALID", "密级只能是 机密 / 内部 / 公开")
    return given


def _max_bytes(db: Session) -> tuple[int, int]:
    mb = runtime_config.get_int(db, ConfigKeys.UPLOAD_MAX_FILE_MB, 200)
    return mb, mb * 1024 * 1024


def _extra_kbs(db: Session, me: CurrentUser, primary: KnowledgeBase, extra: Iterable[uuid.UUID] | None) -> list[uuid.UUID]:
    """多选库：除主库外的那几个，必须都是本公司启用中的内部库（公开库走审定发布，共享库总部下发）。"""
    ids: list[uuid.UUID] = []
    for x in extra or []:
        if x != primary.id and x not in ids:
            ids.append(x)
    if not ids:
        return []
    if primary.tier != KbTier.PRIVATE:
        raise ApiError.rule("MULTI_KB_PRIVATE_ONLY", "同时放进多个库时只能选内部库；公开库要走审定发布")
    ok = set(db.scalars(select(KnowledgeBase.id).where(
        KnowledgeBase.id.in_(ids), KnowledgeBase.is_active.is_(True), KnowledgeBase.tier == KbTier.PRIVATE,
        KnowledgeBase.company_id == me.company_id)).all())
    if len(ok) != len(ids):
        raise ApiError.rule("MULTI_KB_PRIVATE_ONLY", "同时放进多个库时只能选本公司启用中的内部库")
    return ids


def _store(db: Session, me: CurrentUser, storage: FileStorage, inc: Incoming, kb_row: KnowledgeBase,
           extra_ids: list[uuid.UUID], classification: str, title: str | None, review: str,
           file_name: str | None = None, chunk_strategy: str | None = None) -> Document:
    """存原件、记一行。不提交；后面出错调用的地方要把原件删掉（doc.file_key）。"""
    name = file_name or clean_name(os.path.basename((inc.filename or "").replace("\\", "/")))
    mb, limit = _max_bytes(db)
    too_large = ApiError.rule("FILE_TOO_LARGE", f"超出单文件上限 {mb} MB（上限可在系统设置调整）")
    if inc.size is not None and inc.size > limit:
        raise too_large
    key, size, digest = storage.save(inc.file, name)
    if size > limit:
        storage.delete(key)
        raise too_large
    doc = Document(
        id=new_id(), kb_id=kb_row.id, file_name=name,
        title=(title or "").strip() or _stem(name),
        file_key=key, file_size=size, content_type=inc.content_type or "application/octet-stream",
        sha256=digest, classification=classification, chunk_strategy_override=chunk_strategy,
        parse_status=ParseStatus.NOT_PARSED, uploaded_by_id=me.id, uploaded_at=utcnow(), review=review,
        reviewed_by_id=None, version=1,
    )
    doc.kb = kb_row
    db.add(doc)
    db.flush()      # 先让文件这一行落下去，下面几张表的外键才对得上
    for x in extra_ids:
        db.add(DocumentKb(document_id=doc.id, kb_id=x))
    db.flush()
    return doc


PRIVATE_NAME = "（没分享的文件）"


def audit_name(doc: Document) -> str:
    """操作记录里写的文件名：没分享的不写名字，看操作记录的人也不该知道。"""
    return PRIVATE_NAME if acc.is_private(doc) else doc.title


def _audit_upload(me: CurrentUser, doc: Document, kb_name: str) -> None:
    write_audit("doc.upload", user=me, target_type="document", target_id=doc.id,
                detail={"fileName": PRIVATE_NAME if acc.is_private(doc) else doc.file_name, "kb": kb_name, "classification": doc.classification,
                        "review": doc.review})


def upload_admin(db: Session, me: CurrentUser, storage: FileStorage, inc: Incoming, kb_id: uuid.UUID | None,
                 extra_kb_ids: Iterable[uuid.UUID] | None = None, classification: str | None = None,
                 title: str | None = None, chunk_strategy: str | None = None) -> dict[str, Any]:
    """后台上传（资料管理员）：直接算审过；传完不自动送去读，在列表里点「提交解析」。"""
    kb_row = db.get(KnowledgeBase, kb_id) if kb_id is not None else None
    if kb_row is None:
        raise ApiError.rule("KB_NOT_FOUND", "必须选择目标知识库（FR-1.1）")
    if not kb_row.is_active:
        raise ApiError.rule("KB_INACTIVE", "知识库已停用")
    if kb_row.tier == KbTier.SHARED and not is_headquarters():
        raise ApiError.rule("SHARED_KB_READONLY", "共享库由总部下发，本地不得直接写入（FR-2.2）")
    cls = _classification(db, classification)
    if chunk_strategy and chunk_strategy not in ChunkStrategy.ALL:
        chunk_strategy = None
    extra = _extra_kbs(db, me, kb_row, extra_kb_ids)
    kb_name = kb_row.name
    doc = _store(db, me, storage, inc, kb_row, extra, cls, title, ReviewStatus.APPROVED,
                 chunk_strategy=chunk_strategy or None)
    file_key = doc.file_key
    try:
        db.commit()
    except Exception:
        db.rollback()
        storage.delete(file_key)
        raise
    _audit_upload(me, doc, kb_name)
    return {"docId": doc.id, "fileKey": file_key}


def _my_live(db: Session, me: CurrentUser, doc_id: uuid.UUID) -> Document:
    """自己的、没删、没被新版本换下来的那份。别人的按「不存在」处理。"""
    doc = db.scalar(select(Document).where(
        Document.id == doc_id, Document.uploaded_by_id == me.id,
        Document.deleted_at.is_(None), Document.superseded_at.is_(None)))
    if doc is None:
        raise ApiError.rule("DOC_NOT_FOUND", "文件不存在，可能已经删了")
    return doc


def share_ids_of(db: Session, doc_id: uuid.UUID) -> list[uuid.UUID]:
    return list(db.scalars(select(DocShare.department_id).where(DocShare.document_id == doc_id)).all())


def set_share(db: Session, me: CurrentUser, doc: Document, visibility: str,
              dept_ids: Iterable[uuid.UUID] | None) -> None:
    """定分享范围（上传人自己定，不用审，立刻生效）：「指定部门」要至少选一个本公司的部门。不提交。"""
    if visibility not in DocVisibility.ALL:
        raise ApiError.rule("VISIBILITY_INVALID", "分享范围取值不对")
    ids: list[uuid.UUID] = []
    for d in dept_ids or []:
        if d not in ids:
            ids.append(d)
    if visibility == DocVisibility.DEPARTMENTS:
        if not ids:
            raise ApiError.rule("SHARE_DEPTS_REQUIRED", "选「指定部门」要至少选一个部门")
        known = db.scalar(select(func.count(Department.id)).where(
            Department.id.in_(ids), Department.company_id == me.company_id))
        if known != len(ids):
            raise ApiError.rule("SHARE_DEPT_NOT_FOUND", "选的部门有的不存在了，刷新页面重新选")
    else:
        ids = []
    old = set(share_ids_of(db, doc.id))
    gone = [d for d in old if d not in ids]
    if gone:
        db.execute(delete(DocShare).where(DocShare.document_id == doc.id, DocShare.department_id.in_(gone)))
    for d in ids:
        if d not in old:
            db.add(DocShare(document_id=doc.id, department_id=d))
    doc.visibility = visibility


def review_after_scope(db: Session, me: CurrentUser, doc: Document, before: str) -> list[Document]:
    """改了分享范围以后审核跟着变。返回被这一版换下来的旧版。不提交。

    - 收回成「仅自己」：不用审了，等审的、被驳回的都作废，自己接着用；
    - 从「仅自己」分享出去：交主管审（自己就是主管的直接通过），审过了别人才看得到；
    - 本来就分享着、只是换个范围：审过的不用再审。
    """
    if before == doc.visibility or DocVisibility.OWNER not in (before, doc.visibility):
        return []
    private = doc.visibility == DocVisibility.OWNER
    if private:
        # 资料管理员下架的是分享出去的那份：收回来自己照常用，但记着，再分享出去还是下架的
        doc.withdrawn_before_trash = doc.withdrawn_before_trash or doc.is_withdrawn
        doc.is_withdrawn = False
        hide_versions(db, doc)
    elif doc.withdrawn_before_trash:
        doc.is_withdrawn, doc.withdrawn_before_trash = True, False
    doc.review = ReviewStatus.APPROVED if private or acc.is_head(db, me.id) else ReviewStatus.PENDING
    doc.review_note = None
    doc.reviewed_by_id = None
    doc.reviewed_at = None
    return supersede(db, [doc], utcnow()) if doc.review == ReviewStatus.APPROVED else []


def hide_versions(db: Session, doc: Document) -> None:
    """这份没分享了：它的旧版（分享过的、没审过就被顶掉的）也一起收回，不然别处还看得到名字。不提交。"""
    family, edge = {doc.id: doc}, [doc]
    while edge:
        up = [d.replaces_id for d in edge if d.replaces_id is not None]
        rows = db.scalars(select(Document).where(
            # 往后找只找已经被顶掉的、在「最近删除」里的：还在用、还在审的新版本有它自己的分享范围
            or_(Document.id.in_(up), and_(Document.replaces_id.in_([d.id for d in edge]),
                                          or_(Document.superseded_at.is_not(None), Document.deleted_at.is_not(None)))),
            Document.uploaded_by_id == doc.uploaded_by_id)).all()
        edge = [d for d in rows if d.id not in family]
        family.update({d.id: d for d in edge})
    for d in family.values():
        if d.id != doc.id:
            if d.deleted_at is not None and d.superseded_at is None and d.visibility != DocVisibility.OWNER:
                # 找回来时和别的没分享的一样，不用审
                d.review, d.review_note, d.reviewed_by_id, d.reviewed_at = ReviewStatus.APPROVED, None, None, None
            d.visibility = DocVisibility.OWNER
            db.query(DocShare).filter(DocShare.document_id == d.id).delete(synchronize_session=False)


def supersede(db: Session, approved: Iterable[Document], now: datetime) -> list[Document]:
    """新版本通过了（或主管自己传、直接通过）：旧版下架、不再显示，留着做记录。返回被换下来的那些。不提交。

    顺着「这是谁的新版本」一路往前找，前面每一版都换下来——中间隔着一版没审过的（已经被更新的顶掉了）
    也不会让最早那版又冒出来。
    """
    todo = {d.replaces_id for d in approved if d.replaces_id is not None}
    seen: set[uuid.UUID] = set()
    out: list[Document] = []
    while todo:
        seen |= todo
        rows = list(db.scalars(select(Document).where(Document.id.in_(list(todo)))).all())
        todo = {o.replaces_id for o in rows if o.replaces_id is not None} - seen
        for o in rows:
            if o.superseded_at is None:
                o.superseded_at = now
                o.is_withdrawn = True
                out.append(o)
    return out


def live_ancestor(db: Session, doc: Document) -> Document | None:
    """往前找：这份是谁的新版本，一直找到还在用的那一版（已通过、没删、没被换下来）。没有就 None。"""
    seen = {doc.id}
    cur = doc
    while cur.replaces_id is not None and cur.replaces_id not in seen:
        seen.add(cur.replaces_id)
        cur = db.get(Document, cur.replaces_id)
        if cur is None:
            return None
        if cur.review == ReviewStatus.APPROVED and cur.deleted_at is None and cur.superseded_at is None:
            return cur
    return None


def upload_mine(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, inc: Incoming,
                kb_ids: Iterable[uuid.UUID] | None = None, classification: str | None = None,
                title: str | None = None, visibility: str | None = None,
                share_dept_ids: Iterable[uuid.UUID] | None = None, replace_id: uuid.UUID | None = None,
                in_drive: bool = False, folder_id: uuid.UUID | None = None,
                file_name: str | None = None) -> Document:
    """员工上传：只能放进本公司的内部库；分享出去的交给部门主管审，主管自己传的直接通过并送去读。
    没分享的（「仅自己」，资料夹里新文件默认就是）不用审，马上送去读，只有自己能查。

    ``replace_id``：当这份（自己的）文件的新版本——沿用原来的名字、分享范围；新版本通过时旧版才下架。
    换掉的那版自己还没通过的（待审核、被驳回），当场作废，新版本接在更早那份还在用的后面。
    ``in_drive`` / ``folder_id`` / ``file_name`` 给资料夹那块用（那边管文件夹和重名）。
    """
    allowed = selectable_kb_rows(db, me)
    if not allowed:
        raise ApiError.rule("NO_INTERNAL_KB", "还没有可用的内部资料库，请联系管理员先建一个")
    by_id = {k.id: k for k in allowed}
    picked: list[uuid.UUID] = []
    for x in kb_ids or []:
        if x not in picked:
            picked.append(x)
    if not picked:
        picked = [allowed[0].id]
    if any(x not in by_id for x in picked):
        raise ApiError.rule("KB_NOT_ALLOWED", "只能放进本公司的内部资料库")

    old: Document | None = None
    usable = False
    name = file_name or clean_name(os.path.basename((inc.filename or "").replace("\\", "/")))
    if replace_id is not None:
        old = _my_live(db, me, replace_id)
        # 新版本就用原来的名字（扩展名变了按新的）
        name = old.file_name if _ext(name).lower() == _ext(old.file_name).lower() else _stem(old.file_name) + _ext(name)
        title = None

    cls = _classification(db, classification, old.classification if old is not None else None)
    if not me.can_see(cls):
        if (classification or "").strip():
            raise ApiError.rule("CLASSIFICATION_NOT_ALLOWED", "只能选你自己能看的密级")
        cls = Classification.INTERNAL

    # 谁能查到：这次选的；没选的话新版本沿用旧版，新文件资料夹里的只有自己、直接进资料库的全公司
    vis = visibility or (old.visibility if old is not None else
                         (DocVisibility.OWNER if in_drive else DocVisibility.COMPANY))
    # 没分享的不用审；分享的，部门主管自己上传的直接通过
    auto = vis == DocVisibility.OWNER or acc.is_head(db, me.id)
    kb_row = by_id[picked[0]]
    kb_name = kb_row.name
    doc = _store(db, me, storage, inc, kb_row, picked[1:], cls, title,
                 ReviewStatus.APPROVED if auto else ReviewStatus.PENDING, file_name=name)
    file_key = doc.file_key
    try:
        doc.in_drive = in_drive
        doc.folder_id = folder_id
        shares = list(share_dept_ids or [])
        if visibility is None and old is not None and old.visibility == DocVisibility.DEPARTMENTS:
            shares = share_ids_of(db, old.id)
        set_share(db, me, doc, vis, shares)
        doc.version = (old.version if old is not None else 0) + 1
        doc.replaces_id = old.id if old is not None else None
        if old is not None and old.review != ReviewStatus.APPROVED:
            # 换掉的那版自己还没通过（待审核或被驳回）：它到此为止，不用再审；
            # 新版本接在它前面还在用的那一版后面，通过时才能把那一版换下来。
            base = live_ancestor(db, old)
            # 旧的那份自己已经能查了（先放着用、后来才分享的）：新的也马上送去读，自己不断档
            usable = in_drive and old.parse_status != ParseStatus.NOT_PARSED
            old.superseded_at = utcnow()
            old.is_withdrawn = True
            if base is not None:
                doc.replaces_id = base.id
        if old is not None and vis == DocVisibility.OWNER:
            db.flush()
            hide_versions(db, old)
            old.visibility = DocVisibility.OWNER
            old.scope_changed_at = utcnow()
            db.query(DocShare).filter(DocShare.document_id == old.id).delete(synchronize_session=False)
        replaced = supersede(db, [doc], utcnow()) if auto else []
        db.commit()
    except Exception:
        db.rollback()
        storage.delete(file_key)
        raise
    _audit_upload(me, doc, kb_name)
    if auto or usable:
        _push_safely(db, kb, storage, doc, me.id)
        for o in replaced:
            kbsync.apply_enabled(kb, o)
        db.commit()
    return doc


def _push_safely(db: Session, kb: KbGateway, storage: FileStorage, doc: Document, by: uuid.UUID,
                 kind: str = JobKind.PARSE) -> bool:
    """送去读；这一步出什么错都不该把前面已经办成的事（上传、审核）搞砸。"""
    if doc.is_virtual:
        return False
    try:
        return kbsync.push(db, kb, storage, doc, by, kind)
    except Exception:  # noqa: BLE001
        log.exception("送去知识库时出错：%s", doc.id)
        return False


# ═══ 列表 ═════════════════════════════════════════════════

def _maps_for(db: Session, docs: Sequence[Document]) -> dict[str, Any]:
    ids = [d.id for d in docs]
    meta: dict[uuid.UUID, DocMetadata] = {}
    extra: dict[uuid.UUID, list[str]] = {}
    shares: dict[uuid.UUID, list[tuple[uuid.UUID, str, int]]] = {}
    for part in _chunks(ids):
        for m in db.scalars(select(DocMetadata).where(DocMetadata.document_id.in_(part))).all():
            meta[m.document_id] = m
        for doc_id, kb_name in db.execute(
                select(DocumentKb.document_id, KnowledgeBase.name)
                .join(KnowledgeBase, KnowledgeBase.id == DocumentKb.kb_id)
                .where(DocumentKb.document_id.in_(part))).all():
            extra.setdefault(doc_id, []).append(kb_name)
    share_ids = [d.id for d in docs if d.visibility == DocVisibility.DEPARTMENTS]
    for part in _chunks(share_ids):
        for doc_id, dept_id, dept_name, sort in db.execute(
                select(DocShare.document_id, Department.id, Department.name, Department.sort_order)
                .join(Department, Department.id == DocShare.department_id)
                .where(DocShare.document_id.in_(part))).all():
            shares.setdefault(doc_id, []).append((dept_id, dept_name, sort or 0))
    for v in shares.values():
        v.sort(key=lambda s: (s[2], s[1]))
    user_ids = list({d.uploaded_by_id for d in docs} | {d.reviewed_by_id for d in docs if d.reviewed_by_id})
    users: dict[uuid.UUID, AppUser] = {}
    for part in _chunks(user_ids):
        for u in db.scalars(select(AppUser).where(AppUser.id.in_(part))).all():
            users[u.id] = u
    return {"meta": meta, "extra": extra, "shares": shares, "users": users}


def _review_hints(db: Session, docs: Sequence[Document]) -> dict[uuid.UUID, str]:
    """待审核的提示：内容和已有文件完全一样（指纹相同），或库里已有同名文件（多半是旧版本）。"""
    pending = [d for d in docs if d.review == ReviewStatus.PENDING]
    if not pending:
        return {}
    ids = {d.id for d in pending}
    shas = list({d.sha256 for d in pending if d.sha256})
    titles = list({d.title for d in pending})
    dup_shas: set[str] = set()
    dup_titles: set[str] = set()
    for part in _chunks(shas):
        for doc_id, sha in db.execute(select(Document.id, Document.sha256).where(
                Document.sha256.in_(part), Document.visibility != DocVisibility.OWNER)).all():
            if doc_id not in ids:
                dup_shas.add(sha)
    for part in _chunks(titles):
        for doc_id, title in db.execute(select(Document.id, Document.title).where(
                Document.title.in_(part), Document.visibility != DocVisibility.OWNER)).all():
            if doc_id not in ids:
                dup_titles.add(title)
    out: dict[uuid.UUID, str] = {}
    for d in pending:
        if d.sha256 and d.sha256 in dup_shas:
            out[d.id] = "内容与库里已有文件完全相同"
        elif d.title in dup_titles:
            out[d.id] = "库里有同名文件（可能是旧版本）"
    return out


def doc_rows(db: Session, docs: Sequence[Document]) -> list[dict[str, Any]]:
    """后台文档列表的一行（字段和老接口一样，另外多带几项状态）。"""
    m = _maps_for(db, docs)
    hints = _review_hints(db, docs)
    rows = []
    for d in docs:
        meta = m["meta"].get(d.id)
        u = m["users"].get(d.uploaded_by_id)
        share = m["shares"].get(d.id)
        rows.append({
            "id": d.id, "title": d.title, "fileName": d.file_name, "kbId": d.kb_id, "kbName": d.kb.name,
            "classification": d.classification, "parseStatus": d.parse_status, "parseError": d.parse_error,
            "fileSize": d.file_size, "uploadedAt": d.uploaded_at,
            "docCategory": meta.doc_category if meta else None,
            "customerName": meta.customer_name if meta else None,
            "projectNo": meta.project_no if meta else None,
            "uploadedById": d.uploaded_by_id, "review": d.review, "reviewNote": d.review_note,
            "uploaderName": u.display_name if u else "已删除账号",
            "uploaderRole": u.role.name if u is not None and u.role is not None else None,
            "reviewHint": hints.get(d.id),
            "kbNames": [d.kb.name, *m["extra"].get(d.id, [])],
            "visibility": d.visibility,
            "shareDeptNames": [s[1] for s in share] if share else None,
            # 下面是比老接口多的
            "shareDepts": [{"id": s[0], "name": s[1]} for s in share] if share else None,
            "inDrive": d.in_drive, "kbTier": d.kb.tier,
            "isWithdrawn": d.is_withdrawn, "version": d.version, "chunkCount": d.chunk_count,
            "reviewedAt": d.reviewed_at,
        })
    return rows


def list_documents(db: Session, me: CurrentUser, kb_id: uuid.UUID | None = None, status: str | None = None,
                   search: str | None = None, review: str | None = None) -> list[dict[str, Any]]:
    # 删掉的、被新版本换下来的不列：和上传统计同一个口径
    # 别人没分享的也不列
    q = select(Document).where(Document.deleted_at.is_(None), Document.superseded_at.is_(None),
                               acc.not_private_to_others(me.id))
    if kb_id is not None:
        attached = select(DocumentKb.document_id).where(DocumentKb.kb_id == kb_id)
        q = q.where(or_(Document.kb_id == kb_id, Document.id.in_(attached)))
    if status:
        if status not in ParseStatus.ALL:
            raise ApiError.rule("STATUS_INVALID", "解析状态取值不对")
        q = q.where(Document.parse_status == status)
    if review:
        if review not in ReviewStatus.ALL:
            raise ApiError.rule("REVIEW_INVALID", "审核状态取值不对")
        q = q.where(Document.review == review)
    search = (search or "").strip()
    if search:
        q = q.where(or_(Document.title.contains(search, autoescape=True),
                        Document.file_name.contains(search, autoescape=True)))
    # 按名字找时 500 份够挑了；看整个列表要尽量全，否则各状态的份数会比实际少
    docs = db.scalars(q.order_by(Document.uploaded_at.desc()).limit(500 if search else 10000)).all()
    return doc_rows(db, docs)


def get_document(db: Session, doc_id: uuid.UUID) -> Document:
    doc = db.get(Document, doc_id)
    if doc is None:
        raise ApiError.rule("DOC_NOT_FOUND", "文档不存在")
    return doc


def manageable(db: Session, me: CurrentUser, doc_id: uuid.UUID) -> Document:
    """资料管理员按编号管一份文件：别人没分享的按「不存在」处理，不透露有这份。"""
    doc = get_document(db, doc_id)
    if acc.private_to_others(doc, me.id):
        raise ApiError.rule("DOC_NOT_FOUND", "文档不存在")
    return doc


def document_detail(db: Session, doc: Document) -> dict[str, Any]:
    row = doc_rows(db, [doc])[0]
    m = _maps_for(db, [doc])
    reviewer = m["users"].get(doc.reviewed_by_id) if doc.reviewed_by_id else None
    row.update({
        "shareDepts": [{"id": s[0], "name": s[1]} for s in m["shares"].get(doc.id, [])],
        "reviewerName": reviewer.display_name if reviewer else None,
        "deletedAt": doc.deleted_at, "supersededAt": doc.superseded_at, "replacesId": doc.replaces_id,
        "parsedAt": doc.parsed_at, "contentType": doc.content_type, "sha256": doc.sha256,
        "inKnowledgeBase": bool(doc.kb_doc_id), "searchable": kbsync.should_be_enabled(doc),
    })
    return row


def my_file_rows(db: Session, docs: Sequence[Document]) -> list[dict[str, Any]]:
    m = _maps_for(db, docs)
    live_old = _older_live(db, docs)
    rows = []
    for d in docs:
        meta = m["meta"].get(d.id)
        reviewer = m["users"].get(d.reviewed_by_id) if d.reviewed_by_id else None
        rows.append({
            "id": d.id, "title": d.title, "fileName": d.file_name, "fileSize": d.file_size,
            "uploadedAt": d.uploaded_at,
            "docCategory": meta.doc_category if meta else None,
            "customerName": meta.customer_name if meta else None,
            "projectNo": meta.project_no if meta else None,
            "kbName": d.kb.name, "kbNames": [d.kb.name, *m["extra"].get(d.id, [])],
            "review": d.review, "reviewNote": d.review_note, "reviewedAt": d.reviewed_at,
            "parseStatus": d.parse_status, "parseError": d.parse_error, "chunkCount": d.chunk_count,
            # 下面是比老接口多的
            "reviewerName": reviewer.display_name if reviewer else None,
            "classification": d.classification, "visibility": d.visibility,
            "shareDepts": [{"id": s[0], "name": s[1]} for s in m["shares"].get(d.id, [])],
            "version": d.version, "olderLive": d.id in live_old, "deletedAt": d.deleted_at,
        })
    return rows


def _older_live(db: Session, docs: Sequence[Document]) -> set[uuid.UUID]:
    """这些文件里，哪些是「新版本还在审、旧版本还在用」的。"""
    olds = {d.replaces_id: d.id for d in docs if d.replaces_id is not None}
    if not olds:
        return set()
    live = db.scalars(select(Document.id).where(
        Document.id.in_(list(olds)), Document.review == ReviewStatus.APPROVED,
        Document.superseded_at.is_(None), Document.deleted_at.is_(None))).all()
    return {olds[o] for o in live}


def list_mine(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """只列当前账号自己上传的；删掉的、被新版本换下来的不列；有新版本还在审的，只显示新版本。"""
    newer = select(Document.replaces_id).where(
        Document.replaces_id.is_not(None), Document.deleted_at.is_(None), Document.superseded_at.is_(None))
    docs = db.scalars(select(Document).where(
        Document.uploaded_by_id == me.id, ~Document.file_key.startswith(VIRTUAL_PREFIX, autoescape=True),
        Document.deleted_at.is_(None), Document.superseded_at.is_(None), Document.id.not_in(newer),
    ).order_by(Document.uploaded_at.desc()).limit(500)).all()
    return my_file_rows(db, docs)


def refresh_my_progress(db: Session, me: CurrentUser, kb: KbGateway) -> None:
    """自己上传的、正在读的那几份，问一下读到哪了。"""
    refresh_progress(db, kb, db.scalars(select(Document).where(
        Document.uploaded_by_id == me.id, Document.deleted_at.is_(None),
        Document.parse_status.in_(ParseStatus.BUSY), Document.kb_doc_id.is_not(None))
        .order_by(Document.uploaded_at.desc()).limit(50)).all())


# ═══ 送去读 ═══════════════════════════════════════════════

def queue_parse(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage,
                doc_ids: Sequence[uuid.UUID]) -> int:
    max_batch = runtime_config.get_int(db, ConfigKeys.UPLOAD_MAX_BATCH, 50)
    if len(doc_ids) > max_batch:
        raise ApiError.rule("BATCH_TOO_LARGE", f"一次最多提交 {max_batch} 份")
    docs = list(db.scalars(select(Document).where(Document.id.in_(list(doc_ids)),
                                                      acc.not_private_to_others(me.id))).all())
    for d in docs:
        ensure_kb_writable(d.kb)
    for d in docs:
        if d.is_virtual:
            raise ApiError.rule("VIRTUAL_DOC_MANAGED", f"「{d.title}」由业务模块自动维护，不参与解析")
    for d in docs:
        if d.review != ReviewStatus.APPROVED:
            raise ApiError.rule("DOC_NOT_APPROVED", f"「{d.title}」还没审核通过，不能解析——先在「待审核」里通过")
    queued = 0
    for d in docs:
        if d.parse_status in ParseStatus.BUSY:
            continue
        if kbsync.push(db, kb, storage, d, me.id, JobKind.PARSE):
            queued += 1
    db.commit()
    write_audit("doc.queue_parse", user=me, detail={"requested": len(doc_ids), "queued": queued})
    return queued


def reparse(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, doc_id: uuid.UUID,
            new_strategy: str | None) -> None:
    doc = manageable(db, me, doc_id)
    if doc.is_virtual:
        raise ApiError.rule("VIRTUAL_DOC_MANAGED", "该文档由业务模块自动维护（故障案例等），请在对应模块中修改内容")
    ensure_kb_writable(doc.kb)
    if doc.review != ReviewStatus.APPROVED:
        raise ApiError.rule("DOC_NOT_APPROVED", f"「{doc.title}」还没审核通过，不能解析")
    if not formats.can_read(doc.file_name):
        raise ApiError.rule("DOC_STORED_ONLY", f"{_ext(doc.file_name)} 这种格式系统读不了里面的内容，只能存档和下载")
    if new_strategy:
        if new_strategy not in ChunkStrategy.ALL:
            raise ApiError.rule("KB_STRATEGY_INVALID", "切分策略取值不对")
        doc.chunk_strategy_override = new_strategy
    kbsync.push(db, kb, storage, doc, me.id, JobKind.REPARSE)
    db.commit()
    write_audit("doc.reparse", user=me, target_type="document", target_id=doc_id,
                detail={"newStrategy": new_strategy})


def reparse_all(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage) -> int:
    """本公司已入库的全部重新读一遍。业务模块维护的、没审过的、正在读的都不动；共享库归总部，
    这一套自己就是总部时一起重读。"""
    mine = and_(KnowledgeBase.company_id == me.company_id, KnowledgeBase.tier != KbTier.SHARED)
    if is_headquarters():
        mine = or_(mine, KnowledgeBase.tier == KbTier.SHARED)
    docs = db.scalars(select(Document).join(KnowledgeBase, KnowledgeBase.id == Document.kb_id).where(
        mine, Document.review == ReviewStatus.APPROVED,
        ~Document.file_key.startswith(VIRTUAL_PREFIX, autoescape=True),
        Document.parse_status.in_([ParseStatus.PARSED, ParseStatus.FAILED]))).all()
    docs = [d for d in docs if formats.can_read(d.file_name)]
    for d in docs:
        kbsync.ask_again(db, d, me.id)
    db.commit()
    kbsync.sync_pending(db, kb, storage, limit=10)      # 先送几份，剩下的后台接着送
    write_audit("doc.reparse_all", user=me, detail={"count": len(docs)})
    return len(docs)


def sync_parse(db: Session, kb: KbGateway, storage: FileStorage) -> int:
    """管理员手动催一下：把还没读完的问一遍、等着的马上再送一次、开关对上。平时这些由后台定时做。"""
    changed = kbsync.sync_pending(db, kb, storage, force=True)
    db.commit()
    return changed


def refresh_progress(db: Session, kb: KbGateway, docs: Sequence[Document]) -> None:
    """列表页打开时顺手做的：只问这几份正在读的读到哪了（不上传、不读原件），问不到就算了。"""
    try:
        if kbsync.refresh_docs(db, kb, list(docs)):
            db.commit()
    except Exception:  # noqa: BLE001 对不上不影响看列表
        db.rollback()
        log.exception("对知识库进度时出错")


def parse_queue(db: Session, me: CurrentUser, kb: KbGateway) -> list[dict[str, Any]]:
    """最近 200 条送读记录：状态、试了几次、没成功是为什么。

    打开时只把正在读的那几份的进度问一下；重试「等待」的是后台的事（或点「同步」手动催）。
    """
    refresh_progress(db, kb, db.scalars(select(Document).where(
        Document.parse_status.in_(ParseStatus.BUSY), Document.kb_doc_id.is_not(None))
        .order_by(Document.uploaded_at.desc()).limit(50)).all())
    rows = db.execute(select(ParseJob, Document.title).join(Document, Document.id == ParseJob.doc_id)
                      .where(acc.not_private_to_others(me.id))
                      .order_by(ParseJob.queued_at.desc()).limit(200)).all()
    return [{"id": j.id, "docId": j.doc_id, "docTitle": title, "kind": j.kind, "status": j.status,
             "attempts": j.attempts, "lastError": j.last_error, "queuedAt": j.queued_at,
             "startedAt": j.started_at, "finishedAt": j.finished_at} for j, title in rows]


# ═══ 删除、下架 ═══════════════════════════════════════════

def delete_document(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, doc_id: uuid.UUID,
                    audit: bool = True) -> Document:
    """彻底删：记录、原件、知识库里那份一起删，不能恢复。"""
    doc = manageable(db, me, doc_id)
    kb_row = doc.kb
    if kb_row.tier == KbTier.SHARED and not is_headquarters():
        raise ApiError.rule("SHARED_KB_READONLY", "共享库内容由总部下发，本地不能直接删除——由总部撤回后随同步移除（FR-2.2）")
    if doc.is_virtual:
        raise ApiError.rule("VIRTUAL_DOC_NO_DELETE", "该条目由业务模块自动维护（故障案例等），请在对应模块中处理")
    if doc.parse_status in (ParseStatus.PARSING, ParseStatus.REPARSING, ParseStatus.QUEUED) and doc.kb_doc_id:
        kbsync.refresh(db, kb, doc)
        if doc.parse_status in (ParseStatus.PARSING, ParseStatus.REPARSING) and not kbsync.is_stuck(db, doc):
            db.commit()
            raise ApiError.rule("DOC_PARSING", "该文档正在解析中，等本轮结束或失败后再删除")
    title, kb_name, file_key = audit_name(doc), kb_row.name, doc.file_key
    dataset_id, kb_doc_id = doc.kb_dataset_id, doc.kb_doc_id
    for model, col in ((DocMetadata, DocMetadata.document_id), (DocumentKb, DocumentKb.document_id),
                       (DocShare, DocShare.document_id), (ParseJob, ParseJob.doc_id)):
        db.execute(delete(model).where(col == doc_id))
    db.delete(doc)
    if doc.scope_changed_at is not None:
        acc.bump_scope_mark(db)
    db.commit()
    try:
        storage.delete(file_key)
    except OSError:
        log.exception("原件没删掉：%s", file_key)   # 孤儿文件不挡删除
    kbsync.remove(db, kb, dataset_id, kb_doc_id)
    db.commit()
    if audit:
        write_audit("doc.delete", user=me, target_type="document", target_id=doc_id,
                    detail={"title": title, "kb": kb_name, "files": 1})
    return doc


def set_withdrawn(db: Session, me: CurrentUser, kb: KbGateway, doc_id: uuid.UUID, withdrawn: bool) -> None:
    """资料管理员把一份文件下架（不删）或重新上架。下架后谁也查不到、打不开。"""
    doc = manageable(db, me, doc_id)
    ensure_kb_writable(doc.kb)
    if doc.is_virtual:
        raise ApiError.rule("VIRTUAL_DOC_MANAGED", "该文档由业务模块自动维护（故障案例等），请在对应模块中处理")
    if not withdrawn and (doc.deleted_at is not None or doc.superseded_at is not None):
        raise ApiError.rule("DOC_NOT_RESTORABLE", "这份文件在回收站里或已被新版本替换，不能直接上架")
    # 发布到公开库、还没确认的那份副本，就是靠「下架」挡着的：上架只能走发布那一页的「确认」
    if not withdrawn and db.scalar(select(PublishRecord.id).where(
            PublishRecord.public_doc_id == doc.id, PublishRecord.confirmed_at.is_(None)).limit(1)) is not None:
        raise ApiError.rule("PUBLISH_NOT_CONFIRMED", "这是发布到公开库、还没确认的副本，要对外可见请到「发布」里确认")
    doc.is_withdrawn = withdrawn
    if doc.deleted_at is not None:
        doc.withdrawn_before_trash = True   # 在「最近删除」里被下架的：找回来也还是下架
    db.commit()
    kbsync.apply_enabled(kb, doc)
    db.commit()
    write_audit("doc.withdraw_admin" if withdrawn else "doc.unwithdraw_admin", user=me,
                target_type="document", target_id=doc_id, detail={"title": audit_name(doc)})


def share_departments(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """选「指定部门」用的部门树（本公司），带每个部门现在有几个人。"""
    members = dict(db.execute(select(AppUser.department_id, func.count(AppUser.id)).where(
        AppUser.company_id == me.company_id, AppUser.is_active.is_(True), AppUser.department_id.is_not(None))
        .group_by(AppUser.department_id)).all())
    rows = db.scalars(select(Department).where(Department.company_id == me.company_id)
                      .order_by(Department.sort_order, Department.name)).all()
    return [{"id": d.id, "name": d.name, "parentId": d.parent_id, "members": int(members.get(d.id, 0))}
            for d in rows]


def set_library_share(db: Session, me: CurrentUser, doc_id: uuid.UUID, visibility: str,
                      dept_ids: Iterable[uuid.UUID] | None) -> None:
    """资料管理员定资料库里的一份谁能查：全公司，或者只给几个部门。立刻生效。

    资料夹里的归上传的人自己定（app/modules/drive）；公开库的本来就对外，限不了部门。
    """
    doc = manageable(db, me, doc_id)
    if doc.deleted_at is not None or doc.superseded_at is not None:
        raise ApiError.rule("DOC_NOT_FOUND", "文件不存在，可能已经删了")
    ensure_kb_writable(doc.kb)
    if doc.is_virtual:
        raise ApiError.rule("VIRTUAL_DOC_MANAGED", "该文档由业务模块自动维护（故障案例等），请在对应模块中处理")
    if doc.in_drive:
        raise ApiError.rule("DRIVE_SCOPE_BY_OWNER", "这份在员工自己的资料夹里，谁能查由上传的人自己定")
    if doc.kb.tier == KbTier.PUBLIC:
        raise ApiError.rule("PUBLIC_DOC_SCOPE", "公开库的资料对外公开，不能只给某个部门")
    if visibility not in (DocVisibility.COMPANY, DocVisibility.DEPARTMENTS):
        raise ApiError.rule("VISIBILITY_INVALID", "只能选「全公司」或「指定部门」")
    set_share(db, me, doc, visibility, dept_ids)
    doc.scope_changed_at = utcnow()
    db.commit()
    write_audit("doc.share", user=me, target_type="document", target_id=doc_id,
                detail={"title": doc.title, "visibility": visibility, "shareDepts": len(share_ids_of(db, doc_id))})


# ═══ 上传统计 ═════════════════════════════════════════════

def stats(db: Session, me: CurrentUser) -> dict[str, Any]:
    """总共多少资料、每个人传了多少。删掉的、被新版本换下来的、别人没分享的不算，和文档列表一致。"""
    since = utcnow() - timedelta(days=30)
    raw = db.execute(
        select(Document.uploaded_by_id, Document.review, Document.parse_status,
               func.count(Document.id), func.coalesce(func.sum(Document.file_size), 0),
               func.sum(case((Document.uploaded_at >= since, 1), else_=0)),
               func.max(Document.uploaded_at, type_=UtcDateTime))
        .where(Document.deleted_at.is_(None), Document.superseded_at.is_(None), acc.not_private_to_others(me.id))
        .group_by(Document.uploaded_by_id, Document.review, Document.parse_status)).all()
    groups = [upload_stats.UploadGroup(r[0], r[1], r[2], int(r[3]), int(r[4] or 0), int(r[5] or 0), r[6]) for r in raw]
    ids = list({g.user_id for g in groups})
    users = {u.id: u for u in db.scalars(select(AppUser).where(AppUser.id.in_(ids))).all()} if ids else {}
    depts = dict(db.execute(select(Department.id, Department.name)).all())
    rows = []
    for user_id, t in upload_stats.by_user(groups):
        u = users.get(user_id)
        dept = depts.get(u.department_id) if u is not None and u.department_id else None
        rows.append({
            "userId": user_id,
            "name": u.display_name if u else ("系统" if user_id == EMPTY_ID else "已删除账号"),
            "dept": dept or (u.department if u else None),
            "tally": t.as_dict(),
        })
    return {"total": upload_stats.tally(groups).as_dict(), "users": rows}


# ═══ 批量修正元数据 ═══════════════════════════════════════

def batch_update_metadata(db: Session, me: CurrentUser, where: MetaBatchFilter, to: MetaBatchSet) -> int:
    """照老系统 BatchUpdateMetadataAsync：至少给一个条件；写进去的设备类型、文档类别要在词表里，项目编号要在台账里。"""
    from app.modules.projects.models import Project
    from app.modules.vocab import service as vocab

    # 只有空格的当没给
    cond, new = ({k: v for k, v in b.model_dump().items() if v is not None and str(v).strip()} for b in (where, to))
    if not cond:
        raise ApiError.rule("BATCH_FILTER_EMPTY", "批量修正必须至少给一个筛选条件，不允许全库改写")
    if not new:
        raise ApiError.rule("BATCH_SET_EMPTY", "没有要写入的值")
    if "device_type" in new and not vocab.is_valid(db, vocab.VocabKeys.DEVICE_TYPE, new["device_type"]):
        raise ApiError.rule("META_DEVICE_TYPE", f"设备类型「{new['device_type']}」不在受控词表中")
    if "doc_category" in new and not vocab.is_valid(db, vocab.VocabKeys.DOC_CATEGORY, new["doc_category"]):
        raise ApiError.rule("META_DOC_CATEGORY", f"文档类别「{new['doc_category']}」不在受控词表中")
    if "project_no" in new and db.get(Project, new["project_no"]) is None:
        raise ApiError.rule("META_PROJECT_NOT_FOUND", f"项目编号 {new['project_no']} 不在台账中")

    q = select(DocMetadata).join(Document, Document.id == DocMetadata.document_id).where(
        acc.not_private_to_others(me.id))
    # 共享库的由总部下发，本地批改不碰
    if not is_headquarters():
        q = q.join(KnowledgeBase, KnowledgeBase.id == Document.kb_id).where(KnowledgeBase.tier != KbTier.SHARED)
    for key, value in cond.items():
        q = q.where((Document.kb_id if key == "kb_id" else getattr(DocMetadata, key)) == value)
    rows = db.scalars(q).all()
    for m in rows:
        for key, value in new.items():
            setattr(m, key, value)
    db.commit()
    write_audit("meta.batch_update", user=me, detail={
        "filter": where.model_dump(mode="json", by_alias=True), "set": to.model_dump(mode="json", by_alias=True),
        "affected": len(rows)})
    return len(rows)


# ═══ 下载、预览 ═══════════════════════════════════════════

def ensure_doc_access(db: Session, me: CurrentUser, doc_id: uuid.UUID, action: str) -> Document:
    """下载、看图、读原文同一套判断：查资料挡住的东西，换个接口不能就拿得到。

    不让看的：记一条操作记录（带真实原因），对外只说一句含糊的话。
    """
    doc = get_document(db, doc_id)
    deny = acc.Access(db, me).read_deny_reason(doc)
    if deny is not None:
        write_audit(action, "Denied", user=me, target_type="document", target_id=doc_id, detail={"reason": deny})
        if acc.private_to_others(doc, me.id):
            raise ApiError.rule("DOC_NOT_FOUND", "文档不存在")      # 没分享的：有没有这份也不说
        raise ApiError.forbidden("FORBIDDEN_DOCUMENT", acc.MSG_FORBIDDEN_DOCUMENT)
    return doc


def open_for_download(db: Session, me: CurrentUser, storage: FileStorage, doc_id: uuid.UUID) -> tuple[Document, str]:
    """返回（文件记录，原件在磁盘上的路径）。"""
    doc = ensure_doc_access(db, me, doc_id, "doc.download")
    if doc.is_virtual:
        raise ApiError.rule("VIRTUAL_DOC_NO_FILE", "该条目由业务模块自动维护，没有可下载的原始文件")
    if not storage.exists(doc.file_key):
        raise ApiError.not_found("FILE_MISSING", "原件找不到了，请联系管理员")
    write_audit("doc.download", user=me, target_type="document", target_id=doc_id)
    return doc, str(storage.path(doc.file_key))
