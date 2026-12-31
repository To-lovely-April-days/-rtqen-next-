"""资料夹（照老系统 DriveService）。

上传走员工上传那条路（内部资料库、交部门主管审；主管自己传的直接通过），再记上在哪个文件夹、谁能查
（默认仅自己：主管也看不到，不用审；分享出去才交主管审）、第几版。删了进「最近删除」同时下架，30 天后彻底删掉；分享着的找回要重新审。
直接传进资料库的文件（不在资料夹里的）删除、找回、30 天清理也走这里，规则一样：只能动自己传的。

自己的随便管；主管能看本部门（含下级部门）每个人的、并在这里审；资料管理员能看全部。别人的资料夹只能看、不能动。

注意次序：先 ``db.commit()`` 再 ``write_audit``（见 app/core/audit.py 的说明）。
"""
from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.core.audit import write_audit
from app.core.beijing import beijing_now
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway
from app.modules.accounts.models import AppUser, Department
from app.modules.accounts.permissions import PermissionKeys, UserKind
from app.modules.documents import access as acc
from app.modules.documents import kbsync
from app.modules.documents import service as docs
from app.modules.documents.enums import TRASH_DAYS, DocVisibility, ParseStatus, ReviewStatus
from app.modules.documents.models import DocMetadata, DocShare, Document, PublishRecord
from app.modules.documents.storage import FileStorage
from app.modules.drive import guess, vocab
from app.modules.drive.models import DocFolder
from app.modules.drive.schemas import DriveFilePatch

log = logging.getLogger("rtqen.drive")

FOLDER_NAME_MAX = 60
FILE_NAME_MAX = 160
SEARCH_LIMIT = 200
SHARED_LIMIT = 300
NO_DEPT = "未分部门"


def _stem(name: str) -> str:
    return os.path.splitext(name)[0]


def _ext(name: str) -> str:
    return os.path.splitext(name)[1]


def _chunks(ids: Sequence[Any], size: int = 900) -> Iterable[Sequence[Any]]:
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


# ═══ 能看谁的 ═════════════════════════════════════════════

def _ensure_browse(db: Session, me: CurrentUser, owner_id: uuid.UUID) -> None:
    """自己的随便看；别人的要是本公司的、而且归我管（主管管本部门及下级，资料管理员管全部）。"""
    if owner_id == me.id:
        return
    same_company = db.scalar(select(AppUser.id).where(AppUser.id == owner_id,
                                                      AppUser.company_id == me.company_id)) is not None
    if same_company and acc.approval_scope(db, me).covers(owner_id):
        return
    write_audit("drive.browse", "Denied", user=me, target_type="user", target_id=owner_id)
    raise ApiError.forbidden("FORBIDDEN_DRIVE", "你不能看这个人的资料夹。本次请求已被记录。")


def _live_conditions(owner_id: uuid.UUID, viewer_id: uuid.UUID) -> list[Any]:
    """这个人资料夹里现在的文件：没删、没被新版本替换；有新版本还在审的，只显示新版本。
    看别人的资料夹时，他没分享的不列。"""
    newer = aliased(Document)
    has_newer = exists(select(newer.id).where(
        newer.replaces_id == Document.id, newer.deleted_at.is_(None), newer.superseded_at.is_(None)))
    return [Document.in_drive.is_(True), Document.uploaded_by_id == owner_id, Document.deleted_at.is_(None),
            Document.superseded_at.is_(None), ~has_newer, acc.not_private_to_others(viewer_id)]


def file_rows(db: Session, files: Sequence[Document],
              paths: dict[uuid.UUID, str | None] | None = None) -> list[dict[str, Any]]:
    """资料夹里的一行文件（字段照老接口的 DriveFileRow）。「指定部门」的补上分享给了哪些部门。"""
    files = list(files)
    maps = docs._maps_for(db, files)
    older_live = docs._older_live(db, files)
    rows = []
    for d in files:
        meta = maps["meta"].get(d.id)
        reviewer = maps["users"].get(d.reviewed_by_id) if d.reviewed_by_id else None
        shares = maps["shares"].get(d.id) if d.visibility == DocVisibility.DEPARTMENTS else None
        rows.append({
            "id": d.id, "folderId": d.folder_id, "title": d.title, "fileName": d.file_name,
            "fileSize": d.file_size, "uploadedAt": d.uploaded_at,
            "docCategory": meta.doc_category if meta else None,
            "customerName": meta.customer_name if meta else None,
            "review": d.review, "reviewNote": d.review_note, "reviewedAt": d.reviewed_at,
            "reviewerName": reviewer.display_name if reviewer else None,
            "parseStatus": d.parse_status, "parseError": d.parse_error,
            "visibility": d.visibility, "classification": d.classification,
            "version": d.version, "olderLive": d.id in older_live, "deletedAt": d.deleted_at,
            "folderPath": paths.get(d.id) if paths else None,
            "shareDepts": [{"id": s[0], "name": s[1]} for s in shares] if shares is not None else None,
        })
    return rows


