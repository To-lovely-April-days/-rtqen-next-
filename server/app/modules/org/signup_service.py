"""员工自己注册 + 职位表。照搬老系统 SignupService.cs。审批通过才建账号；每一步写操作记录。"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.security import hash_password, verify_password
from app.modules.accounts.models import AppUser, Department, Position, Role
from app.modules.accounts.permissions import AuditResult, ConfigKeys, PermissionKeys, RoleCodes, UserKind
from app.modules.org import rules, tree
from app.modules.org.models import Signup, SignupStatus
from app.modules.org.service import EMPTY_ID, nodes_of

MAX_PENDING = 300   # 防有人刷注册


def _approver_name(db: Session, nodes: list[tree.Node], is_manager: bool, dept_id: uuid.UUID) -> str:
    dept = rules.approver_for(nodes, is_manager, dept_id)
    if dept is None or dept.head_user_id is None:
        return "系统管理员"
    name = db.scalar(select(AppUser.display_name).where(AppUser.id == dept.head_user_id))
    return "系统管理员" if name is None else f"{dept.name}主管 {name}"


def options(db: Session) -> dict[str, bool]:
    """登录页要的两个开关：能不能自己注册、是不是只开资料夹。"""
    return {"signup": runtime_config.get_str(db, ConfigKeys.SELF_SIGNUP, "off") == "on",
            "driveOnly": runtime_config.get_str(db, ConfigKeys.DRIVE_ONLY, "off") == "on"}


def pick_list(db: Session) -> list[dict[str, Any]]:
    """注册页的职位下拉：在用的职位，带部门和「交给谁审」。没开自己注册时是空的。"""
    if not options(db)["signup"]:
        return []
    rows = db.execute(
        select(Position, Department).join(Department, Position.department_id == Department.id)
        .where(Position.is_active.is_(True))
        .order_by(Department.sort_order, Department.name, Position.sort_order, Position.name)).all()
    nodes_by: dict[uuid.UUID, list[tree.Node]] = {}
    out = []
    for p, d in rows:
        if p.company_id not in nodes_by:
            nodes_by[p.company_id] = nodes_of(db, p.company_id)
        out.append({"id": p.id, "name": p.name, "departmentId": d.id, "departmentName": d.name,
                    "isManager": p.is_manager,
                    "approverName": _approver_name(db, nodes_by[p.company_id], p.is_manager, d.id)})
    return out


def _state(db: Session, s: Signup) -> dict[str, Any]:
    pos = db.get(Position, s.position_id)
    dept = db.get(Department, pos.department_id) if pos is not None else None
    approver = ("系统管理员" if pos is None
                else _approver_name(db, nodes_of(db, pos.company_id), pos.is_manager, pos.department_id))
    return {"status": s.status, "displayName": s.display_name, "username": s.username,
            "positionName": pos.name if pos else "（职位已删）", "departmentName": dept.name if dept else "",
            "approverName": approver, "note": s.note}


def submit(db: Session, display_name: str | None, username: str | None, password: str | None,
           employee_no: str | None, position_id: uuid.UUID | None, ip: str | None) -> dict[str, Any]:
    if not options(db)["signup"]:
        raise ApiError.forbidden("SIGNUP_OFF", "现在不开放自己注册，请找系统管理员开账号。")
    problem = rules.signup_problem(display_name, username, password, employee_no)
    if problem is not None:
        raise ApiError.rule("SIGNUP_INVALID", problem)
    pos = db.scalar(select(Position).where(Position.id == position_id, Position.is_active.is_(True)))
    if pos is None:
        raise ApiError.rule("POSITION_NOT_FOUND", "这个职位不能选了，刷新页面重新选")
    username = (username or "").strip()
    lower = username.lower()
    if db.scalar(select(AppUser.id).where(func.lower(AppUser.username) == lower).limit(1)) is not None:
        raise ApiError.rule("USERNAME_TAKEN", "这个账号名已经有人用了，换一个")

    # 被驳回的可以用同一个账号名改了重新提交；还在等审批的不能重复提交
    existing = list(db.scalars(select(Signup).where(
        func.lower(Signup.username) == lower, Signup.status != SignupStatus.APPROVED)).all())
    if any(s.status == SignupStatus.PENDING for s in existing):
        raise ApiError.rule("SIGNUP_PENDING", "这个账号名已经提交过注册，正在等审批")
    pending = db.scalar(select(func.count()).select_from(Signup).where(Signup.status == SignupStatus.PENDING)) or 0
    if pending >= MAX_PENDING:
        raise ApiError.rule("SIGNUP_BUSY", "等审批的注册太多了，请先找主管处理，稍后再提交")

    if existing:
        s = existing[0]
    else:
        s = Signup(id=new_id(), username=username, display_name="", password_hash="",
                   company_id=pos.company_id, position_id=pos.id)
        db.add(s)
    s.company_id = pos.company_id
    s.username = username
    s.display_name = (display_name or "").strip()
    s.employee_no = employee_no.strip() if employee_no and employee_no.strip() else None
    s.password_hash = hash_password(password or "")
    s.position_id = pos.id
    s.status = SignupStatus.PENDING
    s.note = None
    s.submitted_at = utcnow()
    s.reviewed_by_id = None
    s.reviewed_at = None
    db.commit()
    write_audit("signup.submit", username=username, company_id=pos.company_id, target_type="signup", target_id=s.id,
                detail={"position": pos.name, "resubmit": bool(existing)}, ip=ip)
    return _state(db, s)


def state_for_login(db: Session, username: str, password: str) -> dict[str, Any] | None:
    """登录时账号还没建：是不是一份在等审批或被驳回的注册。口令对得上才说，免得别人拿账号名探状态。"""
    s = db.scalar(select(Signup).where(Signup.username == username, Signup.status != SignupStatus.APPROVED)
                  .order_by(Signup.submitted_at.desc()).limit(1))
    if s is None or not verify_password(password, s.password_hash):
        return None
    return _state(db, s)


# ── 审批 ─────────────────────────────────────────────────

def _is_admin(me: CurrentUser) -> bool:
    return me.has(PermissionKeys.USER_MANAGE)


def _reviewable(db: Session, me: CurrentUser, everything: bool) -> list[tuple[Signup, Position | None, bool]]:
    """归我审的、还在等的注册：(注册, 职位, 是不是该系统管理员审的)。"""
    nodes = nodes_of(db, me.company_id)
    items = db.scalars(select(Signup).where(Signup.company_id == me.company_id, Signup.status == SignupStatus.PENDING)
                       .order_by(Signup.submitted_at)).all()
    pos_ids = {s.position_id for s in items}
    positions = {p.id: p for p in db.scalars(select(Position).where(Position.id.in_(pos_ids))).all()} if pos_ids else {}
    admin = _is_admin(me)
    out = []
    for s in items:
        p = positions.get(s.position_id)
        for_admin = p is None or rules.approver_for(nodes, p.is_manager, p.department_id) is None
        head = p is not None and rules.head_can_review(nodes, me.id, p.is_manager, p.department_id)
        if head or (admin and (everything or for_admin)):
            out.append((s, p, for_admin))
    return out


def pending(db: Session, me: CurrentUser, everything: bool = False) -> list[dict[str, Any]]:
    rows = _reviewable(db, me, everything)
    dept_ids = {p.department_id for _, p, _ in rows if p is not None}
    depts = {d.id: d for d in db.scalars(select(Department).where(Department.id.in_(dept_ids))).all()} if dept_ids else {}
    role_ids = {p.role_id for _, p, _ in rows if p is not None}
    roles = dict(db.execute(select(Role.id, Role.name).where(Role.id.in_(role_ids))).all()) if role_ids else {}
    head_ids = {d.head_user_id for d in depts.values() if d.head_user_id is not None}
    heads = dict(db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(head_ids))).all()) if head_ids else {}
    out = []
    for s, p, for_admin in rows:
        d = depts.get(p.department_id) if p is not None else None
        out.append({
            "id": s.id, "displayName": s.display_name, "username": s.username, "employeeNo": s.employee_no,
            "positionId": s.position_id, "positionName": p.name if p else "（职位已删）",
            "isManager": p.is_manager if p else False,
            "departmentId": d.id if d else EMPTY_ID, "departmentName": d.name if d else "",
            "roleName": (roles.get(p.role_id) or "") if p else "",
            "currentHeadName": heads.get(d.head_user_id) if d is not None and d.head_user_id is not None else None,
            "forAdmin": for_admin, "submittedAt": s.submitted_at,
        })
    return out


def _pick(db: Session, me: CurrentUser, signup_id: uuid.UUID) -> tuple[Signup, Position | None]:
    """归我审、还在等的那份；不归我（或已处理）的拒绝并留痕。"""
    for s, p, _ in _reviewable(db, me, True):
        if s.id == signup_id:
            return s, p
    db.rollback()
    write_audit("signup.review", AuditResult.DENIED, user=me, target_type="signup", target_id=signup_id)
    raise ApiError.forbidden("FORBIDDEN_SIGNUP", "这份注册不归你审，或者已经有人处理了。")


def approve(db: Session, me: CurrentUser, signup_id: uuid.UUID, set_head: bool) -> None:
    s, p = _pick(db, me, signup_id)
    if p is None:
        raise ApiError.rule("POSITION_NOT_FOUND", "他选的职位已经删了，只能驳回让他重新选")
    if db.scalar(select(AppUser.id).where(func.lower(AppUser.username) == s.username.lower()).limit(1)) is not None:
        raise ApiError.rule("USERNAME_TAKEN", f"账号名「{s.username}」已经被别的账号占了，只能驳回让他换一个")
    dept = db.get(Department, p.department_id)
    if dept is None:
        raise ApiError.rule("DEPT_NOT_FOUND", "他选的职位所在的部门已经删了，只能驳回让他重新选")
    now = utcnow()
    user = AppUser(
        id=new_id(), username=s.username, display_name=s.display_name, employee_no=s.employee_no,
        password_hash=s.password_hash, kind=UserKind.EMPLOYEE, role_id=p.role_id, company_id=p.company_id,
        department_id=p.department_id, department=dept.name, position_id=p.id, is_active=True, created_at=now,
    )
    db.add(user)
    # 管理岗：系统管理员通过时可以顺带设为部门主管
    made_head = bool(set_head and p.is_manager and _is_admin(me))
    if made_head:
        dept.head_user_id = user.id
    s.status = SignupStatus.APPROVED
    s.reviewed_by_id = me.id
    s.reviewed_at = now
    s.user_id = user.id
    detail = {"Username": s.username, "position": p.name, "dept": dept.name, "madeHead": made_head}
    db.commit()
    write_audit("signup.approve", user=me, target_type="user", target_id=user.id, detail=detail)


def reject(db: Session, me: CurrentUser, signup_id: uuid.UUID, reason: str | None) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise ApiError.rule("REJECT_REASON_REQUIRED", "驳回要写原因，他登录时能看到")
    s, _ = _pick(db, me, signup_id)   # 职位删了的也能驳回
    s.status = SignupStatus.REJECTED
    s.note = reason[:300]
    s.reviewed_by_id = me.id
    s.reviewed_at = utcnow()
    username = s.username
    db.commit()
    write_audit("signup.reject", user=me, target_type="signup", target_id=signup_id,
                detail={"Username": username, "reason": reason})


# ── 职位表（系统管理员维护）─────────────────────────────

_BIG = 2**31 - 1


def positions(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    rows = db.scalars(select(Position).where(Position.company_id == me.company_id)).all()
    depts = {d.id: d for d in db.scalars(select(Department).where(Department.company_id == me.company_id)).all()}
    roles = dict(db.execute(select(Role.id, Role.name)).all())
    members = dict(db.execute(select(AppUser.position_id, func.count()).where(
        AppUser.position_id.is_not(None), AppUser.is_active.is_(True)).group_by(AppUser.position_id)).all())
    waiting = dict(db.execute(select(Signup.position_id, func.count()).where(
        Signup.status == SignupStatus.PENDING).group_by(Signup.position_id)).all())

    def key(p: Position):
        d = depts.get(p.department_id)
        return (d.sort_order if d else _BIG, d is not None, d.name if d else "", p.sort_order, p.name)

    return [{
        "id": p.id, "name": p.name, "departmentId": p.department_id,
        "departmentName": depts[p.department_id].name if p.department_id in depts else "（部门已删）",
        "isManager": p.is_manager, "roleId": p.role_id, "roleName": roles.get(p.role_id) or "（角色已删）",
        "isActive": p.is_active, "sortOrder": p.sort_order,
        "members": members.get(p.id, 0), "pending": waiting.get(p.id, 0),
    } for p in sorted(rows, key=key)]


def save_position(db: Session, me: CurrentUser, position_id: uuid.UUID | None, edit) -> dict[str, Any]:  # noqa: ANN001
    name = (edit.name or "").strip()
    if not name or len(name) > 30:
        raise ApiError.rule("POSITION_NAME", "职位名称要填，最多 30 个字")
    if db.scalar(select(Department.id).where(Department.id == edit.department_id,
                                             Department.company_id == me.company_id)) is None:
        raise ApiError.rule("DEPT_NOT_FOUND", "部门不存在")
    role = db.get(Role, edit.role_id) if edit.role_id is not None else None
    if role is None:
        raise ApiError.rule("ROLE_NOT_FOUND", "角色不存在")
    if role.code in (RoleCodes.ADMIN, RoleCodes.CUSTOMER, RoleCodes.HQ_REVIEWER):
        raise ApiError.rule("ROLE_NOT_ALLOWED", f"「{role.name}」不能给自己注册的账号，换一个角色")
    q = select(Position.id).where(Position.company_id == me.company_id, Position.department_id == edit.department_id,
                                  func.lower(Position.name) == name.lower())
    if position_id is not None:
        q = q.where(Position.id != position_id)
    if db.scalar(q.limit(1)) is not None:
        raise ApiError.rule("POSITION_NAME_TAKEN", f"这个部门已经有「{name}」了")
    if position_id is None:
        p = Position(id=new_id(), company_id=me.company_id, name=name, department_id=edit.department_id,
                     role_id=edit.role_id, created_at=utcnow())
        db.add(p)
    else:
        p = db.scalar(select(Position).where(Position.id == position_id, Position.company_id == me.company_id))
        if p is None:
            raise ApiError.rule("POSITION_NOT_FOUND", "职位不存在")
    p.name = name
    p.department_id = edit.department_id
    p.is_manager = edit.is_manager
    p.role_id = edit.role_id
    p.is_active = edit.is_active
    p.sort_order = edit.sort_order
    db.commit()
    write_audit("position.create" if position_id is None else "position.update", user=me,
                target_type="position", target_id=p.id,
                detail={"name": name, "IsManager": edit.is_manager, "role": role.name, "IsActive": edit.is_active})
    return next(x for x in positions(db, me) if x["id"] == p.id)


def delete_position(db: Session, me: CurrentUser, position_id: uuid.UUID) -> None:
    p = db.scalar(select(Position).where(Position.id == position_id, Position.company_id == me.company_id))
    if p is None:
        raise ApiError.rule("POSITION_NOT_FOUND", "职位不存在")
    n = (db.scalar(select(func.count()).select_from(AppUser).where(AppUser.position_id == position_id)) or 0) + \
        (db.scalar(select(func.count()).select_from(Signup).where(
            Signup.position_id == position_id, Signup.status == SignupStatus.PENDING)) or 0)
    if n > 0:
        raise ApiError.rule("POSITION_IN_USE", f"还有 {n} 个账号或注册用着这个职位，不能删；不想再让人选就停用")
    name = p.name
    db.delete(p)
    db.commit()
    write_audit("position.delete", user=me, target_type="position", target_id=position_id, detail={"Name": name})
