"""项目台账：查、看详情、登记、修改、挂文件（老系统 ProjectService）。

合同金额的裁剪在这里做，界面拿不到就是拿不到；客户账号只看得到自己名下设备对应的项目（数据范围，不是权限开关）。
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import exists, false, or_, select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import Base, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser
from app.modules.accounts.permissions import Classification
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.projects.models import DeliveryStatus, Project

CHAT_LIMIT = 20          # 对话里一次最多给几个项目
DEFAULT_DOC_CATEGORY = "资料"


@dataclass
class ProjectSearch:
    customer_name: str | None = None
    year_from: int | None = None
    year_to: int | None = None
    device_type: str | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    delivery_status: str | None = None
    keyword: str | None = None
    limit: int = 200
    location_hint: str | None = None          # 地点：没有资料确认的项目编号时，退成按客户名或规格里的字找
    project_nos: list[str] | None = None      # 由查资料确认过的项目编号：只回填台账里已有的行，不凭空生成

    def has_condition(self) -> bool:
        """有没有给出至少一个筛选条件。对话里没有条件就不查——那等于要整张台账。"""
        return bool(_text(self.customer_name) or _text(self.device_type) or _text(self.keyword) or _text(self.location_hint)
                    or self.year_from is not None or self.year_to is not None or self.amount_min is not None
                    or self.amount_max is not None or self.delivery_status is not None or self.project_nos)


@dataclass
class ProjectEdit:
    project_no: str | None = None
    customer_name: str | None = None
    year: int | None = None
    device_type: str | None = None
    device_model: str | None = None
    spec_params: str | None = None
    contract_amount: Decimal | None = None
    delivery_status: str | None = None
    owner_id: uuid.UUID | None = None
    doc_path: str | None = None


def _text(s: str | None) -> str:
    return (s or "").strip()


def _num(v: Decimal | None) -> float | int | None:
    if v is None:
        return None
    return int(v) if v == v.to_integral_value() else float(v)


def can_read(me: CurrentUser) -> bool:
    """能不能看台账：查项目的权限（售前 / 售后）或维护台账的权限都行。"""
    return me.has(P.PROJECT_SEARCH) or me.has(P.META_MANAGE)


def can_list_all(me: CurrentUser) -> bool:
    """整张台账只给后台维护台账、管理资料的人。"""
    return can_read(me) and (me.has(P.META_MANAGE) or me.has(P.CORPUS_MANAGE))


def amount_visible(me: CurrentUser) -> bool:
    return me.can_see(Classification.CONFIDENTIAL)


def parse_status(value: str | None) -> str | None:
    """交付状态：认英文代号（不论大小写）和常见的中文说法；认不出返回 None。"""
    v = _text(value)
    if not v:
        return None
    for s in DeliveryStatus.ALL:
        if s.lower() == v.lower():
            return s
    return {"进行中": DeliveryStatus.IN_PROGRESS, "在途": DeliveryStatus.IN_PROGRESS, "未交付": DeliveryStatus.IN_PROGRESS,
            "已交付": DeliveryStatus.DELIVERED, "交付": DeliveryStatus.DELIVERED,
            "已结项": DeliveryStatus.CLOSED, "已完成": DeliveryStatus.CLOSED, "关闭": DeliveryStatus.CLOSED}.get(v)


def _customer_scope(q, me: CurrentUser):
    """客户账号只看本人名下设备对应的项目（经客户设备台账 customer_device.project_no）。员工不受此限。
    设备台账那张表在客户那一块；那块还没装时，客户账号一个项目都看不到（宁可看不到，不能放开）。"""
    if not me.customer_no:
        return q
    devices = Base.metadata.tables.get("customer_device")
    if devices is None:
        return q.where(false())
    return q.where(exists(select(devices.c.id).where(devices.c.customer_no == me.customer_no,
                                                     devices.c.project_no == Project.project_no)))


def _base(me: CurrentUser):
    return _customer_scope(select(Project).where(Project.company_id == me.company_id), me)


def _owner_names(db: Session, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    return dict(db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(ids))).all())


def row(p: Project, owner_name: str | None, with_amount: bool) -> dict[str, Any]:
    return {
        "projectNo": p.project_no, "customerName": p.customer_name, "year": p.year, "deviceType": p.device_type,
        "deviceModel": p.device_model, "specParams": p.spec_params,
        "contractAmount": _num(p.contract_amount) if with_amount else None, "deliveryStatus": p.delivery_status,
        "ownerId": p.owner_id, "ownerName": owner_name, "updatedAt": p.updated_at,
    }


def search(db: Session, me: CurrentUser, req: ProjectSearch) -> dict[str, Any]:
    """组合筛选。返回 ``{"rows", "amountVisible", "amountFilterIgnored"}``。权限由调用的地方查。"""
    visible = amount_visible(me)
    # 没有金额可见权限时金额条件被忽略——要是参与过滤，结果集合的变化本身就会泄露金额区间
    ignored = not visible and (req.amount_min is not None or req.amount_max is not None)

    q = _base(me)
    nos: list[str] = []
    if req.project_nos is not None:
        for x in req.project_nos:
            x = _text(x)
            if x and x not in nos:
                nos.append(x)
        nos = nos[:200]
        q = q.where(Project.project_no.in_(nos)) if nos else q.where(false())
    if _text(req.customer_name):
        q = q.where(Project.customer_name.contains(req.customer_name, autoescape=True))
    if req.year_from is not None:
        q = q.where(Project.year >= req.year_from)
    if req.year_to is not None:
        q = q.where(Project.year <= req.year_to)
    if _text(req.device_type):
        q = q.where(Project.device_type.contains(req.device_type, autoescape=True))   # 「反应釜」能查到「高压反应釜」
    if req.delivery_status is not None:
        q = q.where(Project.delivery_status == req.delivery_status)
    # 有资料确认的项目编号时，地点已经由查资料定过了，不能再拿「华东」这样的字把真项目筛掉
    if _text(req.location_hint) and not nos:
        loc = _text(req.location_hint)
        q = q.where(or_(Project.customer_name.contains(loc, autoescape=True),
                        Project.spec_params.contains(loc, autoescape=True)))
    if _text(req.keyword):
        kw = req.keyword
        q = q.where(or_(Project.project_no.contains(kw, autoescape=True), Project.device_model.contains(kw, autoescape=True),
                        Project.spec_params.contains(kw, autoescape=True)))
    if visible:
        if req.amount_min is not None:
            q = q.where(Project.contract_amount >= req.amount_min)
        if req.amount_max is not None:
            q = q.where(Project.contract_amount <= req.amount_max)

    items = db.scalars(q.order_by(Project.year.desc(), Project.updated_at.desc(), Project.project_no)
                       .limit(max(1, min(1000, req.limit)))).all()
    owners = _owner_names(db, {p.owner_id for p in items if p.owner_id is not None})
    rows = [row(p, owners.get(p.owner_id) if p.owner_id else None, visible) for p in items]
    write_audit("project.search", user=me, detail={
        "CustomerName": req.customer_name, "YearFrom": req.year_from, "YearTo": req.year_to, "DeviceType": req.device_type,
        "DeliveryStatus": req.delivery_status, "Keyword": req.keyword, "LocationHint": req.location_hint,
        "rows": len(rows), "amountVisible": visible, "amountFilterIgnored": ignored})
    return {"rows": rows, "amountVisible": visible, "amountFilterIgnored": ignored}


def _documents(db: Session, me: CurrentUser, project_no: str) -> list[dict[str, Any]]:
    """这个项目下挂的文件，只列这个人能打开的（清单本身也不能露出他打不开的机密文件的存在）。"""
    try:
        from app.modules.documents.access import Access
        from app.modules.documents.models import DocMetadata, Document
    except ImportError:
        return []
    pairs = db.execute(select(Document, DocMetadata).join(DocMetadata, DocMetadata.document_id == Document.id)
                       .where(DocMetadata.project_no == project_no).order_by(Document.uploaded_at.desc())).all()
    access = Access(db, me)
    out = []
    for doc, meta in pairs:
        if doc.deleted_at is not None or doc.superseded_at is not None or not access.can_read(doc):
            continue
        out.append({"docId": doc.id, "title": doc.title, "docCategory": meta.doc_category,
                    "classification": doc.classification, "parseStatus": doc.parse_status, "uploadedAt": doc.uploaded_at})
    return out


def get(db: Session, me: CurrentUser, project_no: str) -> dict[str, Any] | None:
    p = db.scalar(_base(me).where(Project.project_no == project_no))
    if p is None:
        return None
    docs = _documents(db, me, project_no)
    owner = _owner_names(db, {p.owner_id}).get(p.owner_id) if p.owner_id else None
    out = {"row": row(p, owner, amount_visible(me)), "documents": docs}
    write_audit("project.get", user=me, target_type="project", target_id=project_no)
    return out


def _validate(db: Session, e: ProjectEdit) -> None:
    from app.modules.vocab import service as vocab

    e.project_no, e.customer_name = _text(e.project_no), _text(e.customer_name)
    if not e.project_no:
        raise ApiError.rule("PROJECT_NO_REQUIRED", "项目编号必填")
    if len(e.project_no) > 64:
        raise ApiError.rule("PROJECT_NO_TOO_LONG", "项目编号最长 64 个字符")
    if not e.customer_name:
        raise ApiError.rule("CUSTOMER_REQUIRED", "客户名称必填")
    if e.year is None or e.year < 1990 or e.year > 2100:
        raise ApiError.rule("YEAR_INVALID", "年份须为四位数字")
    if not vocab.is_valid(db, vocab.VocabKeys.DEVICE_TYPE, e.device_type):
        raise ApiError.rule("DEVICE_TYPE_INVALID", f"设备类型「{e.device_type or ''}」不在受控词表中")
    if _text(e.delivery_status):
        status = parse_status(e.delivery_status)
        if status is None:
            raise ApiError.rule("DELIVERY_STATUS_INVALID", f"交付状态「{e.delivery_status}」不认识，只能是进行中、已交付、已结项")
        e.delivery_status = status
    else:
        e.delivery_status = None
    if e.contract_amount is not None and (not e.contract_amount.is_finite() or e.contract_amount < 0
                                          or e.contract_amount >= Decimal("1e12")):
        raise ApiError.rule("AMOUNT_INVALID", "合同金额不对")


def _apply(p: Project, e: ProjectEdit) -> None:
    p.customer_name = e.customer_name
    p.year = e.year
    p.device_type = e.device_type
    p.device_model = e.device_model
    p.spec_params = e.spec_params
    p.contract_amount = e.contract_amount
    p.delivery_status = e.delivery_status
    p.owner_id = e.owner_id
    p.doc_path = e.doc_path
    p.updated_at = utcnow()


def create(db: Session, me: CurrentUser, e: ProjectEdit) -> None:
    _validate(db, e)
    if db.get(Project, e.project_no) is not None:   # 项目编号是整张表的主键，别的公司用过的也不能再用
        raise ApiError.rule("PROJECT_EXISTS", f"项目编号 {e.project_no} 已存在")
    p = Project(project_no=e.project_no, company_id=me.company_id, created_at=utcnow())
    _apply(p, e)
    db.add(p)
    db.commit()
    write_audit("project.create", user=me, target_type="project", target_id=e.project_no)


def update(db: Session, me: CurrentUser, project_no: str, e: ProjectEdit) -> None:
    if not _text(e.project_no):
        e.project_no = project_no
    _validate(db, e)
    p = db.scalar(select(Project).where(Project.project_no == project_no, Project.company_id == me.company_id))
    if p is None:
        raise ApiError.rule("PROJECT_NOT_FOUND", "项目不存在")
    _apply(p, e)
    db.commit()
    write_audit("project.update", user=me, target_type="project", target_id=project_no)


# ── 把文件挂到项目上 ─────────────────────────────────────

def _own_project(db: Session, me: CurrentUser, project_no: str) -> Project:
    p = db.scalar(select(Project).where(Project.project_no == _text(project_no), Project.company_id == me.company_id))
    if p is None:
        raise ApiError.rule("PROJECT_NOT_FOUND", "项目不存在")
    return p


def link_documents(db: Session, me: CurrentUser, project_no: str, doc_ids: list[uuid.UUID]) -> int:
    """把几份文件挂到这个项目上（项目详情里就能看到）。只能挂自己打得开的文件。返回挂了几份。"""
    from app.modules.documents.access import Access
    from app.modules.documents.models import DocMetadata, Document

    p = _own_project(db, me, project_no)
    ids = list(dict.fromkeys(doc_ids))[:500]
    if not ids:
        return 0
    docs = {d.id: d for d in db.scalars(select(Document).where(Document.id.in_(ids))).all()}
    access = Access(db, me)
    for i in ids:
        d = docs.get(i)
        if d is None or d.deleted_at is not None or not access.can_read(d):
            raise ApiError.rule("DOC_NOT_FOUND", "有文件不存在，或者你打不开它")
    metas = {m.document_id: m for m in db.scalars(select(DocMetadata).where(DocMetadata.document_id.in_(ids))).all()}
    for i in ids:
        m = metas.get(i)
        if m is None:
            # 新系统上传时不填那张信息表：挂到项目上时按项目的客户、年份、设备补一行
            db.add(DocMetadata(document_id=i, project_no=p.project_no, customer_name=p.customer_name, year=p.year,
                               device_type=p.device_type, doc_category=DEFAULT_DOC_CATEGORY))
        else:
            m.project_no = p.project_no
    no = p.project_no
    db.commit()
    write_audit("project.link", user=me, target_type="project", target_id=no, detail={"docs": [str(i) for i in ids]})
    return len(ids)


def unlink_documents(db: Session, me: CurrentUser, project_no: str, doc_ids: list[uuid.UUID]) -> int:
    """把文件从这个项目上摘下来（文件本身不动）。返回摘了几份。"""
    from app.modules.documents.models import DocMetadata

    p = _own_project(db, me, project_no)
    ids = list(dict.fromkeys(doc_ids))[:500]
    if not ids:
        return 0
    metas = db.scalars(select(DocMetadata).where(DocMetadata.document_id.in_(ids), DocMetadata.project_no == p.project_no)).all()
    for m in metas:
        m.project_no = None
    n, no = len(metas), p.project_no
    db.commit()
    write_audit("project.unlink", user=me, target_type="project", target_id=no, detail={"docs": [str(m.document_id) for m in metas]})
    return n


# ── 给别的块 ─────────────────────────────────────────────

def sensitive_terms(db: Session, user: CurrentUser) -> tuple[list[str], list[str]]:
    """出外网前要隐去的词：本公司台账里的客户名、项目编号。"""
    names = db.scalars(select(Project.customer_name).where(Project.company_id == user.company_id).distinct().limit(2000)).all()
    nos = db.scalars(select(Project.project_no).where(Project.company_id == user.company_id).limit(5000)).all()
    return list(names), list(nos)


# ── 给别的块用的（启动时在 router.wire 里登记）────────────────────

def ledger_lookup(db: Session, me: CurrentUser, project_no: str) -> dict[str, Any] | None:
    """对话项目关联台账用（``chat_projects.service.register_ledger_lookup``）：这个项目号在台账里的那一行。
    没有查台账的权限抛 403；台账里没有（或这个人看不到）返回 None。不记操作记录：每一问发给模型之前都会来取一次。"""
    if not can_read(me):
        raise ApiError.forbidden("FORBIDDEN", "你没有查台账的权限")
    p = db.scalar(_base(me).where(Project.project_no == _text(project_no)))
    if p is None:
        return None
    owner = _owner_names(db, {p.owner_id}).get(p.owner_id) if p.owner_id else None
    return {"no": p.project_no, "customer": p.customer_name, "year": p.year, "device": p.device_type,
            "model": p.device_model, "status": p.delivery_status, "owner": owner, "params": p.spec_params}


def home_candidates(db: Session, me: CurrentUser, hay: list[str], now: Any) -> list[Any]:  # noqa: ARG001
    """首页「今天的正事」：他负责的项目近 3 天台账有变动的（最多 2 个）。老系统 HomeService.CandidatesAsync 的第 ③ 段。"""
    from datetime import timedelta, timezone

    from app.modules.home import brief

    if not me.has(P.PROJECT_SEARCH):
        return []
    since = now.astimezone(timezone.utc) - timedelta(days=3)
    rows = db.scalars(select(Project).where(Project.company_id == me.company_id, Project.owner_id == me.id,
                                            Project.updated_at >= since)
                      .order_by(Project.updated_at.desc()).limit(2)).all()
    labels = {DeliveryStatus.IN_PROGRESS: "进行中", DeliveryStatus.DELIVERED: "已交付", DeliveryStatus.CLOSED: "已关闭"}
    out: list[Any] = []
    for i, p in enumerate(rows, start=1):
        status = labels.get(p.delivery_status or "", "有更新")
        at = p.updated_at.astimezone(timezone(timedelta(hours=8)))
        out.append(brief.Candidate(
            f"J{i}", "project", "⏰", status, "warn",
            f"他负责的项目 {p.project_no}（{p.customer_name} · {p.device_type}）台账 {at.month}月{at.day}日 有更新，状态：{status}",
            f"{p.project_no} {p.customer_name} 有更新", f"{p.device_type} · {status}", "看看",
            f"项目 {p.project_no} 最近有什么变化？现在进展到哪一步？"))
    return out