# ═══ 左边那棵树 ═══════════════════════════════════════════

def people(db: Session, me: CurrentUser) -> dict[str, Any]:
    """我自己、我能看的人（按部门分组）、交给谁审。桌面端也靠它认「现在登录的是谁」。"""
    scope = acc.approval_scope(db, me)
    self_row = db.get(AppUser, me.id)
    depts = {d.id: d for d in db.scalars(select(Department).where(Department.company_id == me.company_id)).all()}

    if scope.all:
        rows = db.execute(select(AppUser.id, AppUser.display_name, AppUser.department_id).where(
            AppUser.company_id == me.company_id, AppUser.is_active.is_(True),
            AppUser.kind == UserKind.EMPLOYEE, AppUser.id != me.id)).all()
    else:
        rows = []
        for part in _chunks(list(scope.user_ids)):
            rows += db.execute(select(AppUser.id, AppUser.display_name, AppUser.department_id).where(
                AppUser.id.in_(part), AppUser.is_active.is_(True))).all()

    pending = {r[0]: int(r[1]) for r in db.execute(
        select(Document.uploaded_by_id, func.count(Document.id)).where(
            Document.in_drive.is_(True), Document.review == ReviewStatus.PENDING, Document.deleted_at.is_(None),
            Document.superseded_at.is_(None), Document.visibility != DocVisibility.OWNER)
        .group_by(Document.uploaded_by_id)).all()}

    by_dept: dict[uuid.UUID | None, list[tuple[uuid.UUID, str]]] = {}
    for user_id, name, dept_id in rows:
        by_dept.setdefault(dept_id, []).append((user_id, name))
    groups = []
    for dept_id, members in by_dept.items():
        d = depts.get(dept_id) if dept_id is not None else None
        groups.append(((d.sort_order or 0) if d is not None else 2 ** 31 - 1, {
            "deptId": dept_id, "deptName": d.name if d is not None else NO_DEPT,
            "people": [{"id": u, "name": n, "pending": pending.get(u, 0)}
                       for u, n in sorted(members, key=lambda m: m[1])],
        }))
    groups.sort(key=lambda g: (g[0], g[1]["deptName"]))

    approver = acc.approver_for(db, me.id, me.company_id)
    my_dept = depts.get(self_row.department_id) if self_row.department_id is not None else None
    return {
        "me": {"id": me.id, "name": self_row.display_name, "pending": pending.get(me.id, 0)},
        "myDept": my_dept.name if my_dept is not None else None,
        "autoApprove": approver.auto_approve, "approverName": approver.approver_name,
        "canReview": scope.is_approver, "groups": [g[1] for g in groups],
        "myDeptId": self_row.department_id,
    }


# ═══ 文件夹 ═══════════════════════════════════════════════

def _folder_rows(db: Session, owner_id: uuid.UUID, viewer_id: uuid.UUID) -> list[dict[str, Any]]:
    folders = db.scalars(select(DocFolder).where(DocFolder.owner_id == owner_id)).all()
    counts: dict[uuid.UUID, list[int]] = {}
    for folder_id, review in db.execute(select(Document.folder_id, Document.review).where(
            *_live_conditions(owner_id, viewer_id), Document.folder_id.is_not(None))).all():
        c = counts.setdefault(folder_id, [0, 0])
        c[0] += 1
        if review == ReviewStatus.PENDING:
            c[1] += 1
    if owner_id != viewer_id:
        # 别人的资料夹：里面没有分享出来的文件，文件夹的名字也不露
        parents = {f.id: f.parent_id for f in folders}
        keep: set[uuid.UUID] = set()
        for folder_id in counts:
            cur: uuid.UUID | None = folder_id
            while cur is not None and cur not in keep:
                keep.add(cur)
                cur = parents.get(cur)
        folders = [f for f in folders if f.id in keep]
    return [{"id": f.id, "parentId": f.parent_id, "name": f.name,
             "files": counts.get(f.id, [0, 0])[0], "pending": counts.get(f.id, [0, 0])[1]}
            for f in sorted(folders, key=lambda f: f.name)]


