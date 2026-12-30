"""组织架构树 + 按部门审批 + 新增客户申请。照搬老系统 OrgService.cs。
谁审谁的规则在 tree.py（纯计算），这里只取数、落库、留痕。"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser, Department
from app.modules.accounts.permissions import AuditResult, PermissionKeys, UserKind
from app.modules.org import hooks, tree
from app.modules.org.models import CustomerRequest, CustomerRequestStatus

EMPTY_ID = uuid.UUID(int=0)


def nodes_of(db: Session, company_id: uuid.UUID) -> list[tree.Node]:
    rows = db.execute(select(Department.id, Department.parent_id, Department.head_user_id, Department.name)
                      .where(Department.company_id == company_id)).all()
    return [tree.Node(r[0], r[1], r[2], r[3]) for r in rows]


def _log(action: str, me: CurrentUser, target_id: Any, detail: dict[str, Any]) -> None:
    write_audit(action, user=me, target_type="department", target_id=target_id, detail=detail)


# ── 部门树 ───────────────────────────────────────────────

def dept_row(d: Department, head_name: str | None, member_count: int) -> dict[str, Any]:
    return {"id": d.id, "name": d.name, "parentId": d.parent_id, "headUserId": d.head_user_id,
            "headName": head_name, "sortOrder": d.sort_order, "memberCount": member_count}


def tree_rows(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    depts = db.scalars(select(Department).where(Department.company_id == me.company_id)
                       .order_by(Department.sort_order, Department.created_at)).all()
    counts = dict(db.execute(
        select(AppUser.department_id, func.count()).where(
            AppUser.company_id == me.company_id, AppUser.department_id.is_not(None), AppUser.is_active.is_(True))
        .group_by(AppUser.department_id)).all())
    heads = {d.head_user_id for d in depts if d.head_user_id is not None}
    names = dict(db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(heads))).all()) if heads else {}
    return [dept_row(d, names.get(d.head_user_id) if d.head_user_id else None, counts.get(d.id, 0)) for d in depts]


def _must_find(db: Session, me: CurrentUser, dept_id: uuid.UUID) -> Department:
    d = db.scalar(select(Department).where(Department.id == dept_id, Department.company_id == me.company_id))
    if d is None:
        raise ApiError.rule("DEPT_NOT_FOUND", "部门不存在")
    return d


def create_dept(db: Session, me: CurrentUser, name: str | None, parent_id: uuid.UUID | None) -> dict[str, Any]:
    name = (name or "").strip()
    if not name:
        raise ApiError.rule("DEPT_NAME_REQUIRED", "部门名称不能为空")
    if parent_id is not None:
        _must_find(db, me, parent_id)
    q = select(func.max(Department.sort_order)).where(Department.company_id == me.company_id)
    q = q.where(Department.parent_id.is_(None) if parent_id is None else Department.parent_id == parent_id)
    order = db.scalar(q)
    d = Department(id=new_id(), company_id=me.company_id, name=name, parent_id=parent_id,
                   sort_order=(-1 if order is None else order) + 1, created_at=utcnow())
    db.add(d)
    db.commit()
    _log("dept.create", me, d.id, {"name": name, "parentId": parent_id})
    return dept_row(d, None, 0)


def update_dept(db: Session, me: CurrentUser, dept_id: uuid.UUID, name: str | None,
                parent_id: uuid.UUID | None, move_parent: bool) -> None:
    d = _must_find(db, me, dept_id)
    if name is not None:
        name = name.strip()
        if not name:
            raise ApiError.rule("DEPT_NAME_REQUIRED", "部门名称不能为空")
        d.name = name
    if move_parent:
        if parent_id is not None:
            _must_find(db, me, parent_id)
        if tree.would_cycle(nodes_of(db, me.company_id), dept_id, parent_id):
            db.rollback()
            raise ApiError.rule("DEPT_CYCLE", "不能把部门挂到它自己或它的下级部门下面")
        d.parent_id = parent_id
    db.commit()
    _log("dept.update", me, dept_id, {"name": name, "parentId": parent_id, "moveParent": move_parent})


def set_head(db: Session, me: CurrentUser, dept_id: uuid.UUID, head_user_id: uuid.UUID | None) -> None:
    d = _must_find(db, me, dept_id)
    if head_user_id is not None:
        u = db.scalar(select(AppUser).where(AppUser.id == head_user_id, AppUser.company_id == me.company_id,
                                            AppUser.kind == UserKind.EMPLOYEE))
        if u is None:
            raise ApiError.rule("USER_NOT_FOUND", "只能选本公司的员工账号当主管")
        u.department_id = dept_id   # 主管本人也归到这个部门
    d.head_user_id = head_user_id
    db.commit()
    _log("dept.set_head", me, dept_id, {"dept": d.name, "headUserId": head_user_id})


def delete_dept(db: Session, me: CurrentUser, dept_id: uuid.UUID) -> None:
    d = _must_find(db, me, dept_id)
    if db.scalar(select(Department.id).where(Department.parent_id == dept_id).limit(1)) is not None:
        raise ApiError.rule("DEPT_HAS_CHILDREN", "先把下级部门删掉或挪走")
    if db.scalar(select(AppUser.id).where(AppUser.department_id == dept_id).limit(1)) is not None:
        raise ApiError.rule("DEPT_HAS_MEMBERS", "部门里还有人，先把人调到别的部门")
    name = d.name
    db.delete(d)
    db.commit()
    _log("dept.delete", me, dept_id, {"Name": name})


def set_user_department(db: Session, me: CurrentUser, user_id: uuid.UUID, department_id: uuid.UUID | None) -> None:
    u = db.scalar(select(AppUser).where(AppUser.id == user_id, AppUser.company_id == me.company_id))
    if u is None:
        raise ApiError.rule("USER_NOT_FOUND", "账号不存在")
    if department_id is not None:
        _must_find(db, me, department_id)
    # 调离原部门时，若他是原部门主管，主管位置空出来
    q = select(Department).where(Department.head_user_id == user_id)
    if department_id is not None:
        q = q.where(Department.id != department_id)
    for headed in db.scalars(q).all():
        headed.head_user_id = None
    u.department_id = department_id
    db.commit()
    _log("user.set_department", me, user_id, {"user": u.username, "departmentId": department_id})


# ── 审批范围 ─────────────────────────────────────────────

@dataclass(frozen=True)
class ApprovalScope:
    all: bool                                   # 有「语料管理」的：全公司的都能审
    user_ids: frozenset[uuid.UUID] = field(default_factory=frozenset)
    is_head: bool = False

    def covers(self, user_id: uuid.UUID | None) -> bool:
        return self.all or user_id in self.user_ids

    @property
    def is_approver(self) -> bool:
        return self.all or self.is_head


@dataclass(frozen=True)
class ApproverInfo:
    auto_approve: bool            # 本人就是主管：直接通过
    approver_name: str | None     # 交给谁审；None = 没有主管可找，交系统管理员


def scope_of(db: Session, me: CurrentUser) -> ApprovalScope:
    """我能审谁交的东西：管理员（有语料管理）全部；主管是他所管部门及下级部门里的人（不含自己）。"""
    everyone = me.has(PermissionKeys.CORPUS_MANAGE)
    nodes = nodes_of(db, me.company_id)
    if not tree.is_head(nodes, me.id):
        return ApprovalScope(everyone, frozenset(), False)
    depts = tree.scope_of(nodes, me.id)
    users = db.scalars(select(AppUser.id).where(AppUser.department_id.in_(depts), AppUser.id != me.id)).all()
    return ApprovalScope(everyone, frozenset(users), True)


def is_head(db: Session, user_id: uuid.UUID) -> bool:
    return db.scalar(select(Department.id).where(Department.head_user_id == user_id).limit(1)) is not None


def approver_for(db: Session, me: CurrentUser, user_id: uuid.UUID | None = None) -> ApproverInfo:
    """这个人（默认是我）交的东西归谁审。"""
    user_id = user_id or me.id
    nodes = nodes_of(db, me.company_id)
    if tree.is_head(nodes, user_id):
        return ApproverInfo(True, None)
    dept_id = db.scalar(select(AppUser.department_id).where(AppUser.id == user_id))
    dept = tree.approver_dept_for(nodes, dept_id, user_id)
    if dept is None or dept.head_user_id is None:
        return ApproverInfo(False, None)
    name = db.scalar(select(AppUser.display_name).where(AppUser.id == dept.head_user_id))
    return ApproverInfo(False, name)


# ── 新增客户 ─────────────────────────────────────────────

def customer_names(db: Session, me: CurrentUser) -> list[str]:
    fn = hooks.customer_dir("names")
    if fn is not None:
        return list(fn(db, me))
    # 词表那块还没接上：已经通过的申请就是名单
    rows = db.execute(select(CustomerRequest.final_name, CustomerRequest.name).where(
        CustomerRequest.company_id == me.company_id, CustomerRequest.status == CustomerRequestStatus.APPROVED)
        .order_by(CustomerRequest.requested_at)).all()
    out: list[str] = []
    for final, name in rows:
        n = final or name
        if n not in out:
            out.append(n)
    return out


def _add_term(db: Session, me: CurrentUser, name: str) -> None:
    fn = hooks.customer_dir("add")
    if fn is not None:
        fn(db, me, name)
        return
    now = utcnow()
    db.add(CustomerRequest(id=new_id(), company_id=me.company_id, name=name, requested_by_id=me.id, requested_at=now,
                           status=CustomerRequestStatus.APPROVED, final_name=name, reviewed_by_id=me.id, reviewed_at=now))


def _can_manage_customers_directly(db: Session, me: CurrentUser) -> bool:
    return me.has(PermissionKeys.META_MANAGE) or is_head(db, me.id)


def _customer_rows(db: Session, me: CurrentUser, items: list[CustomerRequest]) -> list[dict[str, Any]]:
    uids = {r.requested_by_id for r in items}
    users = {u[0]: u for u in db.execute(
        select(AppUser.id, AppUser.display_name, AppUser.department_id).where(AppUser.id.in_(uids))).all()} if uids else {}
    dept_ids = {u[2] for u in users.values() if u[2] is not None}
    depts = dict(db.execute(select(Department.id, Department.name).where(Department.id.in_(dept_ids))).all()) if dept_ids else {}
    names = customer_names(db, me) if any(r.status == CustomerRequestStatus.PENDING for r in items) else []
    out = []
    for r in items:
        u = users.get(r.requested_by_id)
        out.append({
            "id": r.id, "name": r.name, "reason": r.reason, "requestedById": r.requested_by_id,
            "requesterName": u[1] if u else "已删除账号",
            "requesterDept": depts.get(u[2]) if u and u[2] is not None else None,
            "requestedAt": r.requested_at, "status": r.status, "finalName": r.final_name,
            "reviewNote": r.review_note, "reviewedAt": r.reviewed_at,
            "similar": tree.similar_names(r.name, names) if r.status == CustomerRequestStatus.PENDING else [],
        })
    return out


def add_customer(db: Session, me: CurrentUser, name: str | None) -> None:
    """主管、管理员直接往名单里加客户。"""
    name = (name or "").strip()
    if len(name) < 2:
        raise ApiError.rule("CUSTOMER_NAME_REQUIRED", "客户名称至少两个字")
    if not _can_manage_customers_directly(db, me):
        db.rollback()
        write_audit("customer.add", AuditResult.DENIED, user=me, target_type="vocab", detail={"name": name})
        raise ApiError.forbidden("FORBIDDEN_CUSTOMER", "只有部门主管和管理员能直接新增客户。本次请求已被记录。")
    if name in customer_names(db, me):
        return
    _add_term(db, me, name)
    db.commit()
    write_audit("customer.add", user=me, target_type="vocab", detail={"name": name})


def request_customer(db: Session, me: CurrentUser, name: str | None, reason: str | None) -> dict[str, Any]:
    """名单里没有这个客户：提给部门主管（主管、管理员自己提就直接进名单）。"""
    name = (name or "").strip()
    if len(name) < 2:
        raise ApiError.rule("CUSTOMER_NAME_REQUIRED", "客户名称至少两个字")
    if len(name) > 100:
        raise ApiError.rule("CUSTOMER_NAME_TOO_LONG", "客户名称太长")
    if name in customer_names(db, me):
        raise ApiError.rule("CUSTOMER_EXISTS", "名单里已经有这个客户了，直接提交文件就行")
    if _can_manage_customers_directly(db, me):
        add_customer(db, me, name)
        now = utcnow()
        return {"id": EMPTY_ID, "name": name, "reason": reason, "requestedById": me.id, "requesterName": me.username,
                "requesterDept": None, "requestedAt": now, "status": CustomerRequestStatus.APPROVED, "finalName": name,
                "reviewNote": None, "reviewedAt": now, "similar": []}
    dup = db.scalar(select(CustomerRequest).where(
        CustomerRequest.company_id == me.company_id, CustomerRequest.name == name,
        CustomerRequest.status == CustomerRequestStatus.PENDING))
    if dup is not None:
        return _customer_rows(db, me, [dup])[0]
    req = CustomerRequest(id=new_id(), company_id=me.company_id, name=name,
                          reason=reason.strip() if reason and reason.strip() else None,
                          requested_by_id=me.id, requested_at=utcnow())
    db.add(req)
    db.commit()
    write_audit("customer.request", user=me, target_type="customer_request", target_id=req.id,
                detail={"name": name, "Reason": req.reason})
    return _customer_rows(db, me, [req])[0]


def pending_customer_requests(db: Session, me: CurrentUser, scope: ApprovalScope | None = None) -> list[dict[str, Any]]:
    scope = scope or scope_of(db, me)
    if not scope.is_approver:
        return []
    items = db.scalars(select(CustomerRequest).where(
        CustomerRequest.company_id == me.company_id, CustomerRequest.status == CustomerRequestStatus.PENDING)
        .order_by(CustomerRequest.requested_at).limit(200)).all()
    return _customer_rows(db, me, [r for r in items if scope.covers(r.requested_by_id)])


def my_customer_requests(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    items = db.scalars(select(CustomerRequest).where(CustomerRequest.requested_by_id == me.id)
                       .order_by(CustomerRequest.requested_at.desc()).limit(50)).all()
    return _customer_rows(db, me, list(items))


def _pending_in_scope(db: Session, me: CurrentUser, request_id: uuid.UUID) -> CustomerRequest:
    r = db.scalar(select(CustomerRequest).where(CustomerRequest.id == request_id,
                                                CustomerRequest.company_id == me.company_id))
    if r is None:
        raise ApiError.rule("REQUEST_NOT_FOUND", "申请不存在")
    if not scope_of(db, me).covers(r.requested_by_id):
        db.rollback()
        write_audit("customer.review", AuditResult.DENIED, user=me, target_type="customer_request", target_id=request_id)
        raise ApiError.forbidden("FORBIDDEN_APPROVAL", "这条申请不归你审批。本次请求已被记录。")
    if r.status != CustomerRequestStatus.PENDING:
        raise ApiError.rule("REQUEST_DONE", "这条申请已经处理过了")
    return r


def approve_customer(db: Session, me: CurrentUser, request_id: uuid.UUID, final_name: str | None) -> None:
    r = _pending_in_scope(db, me, request_id)
    name = final_name.strip() if final_name and final_name.strip() else r.name
    if name not in customer_names(db, me):
        add = hooks.customer_dir("add")
        if add is not None:
            add(db, me, name)
        # 没接词表时不用另记：这条申请一通过，它的最终名称就在名单里了
    r.status = CustomerRequestStatus.APPROVED
    r.final_name = name
    r.reviewed_by_id = me.id
    r.reviewed_at = utcnow()
    # 改了名：申请人这段时间用旧名提交的文件，客户名跟着改过来
    if name != r.name:
        rename = hooks.customer_dir("rename")
        if rename is not None:
            rename(db, me, r.name, name, r.requested_by_id)
    old = r.name
    db.commit()
    write_audit("customer.approve", user=me, target_type="customer_request", target_id=request_id,
                detail={"Name": old, "finalName": name})


def reject_customer(db: Session, me: CurrentUser, request_id: uuid.UUID, reason: str | None) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise ApiError.rule("REJECT_REASON_REQUIRED", "驳回要写原因，申请人能看到")
    r = _pending_in_scope(db, me, request_id)
    r.status = CustomerRequestStatus.REJECTED
    r.review_note = reason[:500]
    r.reviewed_by_id = me.id
    r.reviewed_at = utcnow()
    name = r.name
    db.commit()
    write_audit("customer.reject", user=me, target_type="customer_request", target_id=request_id,
                detail={"Name": name, "reason": reason})


# ── 审批收件箱 ───────────────────────────────────────────

def files_in_scope(db: Session, me: CurrentUser, scope: ApprovalScope) -> list[dict[str, Any]]:
    """归我审的待审文件。客户名还在申请里（名单里还没有）的，提示「客户待确认」，先处理客户申请。"""
    fn = hooks.file_review("pending")
    if fn is None:
        return []
    rows = [r for r in fn(db, me) if scope.covers(_as_uuid(r.get("uploadedById")))]
    if not rows:
        return rows
    names = {r.get("customerName") for r in rows if r.get("customerName")}
    if not names:
        return rows
    pending = set(db.scalars(select(CustomerRequest.name).where(
        CustomerRequest.status == CustomerRequestStatus.PENDING, CustomerRequest.name.in_(names))).all())
    return [{**r, "reviewHint": f"客户「{r['customerName']}」待确认"} if r.get("customerName") in pending else r
            for r in rows]


def _as_uuid(v: Any) -> uuid.UUID | None:
    if v is None or isinstance(v, uuid.UUID):
        return v
    try:
        return uuid.UUID(str(v))
    except ValueError:
        return None


def approvals_summary(db: Session, me: CurrentUser) -> dict[str, Any]:
    scope = scope_of(db, me)
    if not scope.is_approver:
        return {"isApprover": False, "isHead": False, "files": 0, "customers": 0}
    return {"isApprover": True, "isAdmin": scope.all, "isHead": scope.is_head,
            "files": len(files_in_scope(db, me, scope)),
            "customers": len(pending_customer_requests(db, me, scope))}


def approvals_files(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    scope = scope_of(db, me)
    return files_in_scope(db, me, scope) if scope.is_approver else []


def _need_file_review(name: str):
    fn = hooks.file_review(name)
    if fn is None:
        raise ApiError.not_ready("文件审批还没接上（资料那块没装）")
    return fn


def approve_files(db: Session, me: CurrentUser, doc_ids: list[uuid.UUID]) -> int:
    return int(_need_file_review("approve")(db, me, doc_ids))


def reject_files(db: Session, me: CurrentUser, doc_ids: list[uuid.UUID], reason: str | None) -> int:
    return int(_need_file_review("reject")(db, me, doc_ids, reason))


def approvals_history(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """我处理过的：最近审过的文件和客户申请。"""
    fn = hooks.file_review("history")
    files = list(fn(db, me))[:50] if fn is not None else []
    customers = db.scalars(select(CustomerRequest).where(CustomerRequest.reviewed_by_id == me.id)
                           .order_by(CustomerRequest.reviewed_at.desc()).limit(50)).all()
    who = {c.requested_by_id for c in customers}
    names = dict(db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(who))).all()) if who else {}
    rows = files + [{"kind": "customer", "id": c.id, "title": c.final_name or c.name, "review": c.status,
                     "note": c.review_note, "at": c.reviewed_at, "by": names.get(c.requested_by_id)} for c in customers]
    rows.sort(key=lambda x: _sort_time(x.get("at")), reverse=True)
    return rows[:60]


def _sort_time(v: Any) -> str:
    if v is None:
        return ""
    return v.isoformat() if hasattr(v, "isoformat") else str(v)