def folders(db: Session, me: CurrentUser, owner_id: uuid.UUID) -> list[dict[str, Any]]:
    """这个人的全部文件夹（平铺，带每个文件夹里有几份、几份待审）。"""
    _ensure_browse(db, me, owner_id)
    return _folder_rows(db, owner_id, me.id)


def _path_of(folder_id: uuid.UUID | None, by_id: dict[uuid.UUID, dict[str, Any]]) -> str | None:
    parts: list[str] = []
    cur = folder_id
    while cur is not None and cur in by_id and len(parts) < 20:
        parts.insert(0, by_id[cur]["name"])
        cur = by_id[cur]["parentId"]
    return " / ".join(parts) if parts else None


def list_items(db: Session, me: CurrentUser, owner_id: uuid.UUID, folder_id: uuid.UUID | None,
               search: str | None) -> dict[str, Any]:
    """一个文件夹里的子文件夹和文件；search 不为空时在这个人整个资料夹里按名字找。"""
    _ensure_browse(db, me, owner_id)
    owner_name = db.scalar(select(AppUser.display_name).where(AppUser.id == owner_id))
    all_folders = _folder_rows(db, owner_id, me.id)
    out: dict[str, Any] = {"ownerId": owner_id, "ownerName": owner_name, "mine": owner_id == me.id}
    q = (search or "").strip()
    if q:
        files = db.scalars(select(Document).where(
            *_live_conditions(owner_id, me.id), Document.file_name.icontains(q, autoescape=True))
            .order_by(Document.uploaded_at.desc()).limit(SEARCH_LIMIT)).all()
        by_id = {f["id"]: f for f in all_folders}
        out["folders"] = [f for f in all_folders if q.lower() in f["name"].lower()]
        out["files"] = file_rows(db, files, {d.id: _path_of(d.folder_id, by_id) for d in files})
        return out
    if folder_id is not None and all(f["id"] != folder_id for f in all_folders):
        raise ApiError.rule("FOLDER_NOT_FOUND", "文件夹不存在，可能已经删了")
    in_folder = Document.folder_id.is_(None) if folder_id is None else Document.folder_id == folder_id
    files = db.scalars(select(Document).where(*_live_conditions(owner_id, me.id), in_folder)
                       .order_by(Document.uploaded_at.desc())).all()
    out["folders"] = [f for f in all_folders if f["parentId"] == folder_id]
    out["files"] = file_rows(db, files)
    return out


def _my_folder(db: Session, me: CurrentUser, folder_id: uuid.UUID) -> DocFolder:
    f = db.scalar(select(DocFolder).where(DocFolder.id == folder_id, DocFolder.owner_id == me.id))
    if f is None:
        raise ApiError.rule("FOLDER_NOT_FOUND", "文件夹不存在，可能已经删了")
    return f


def _ensure_folder_name_free(db: Session, me: CurrentUser, parent_id: uuid.UUID | None, name: str,
                             self_id: uuid.UUID | None) -> None:
    """同一层里文件夹不能重名（不分大小写）。"""
    same_parent = DocFolder.parent_id.is_(None) if parent_id is None else DocFolder.parent_id == parent_id
    for other_id, other_name in db.execute(select(DocFolder.id, DocFolder.name).where(
            DocFolder.owner_id == me.id, same_parent)).all():
        if other_id != self_id and other_name.lower() == name.lower():
            raise ApiError.rule("FOLDER_NAME_TAKEN", f"这里已经有叫「{name}」的文件夹了")


def create_folder(db: Session, me: CurrentUser, parent_id: uuid.UUID | None, name: str | None) -> dict[str, Any]:
    name = docs.clean_name(name, FOLDER_NAME_MAX, "文件夹")
    if parent_id is not None:
        _my_folder(db, me, parent_id)
    _ensure_folder_name_free(db, me, parent_id, name, None)
    f = DocFolder(id=new_id(), owner_id=me.id, parent_id=parent_id, name=name, created_at=utcnow())
    db.add(f)
    db.commit()
    return {"id": f.id, "parentId": f.parent_id, "name": f.name, "files": 0, "pending": 0}


def update_folder(db: Session, me: CurrentUser, folder_id: uuid.UUID, name: str | None,
                  parent_id: uuid.UUID | None, to_root: bool) -> None:
    """改名、挪到别的文件夹里（toRoot = 挪到最外层）。"""
    f = _my_folder(db, me, folder_id)
    parent = f.parent_id
    if to_root:
        parent = None
    elif parent_id is not None and parent_id != f.parent_id:
        _my_folder(db, me, parent_id)
        # 不能挪进自己或自己下面的文件夹
        mine = dict(db.execute(select(DocFolder.id, DocFolder.parent_id).where(DocFolder.owner_id == me.id)).all())
        cur: uuid.UUID | None = parent_id
        seen: set[uuid.UUID] = set()
        while cur is not None and cur not in seen:
            if cur == folder_id:
                raise ApiError.rule("FOLDER_MOVE_INTO_SELF", "不能把文件夹挪进它自己里面")
            seen.add(cur)
            cur = mine.get(cur)
        parent = parent_id
    new_name = f.name if name is None else docs.clean_name(name, FOLDER_NAME_MAX, "文件夹")
    if new_name != f.name or parent != f.parent_id:
        _ensure_folder_name_free(db, me, parent, new_name, f.id)
    f.name = new_name
    f.parent_id = parent
    db.commit()


def _to_trash(doc: Document, now: datetime) -> None:
    """放进「最近删除」，同时下架。原来就被资料管理员下架了的记下来，找回时不能顺带又上架。"""
    # 没分享的也可能记着（分享期间被下架过，见 review_after_scope），别丢了
    doc.withdrawn_before_trash = doc.is_withdrawn or (acc.is_private(doc) and doc.withdrawn_before_trash)
    doc.deleted_at = now
    doc.is_withdrawn = True


def delete_folder(db: Session, me: CurrentUser, kb: KbGateway, folder_id: uuid.UUID) -> int:
    """删文件夹：里面的文件都进「最近删除」（同时下架），文件夹本身（连同下面的）删掉。返回进了回收站几份。"""
    _my_folder(db, me, folder_id)
    all_folders = db.scalars(select(DocFolder).where(DocFolder.owner_id == me.id)).all()
    gone = {folder_id}
    added = True
    while added:
        added = False
        for f in all_folders:
            if f.parent_id is not None and f.parent_id in gone and f.id not in gone:
                gone.add(f.id)
                added = True
    now = utcnow()
    files: list[Document] = []
    for part in _chunks(list(gone)):
        files += db.scalars(select(Document).where(
            Document.in_drive.is_(True), Document.uploaded_by_id == me.id, Document.folder_id.in_(part))).all()
    trashed: list[Document] = []
    for d in files:
        d.folder_id = None
        if d.deleted_at is not None or d.superseded_at is not None:
            continue
        _to_trash(d, now)
        trashed.append(d)
    for f in all_folders:
        if f.id in gone:
            db.delete(f)
    db.commit()
    for d in trashed:
        kbsync.apply_enabled(kb, d)
    db.commit()
    write_audit("drive.folder_delete", user=me, target_type="folder", target_id=folder_id,
                detail={"folders": len(gone), "files": len(trashed)})
    return len(trashed)


# ═══ 文件 ═════════════════════════════════════════════════

def _my_live_file(db: Session, me: CurrentUser, doc_id: uuid.UUID) -> Document:
    """自己资料夹里的、没删、没被新版本换下来的那份。别人的、不在资料夹里的都按「不存在」处理。"""
    doc = db.scalar(select(Document).where(
        Document.id == doc_id, Document.in_drive.is_(True), Document.uploaded_by_id == me.id,
        Document.deleted_at.is_(None), Document.superseded_at.is_(None)))
    if doc is None:
        raise ApiError.rule("DOC_NOT_FOUND", "文件不存在，可能已经删了")
    return doc


def _my_deletable(db: Session, me: CurrentUser, doc_id: uuid.UUID) -> Document:
    """能删到「最近删除」的：自己传的、没删、没被新版本换下来的，资料夹里的和直接进资料库的都算。"""
    doc = db.scalar(select(Document).where(
        Document.id == doc_id, Document.uploaded_by_id == me.id,
        Document.deleted_at.is_(None), Document.superseded_at.is_(None)))
    if doc is None:
        raise ApiError.rule("DOC_NOT_FOUND", "文件不存在，可能已经删了")
    if not doc.in_drive:
        docs.ensure_kb_writable(doc.kb)
        if doc.is_virtual:
            raise ApiError.rule("VIRTUAL_DOC_NO_DELETE", "该条目由业务模块自动维护（故障案例等），请在对应模块中处理")
        # 公开库里的发布副本归「发布」那一页管：从这里删了再找回，等于绕过了发布的确认
        if db.scalar(select(PublishRecord.id).where(PublishRecord.public_doc_id == doc.id).limit(1)) is not None:
            raise ApiError.rule("PUBLISHED_COPY", "这是发布到公开库的那一份，要拿下来请到「公开库发布」里撤回")
    return doc


def _taken_names(db: Session, me: CurrentUser, folder_id: uuid.UUID | None,
                 except_id: uuid.UUID | None) -> list[str]:
    """我这个文件夹里现在已经占着的文件名。"""
    in_folder = Document.folder_id.is_(None) if folder_id is None else Document.folder_id == folder_id
    q = select(Document.file_name).where(*_live_conditions(me.id, me.id), in_folder)
    if except_id is not None:
        q = q.where(Document.id != except_id)
    return list(db.scalars(q).all())


def _is_taken(name: str, taken: Iterable[str]) -> bool:
    return name.lower() in {t.lower() for t in taken}


def _remember_guess(db: Session, me: CurrentUser, doc: Document, old: Document | None) -> None:
    """资料类型、客户、设备、年份：新版本沿用旧版的；新文件按文件名先猜好。不提交。"""
    if db.get(DocMetadata, doc.id) is not None:
        return
    old_meta = db.get(DocMetadata, old.id) if old is not None else None
    if old_meta is not None:
        category, customer, device, year = (old_meta.doc_category, old_meta.customer_name,
                                            old_meta.device_type, old_meta.year)
    else:
        cats = [v for v, _ in vocab.terms(db, me, vocab.DOC_CATEGORY)]
        devices = vocab.terms(db, me, vocab.DEVICE_TYPE)
        customers = vocab.terms(db, me, vocab.CUSTOMER_NAME)
        category = guess.category(doc.file_name, cats)
        device_names = [v for v, _ in devices]
        device = guess.pick(doc.file_name, devices) or (
            vocab.DEFAULT_DEVICE if vocab.DEFAULT_DEVICE in device_names or not device_names else device_names[0])
        customer = guess.pick(doc.file_name, customers) or vocab.UNKNOWN_CUSTOMER
        year = guess.year(doc.file_name, beijing_now().year)
    db.add(DocMetadata(document_id=doc.id, customer_name=customer, year=year, device_type=device,
                       doc_category=category))


def upload(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, inc: docs.Incoming,
           folder_id: uuid.UUID | None = None, replace_id: uuid.UUID | None = None, as_copy: bool = False,
           visibility: str | None = None, share_dept_ids: Iterable[uuid.UUID] | None = None,
           kb_ids: Iterable[uuid.UUID] | None = None, classification: str | None = None) -> dict[str, Any]:
    """往资料夹里传一个文件。

    replace_id = 当这份的新版本（放在原来的文件夹、用原来的名字）；as_copy = 同名时另存一份（名字后面加 (2)）；
    visibility + share_dept_ids = 谁能查到（上传人自己定；不填：新版本沿用旧版，新文件只有自己。没分享的不用审，分享的交主管审）。
    kb_ids、classification 可以不给：放进最早建的内部库、用默认密级（新版本沿用旧版的库和密级）。
    """
    name = docs.clean_name(os.path.basename((inc.filename or "").replace("\\", "/")), FILE_NAME_MAX, "文件")
    old: Document | None = None
    picked = list(kb_ids or [])
    if replace_id is not None:
        old = _my_live_file(db, me, replace_id)
        folder_id = old.folder_id
        if not picked and any(k.id == old.kb_id for k in docs.selectable_kb_rows(db, me)):
            picked = [old.kb_id]
    else:
        if folder_id is not None:
            _my_folder(db, me, folder_id)
        taken = _taken_names(db, me, folder_id, None)
        if _is_taken(name, taken):
            if not as_copy:
                raise ApiError.rule("NAME_TAKEN", f"这个文件夹里已经有「{name}」了：当新版本，还是另存一份？")
            name = guess.copy_name(name, taken)

    doc = docs.upload_mine(db, me, kb, storage, inc, picked, classification, None,
                           (visibility or "").strip() or None, share_dept_ids, replace_id,
                           in_drive=True, folder_id=folder_id, file_name=name)
    try:
        _remember_guess(db, me, doc, old)
        db.commit()
    except Exception:  # noqa: BLE001 猜不出来不该把已经传好的文件搞砸
        db.rollback()
        log.exception("按文件名猜资料类型时出错：%s", doc.id)
    return file_rows(db, [db.get(Document, doc.id)])[0]


def update_file(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, doc_id: uuid.UUID,
                patch: DriveFilePatch) -> None:
    """改文件：改名、挪文件夹、改资料类型和客户、改分享范围（收回立刻生效；第一次分享出去要主管审过才生效）。"""
    doc = db.scalar(select(Document).where(
        Document.id == doc_id, Document.in_drive.is_(True), Document.deleted_at.is_(None),
        Document.superseded_at.is_(None)))
    if doc is None or acc.private_to_others(doc, me.id):
        raise ApiError.rule("DOC_NOT_FOUND", "文件不存在，可能已经删了")
    mine = doc.uploaded_by_id == me.id
    # 别人的文件：只有管着他的审批人、在审核时能改资料类型和客户
    if not mine and not (doc.review == ReviewStatus.PENDING and acc.approval_scope(db, me).covers(doc.uploaded_by_id)):
        raise ApiError.forbidden("FORBIDDEN_DRIVE", "别人的资料夹只能看，不能改。")
    if not mine and (patch.name is not None or patch.folder_id is not None or patch.to_root
                     or patch.visibility is not None):
        raise ApiError.forbidden("FORBIDDEN_DRIVE", "别人的文件不能改名、挪动、改分享范围。")
    rescoped = False
    replaced: list[Document] = []
    before = doc.visibility
    if patch.visibility is not None:
        docs.set_share(db, me, doc, patch.visibility, patch.share_dept_ids)
        doc.scope_changed_at = utcnow()
        replaced = docs.review_after_scope(db, me, doc, before)
        # 新版本还在审、旧版照常给人看：改了范围，旧版也跟着变（没分享过的旧版不动，不然等于没审就放出去）
        older = docs.live_ancestor(db, doc) if doc.review != ReviewStatus.APPROVED else None
        if older is not None and not acc.is_private(older) and not acc.is_private(doc):
            docs.set_share(db, me, older, patch.visibility, patch.share_dept_ids)
            older.scope_changed_at = doc.scope_changed_at
        rescoped = before != doc.visibility

    # 先算出最后叫什么、放哪，再看那里有没有重名（一次又改名又挪的，按改完的名字看）
    target = doc.folder_id
    moving = patch.to_root or (patch.folder_id is not None and patch.folder_id != doc.folder_id)
    if moving:
        target = None if patch.to_root else patch.folder_id
        if target is not None:
            _my_folder(db, me, target)
    name = doc.file_name
    if patch.name is not None:
        name = docs.clean_name(patch.name, FILE_NAME_MAX, "文件")
        ext = _ext(doc.file_name)
        if not name.lower().endswith(ext.lower()):
            name += ext   # 扩展名不让改丢
    if (moving or name != doc.file_name) and _is_taken(name, _taken_names(db, me, target, doc.id)):
        if patch.name is None:
            raise ApiError.rule("NAME_TAKEN", f"那个文件夹里已经有「{name}」了，先改个名再挪")
        raise ApiError.rule("NAME_TAKEN", f"这里已经有「{name}」了")
    doc.folder_id = target
    if name != doc.file_name:
        doc.file_name = name
        doc.title = _stem(name)
    meta = db.get(DocMetadata, doc.id)
    if meta is not None:
        if patch.doc_category is not None:
            if not vocab.is_valid(db, me, vocab.DOC_CATEGORY, patch.doc_category):
                raise ApiError.rule("META_DOC_CATEGORY", f"资料类型「{patch.doc_category}」不在词表里")
            meta.doc_category = patch.doc_category
        if patch.customer_name is not None:
            c = patch.customer_name.strip()
            if not c:
                raise ApiError.rule("META_CUSTOMER_REQUIRED", "客户不能是空的，不知道就写「未注明客户」")
            meta.customer_name = c[:100]
    db.commit()
    if rescoped:
        # 不用再审、还没读过的（等审的收回来了）：现在送去读；读过的把开关对上
        if doc.review == ReviewStatus.APPROVED and not doc.kb_doc_id and doc.parse_status == ParseStatus.NOT_PARSED:
            docs._push_safely(db, kb, storage, doc, me.id)
        else:
            kbsync.apply_enabled(kb, doc)
        for o in replaced:
            kbsync.apply_enabled(kb, o)
        db.commit()
    private = acc.is_private(doc)
    write_audit("drive.update", user=me, target_type="document", target_id=doc_id, detail={
        "name": docs.PRIVATE_NAME if private and patch.name is not None else patch.name,
        "docCategory": patch.doc_category,
        "customerName": None if private else patch.customer_name, "review": doc.review if rescoped else None,
        "moved": patch.to_root or patch.folder_id is not None, "visibility": patch.visibility,
        "shareDepts": len(patch.share_dept_ids) if patch.share_dept_ids is not None else None})


def delete_file(db: Session, me: CurrentUser, kb: KbGateway, doc_id: uuid.UUID) -> None:
    """删到「最近删除」，库里同时下架。30 天内能找回。"""
    doc = _my_deletable(db, me, doc_id)
    _to_trash(doc, utcnow())
    db.commit()
    kbsync.apply_enabled(kb, doc)
    db.commit()
    write_audit("drive.delete", user=me, target_type="document", target_id=doc_id,
                detail={"title": docs.audit_name(doc)})


# ═══ 最近删除 ═════════════════════════════════════════════

def trash(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage) -> list[dict[str, Any]]:
    """「最近删除」。过了 30 天的在这时候彻底删掉，原件一起（和老系统一样：本人打开这一页时才清）。"""
    cutoff = utcnow() - timedelta(days=TRASH_DAYS)
    mine = [Document.uploaded_by_id == me.id, Document.deleted_at.is_not(None)]
    expired = db.scalars(select(Document.id).where(*mine, Document.deleted_at < cutoff)).all()
    for doc_id in expired:
        try:
            docs.delete_document(db, me, kb, storage, doc_id)
        except ApiError:
            db.rollback()   # 正在解析之类，下次再删
    rows = db.scalars(select(Document).where(*mine).order_by(Document.deleted_at.desc())).all()
    in_drive = {d.id: d.in_drive for d in rows}
    return [r | {"inDrive": in_drive[r["id"]]} for r in file_rows(db, rows)]


def _my_trashed(db: Session, me: CurrentUser, doc_id: uuid.UUID) -> Document:
    doc = db.scalar(select(Document).where(
        Document.id == doc_id, Document.uploaded_by_id == me.id, Document.deleted_at.is_not(None)))
    if doc is None:
        raise ApiError.rule("DOC_NOT_FOUND", "「最近删除」里没有这个文件")
    return doc


def restore(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, doc_id: uuid.UUID) -> None:
    """找回，回到原来的地方。找回等于重新交一次：分享出去的要主管再审，没分享的不用审，上传时本来就直接通过的（主管自己的、
    资料管理员传进资料库的）照样直接通过；本来就没过审的照旧。删之前已经被资料管理员下架的，找回来还是下架着，
    只有资料管理员能重新上架。"""
    doc = _my_trashed(db, me, doc_id)
    if doc.superseded_at is not None:
        raise ApiError.rule("DOC_SUPERSEDED", "这份已经被新版本换下来了，不能找回")
    if not doc.in_drive:
        docs.ensure_kb_writable(doc.kb)
    if doc.folder_id is not None and db.scalar(select(DocFolder.id).where(
            DocFolder.id == doc.folder_id, DocFolder.owner_id == me.id)) is None:
        doc.folder_id = None   # 原来的文件夹删了：放回最外层
    taken = _taken_names(db, me, doc.folder_id, doc.id) if doc.in_drive else []   # 资料库里不管重名
    if _is_taken(doc.file_name, taken):
        doc.file_name = guess.copy_name(doc.file_name, taken)
        doc.title = _stem(doc.file_name)
    doc.deleted_at = None
    if acc.is_private(doc):
        doc.is_withdrawn = False              # 自己用不受影响；记着的下架等再分享时才算
    else:
        doc.is_withdrawn, doc.withdrawn_before_trash = doc.withdrawn_before_trash, False
    by_admin = not doc.in_drive and me.has(PermissionKeys.CORPUS_MANAGE)
    auto = by_admin or acc.is_private(doc) or acc.approver_for(db, me.id, me.company_id).auto_approve
    if doc.review == ReviewStatus.APPROVED and not auto:
        doc.review = ReviewStatus.PENDING
        doc.review_note = None
        doc.reviewed_by_id = None
        doc.reviewed_at = None
    db.commit()
    # 还是「已通过」的（主管自己的）：没进过知识库的补送一次，进过的把开关对上；要重新审的先关着
    # （资料管理员传进资料库、还没点「提交解析」的不替他送，和刚传完时一样）
    if (doc.review == ReviewStatus.APPROVED and not doc.kb_doc_id and doc.parse_status == ParseStatus.NOT_PARSED
            and not by_admin):
        docs._push_safely(db, kb, storage, doc, me.id)
    else:
        kbsync.apply_enabled(kb, doc)
    db.commit()
    write_audit("drive.restore", user=me, target_type="document", target_id=doc_id,
                detail={"title": docs.audit_name(doc), "review": doc.review})


def purge(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, doc_id: uuid.UUID) -> None:
    """从「最近删除」里彻底删掉：记录、原件、知识库里那份一起删。"""
    _my_trashed(db, me, doc_id)
    docs.delete_document(db, me, kb, storage, doc_id)


# ═══ 分享到我这儿的 ═══════════════════════════════════════

def shared(db: Session, me: CurrentUser, kind: str | None, q: str | None) -> list[dict[str, Any]]:
    """分享到我这儿的（全公司、我所在部门或上级部门、本部门同事），自己分享出去的也在里面。

    kind = all / company / dept；q 按文件名或分享人找。只列本公司的、密级我能看的。
    """
    viewer = acc.viewer_of(db, me)
    chain = list(viewer.dept_chain)
    to_my_dept = exists(select(DocShare.document_id).where(
        DocShare.document_id == Document.id, DocShare.department_id.in_(chain)))
    # 自己分享的也列在里面（和同部门同事看到的一样）：分享给全公司、给本部门的都列；
    # 分享给指定部门的，只有其中有自己所在的部门或它的上级时才列——只分享给别的部门的不算「分享到我这儿」。
    stmt = select(Document, AppUser.display_name, AppUser.department).join(
        AppUser, AppUser.id == Document.uploaded_by_id).where(
        Document.in_drive.is_(True), Document.review == ReviewStatus.APPROVED, Document.is_withdrawn.is_(False),
        Document.deleted_at.is_(None), Document.superseded_at.is_(None),
        Document.visibility != DocVisibility.OWNER,
        acc.visible_clause(viewer),
        or_(Document.uploaded_by_id != me.id, Document.visibility != DocVisibility.DEPARTMENTS, to_my_dept),
        AppUser.company_id == me.company_id,
        Document.classification.in_(list(me.classifications)))
    if kind == "company":
        stmt = stmt.where(Document.visibility == DocVisibility.COMPANY)
    elif kind == "dept":
        stmt = stmt.where(Document.visibility != DocVisibility.COMPANY)
    found = db.execute(stmt).all()
    key = (q or "").strip().lower()
    if key:
        found = [r for r in found if key in r[0].file_name.lower() or key in (r[1] or "").lower()]

    def shared_at(d: Document) -> datetime:
        # 分享时间：审核通过入库的时间；之后改过范围的按改的时间
        at = d.reviewed_at or d.uploaded_at
        return d.scope_changed_at if d.scope_changed_at is not None and d.scope_changed_at > at else at

    top = sorted(found, key=lambda r: shared_at(r[0]), reverse=True)[:SHARED_LIMIT]
    maps = docs._maps_for(db, [r[0] for r in top])
    out = []
    for d, sharer, sharer_dept in top:
        meta = maps["meta"].get(d.id)
        reviewer = maps["users"].get(d.reviewed_by_id) if d.reviewed_by_id else None
        out.append({
            "id": d.id, "fileName": d.file_name, "fileSize": d.file_size,
            "docCategory": meta.doc_category if meta else None,
            "sharerId": d.uploaded_by_id, "sharerName": sharer, "sharerDept": sharer_dept,
            "visibility": d.visibility,
            "shareDepts": [{"id": s[0], "name": s[1]} for s in maps["shares"].get(d.id, [])],
            "sharedAt": shared_at(d),
            "reviewerName": reviewer.display_name if reviewer else None, "reviewedAt": d.reviewed_at,
            "parseStatus": d.parse_status,
        })
    return out


def departments(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """选「指定部门」用的部门树（本公司），带每个部门现在有几个人。"""
    return docs.share_departments(db, me)
