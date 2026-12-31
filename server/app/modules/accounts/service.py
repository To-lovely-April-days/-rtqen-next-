"""账号这块的业务：登录和会话、角色、用户管理。规则照搬老系统 AuthService.cs / UserAdminService.cs。"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.beijing import to_beijing
from app.core.config import settings
from app.core.db import new_id, utcnow
from app.core.deps import MSG_DISABLED, CurrentUser
from app.core.errors import ApiError
from app.core.security import hash_password, issue_jwt, verify_password
from app.modules.accounts import throttle
from app.modules.accounts.models import AppUser, AuditLog, Role, UserTerminal
from app.modules.accounts.permissions import (
    ALL_PERMISSIONS, RETIRED_PERMISSIONS, AuditResult, Classification, ConfigKeys, PermissionKeys, UserKind,
)
from app.modules.accounts.rules import avatar_path, drive_only_applies, drive_only_filter, password_problem

# ── 登录 ─────────────────────────────────────────────────

# 自己注册的那块（另一个模块）在这里登记：账号还没建时，看是不是一份在等审批或被驳回的注册。
# 函数收 (db, username, password)，口令对得上才返回 {"status": "Pending"|"Rejected", "approverName": ..., "note": ...}，否则 None。
_signup_lookup: Callable[[Session, str, str], dict[str, Any] | None] | None = None


def register_signup_lookup(fn: Callable[[Session, str, str], dict[str, Any] | None] | None) -> None:
    global _signup_lookup
    _signup_lookup = fn


def profile_of(db: Session, user: AppUser) -> dict[str, Any]:
    """登录返回和 /api/auth/me 用的同一份档案。只开资料夹时权限收得和会话守卫一样。"""
    role = user.role
    assert role is not None
    on = runtime_config.get_str(db, ConfigKeys.DRIVE_ONLY, "off") == "on"
    drive_only = drive_only_applies(on, role.code, user.kind)
    perms = _live_permissions(role.permissions)
    return {
        "id": user.id,
        "username": user.username,
        "displayName": user.display_name,
        "roleCode": role.code,
        "roleName": role.name,
        "companyId": user.company_id,
        "companyName": user.company.name if user.company else "-",
        "classifications": list(role.classifications or []),
        "permissions": drive_only_filter(perms) if drive_only else perms,
        "customerNo": user.customer_no,
        "driveOnly": drive_only,
        "mustChangePassword": user.must_change_password,
        "isHeadquarters": settings.is_headquarters,   # 网页据此不显示「从总部同步」这类只有分开装时才有的东西
        "avatar": avatar_path(user.id, user.avatar_url),
    }


def get_profile(db: Session, user_id: uuid.UUID) -> dict[str, Any] | None:
    user = db.get(AppUser, user_id)
    if user is None or user.role is None:
        return None
    return profile_of(db, user)


def _login_failed(code: str, message: str, signup: dict[str, Any] | None = None) -> ApiError:
    return ApiError(401, code, message, signup=signup)


def login(db: Session, username: str, password: str, terminal_id: str, terminal_name: str | None,
          ip: str | None, *, portal: bool = False) -> dict[str, Any]:
    """登录。所有登录的入口都走这里，输错口令的次数限制也在这里（见 throttle.py）。

    ``portal``：从客户门户来的。那里只给客户账号登录：员工、管理员的账号口令对了也按「不正确」回，
    不告诉对方猜中了；次数另外数（不然外面的人在门户上故意输错，就能把员工锁在自己的系统外面）。
    """
    who = f"portal:{username}" if portal else username
    wait = max(throttle.by_user.minutes_to_wait(who), throttle.by_ip.minutes_to_wait(ip) if ip else 0)
    if wait > 0:
        write_audit("auth.login", AuditResult.DENIED, username=username, detail={"reason": "TOO_MANY_ATTEMPTS"},
                    ip=ip, terminal_id=terminal_id)
        raise ApiError(429, "TOO_MANY_ATTEMPTS", f"口令输错的次数太多了，请 {wait} 分钟后再试")

    def wrong(reason: str = "BAD_CREDENTIALS") -> ApiError:
        throttle.by_user.fail(who)
        if ip:
            throttle.by_ip.fail(ip)
        deny(reason)
        return _login_failed("BAD_CREDENTIALS", "账号或口令不正确")

    user = db.scalar(select(AppUser).where(AppUser.username == username))

    def deny(reason: str, u: AppUser | None = user) -> None:
        write_audit("auth.login", AuditResult.DENIED, user_id=u.id if u else None, username=username,
                    company_id=u.company_id if u else None, detail={"reason": reason},
                    ip=ip, terminal_id=terminal_id)

    # 账号还没建：是不是自己提交的注册（口令对得上才说，免得别人拿账号名探状态）
    if user is None and _signup_lookup is not None and not portal:
        st = _signup_lookup(db, username, password)
        if st:
            rejected = st.get("status") == "Rejected"
            code = "SIGNUP_REJECTED" if rejected else "SIGNUP_PENDING"
            deny(code)
            raise _login_failed(
                code,
                f"注册没通过：{st.get('note')}" if rejected else f"注册还在等{st.get('approverName')}审批，通过后就能登录",
                signup=st)
    if user is None or not verify_password(password, user.password_hash):
        raise wrong()
    if portal and user.kind != UserKind.CUSTOMER:
        raise wrong("PORTAL_CUSTOMERS_ONLY")
    throttle.by_user.clear(who)
    if not user.is_active:
        deny("ACCOUNT_DISABLED")
        raise _login_failed("ACCOUNT_DISABLED", MSG_DISABLED)
    if user.role is None:
        deny("NO_ROLE")
        raise _login_failed("NO_ROLE", "账号尚未指派角色，暂无法使用。请联系系统管理员指派。")

    # 终端绑定：绑过终端的员工账号只许从绑定的终端登录；客户账号不绑终端
    hit: UserTerminal | None = None
    if user.kind == UserKind.EMPLOYEE:
        bound = db.scalars(select(UserTerminal).where(
            UserTerminal.user_id == user.id, UserTerminal.is_active.is_(True))).all()
        if bound:
            hit = next((t for t in bound if t.terminal_id == terminal_id), None)
            if hit is None:
                deny("TERMINAL_UNBOUND")
                raise _login_failed("TERMINAL_UNBOUND", "该终端未绑定到你的账号。要绑新终端请联系系统管理员。")

    # 一个账号只能一处在线：新登录顶掉旧会话，旧会话下一次请求收到 SESSION_SUPERSEDED
    superseded = user.active_session_id is not None and user.active_terminal_id != terminal_id
    session_id = new_id()
    now = utcnow()
    # 带条件的更新：管理员在「读账号 → 发令牌」这一小段里停用了账号或重置了口令，这里就写不进去，
    # 按登录失败处理，不能让旧口令的登录把刚作废的会话救活。
    written = db.execute(
        update(AppUser)
        .where(AppUser.id == user.id, AppUser.is_active.is_(True), AppUser.password_hash == user.password_hash)
        .values(active_session_id=session_id, active_terminal_id=terminal_id, last_login_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    if written == 0:
        db.rollback()
        deny("BAD_CREDENTIALS")
        raise _login_failed("BAD_CREDENTIALS", "账号状态刚发生变化，请重试或联系管理员")
    if hit is not None:
        hit.last_seen_at = now
        hit.last_ip = ip
    db.commit()
    db.refresh(user)

    lifetime = runtime_config.get_int(db, ConfigKeys.JWT_LIFETIME_MINUTES, settings.jwt_lifetime_minutes)
    token = issue_jwt(user.id, user.username, user.role.code, user.company_id, session_id, lifetime)
    profile = profile_of(db, user)
    db.rollback()  # 只读过，放掉连接上的事务再去写审计
    write_audit("auth.login", AuditResult.SUCCESS, user_id=user.id, username=user.username,
                company_id=user.company_id, detail={"supersededOther": superseded},
                ip=ip, terminal_id=terminal_id)
    return {"token": token, "profile": profile, "supersededOther": superseded}


def change_password(db: Session, me: CurrentUser, old_password: str | None, new_password: str | None) -> None:
    user = db.get(AppUser, me.id)
    if user is None:
        raise ApiError.rule("USER_NOT_FOUND", "账号不存在")
    # 不做自助改密；只有「必须先改口令」的（默认口令、被管理员重置过）在这里改一次
    if not user.must_change_password:
        raise ApiError.forbidden("PASSWORD_CHANGE_NOT_ALLOWED", "口令只能由系统管理员重置。")
    if not verify_password(old_password or "", user.password_hash):
        raise ApiError.rule("PASSWORD_WRONG", "原口令不对")
    problem = password_problem(new_password, old_password, user.username)
    if problem is not None:
        raise ApiError.rule("PASSWORD_WEAK", problem)
    user.password_hash = hash_password(new_password or "")
    user.must_change_password = False
    db.commit()
    write_audit("auth.change_password", user=me)


def logout(db: Session, me: CurrentUser) -> None:
    user = db.get(AppUser, me.id)
    if user is None:
        return
    user.active_session_id = None
    user.active_terminal_id = None
    db.commit()
    write_audit("auth.logout", user=me)


# ── 角色 ─────────────────────────────────────────────────

_ROLE_CODE = re.compile(r"[a-z][a-z0-9_]{1,31}")


def _live_permissions(keys: Any) -> list[str]:
    """去掉已经没有对应功能的权限键。"""
    return [p for p in keys or [] if p not in RETIRED_PERMISSIONS]


def role_row(r: Role) -> dict[str, Any]:
    return {"id": r.id, "code": r.code, "name": r.name, "classifications": list(r.classifications or []),
            "permissions": _live_permissions(r.permissions), "isSystem": r.is_system}


def list_roles(db: Session) -> list[dict[str, Any]]:
    return [role_row(r) for r in db.scalars(select(Role).order_by(Role.code)).all()]


def _validate_role(edit) -> None:  # noqa: ANN001
    if not (edit.name or "").strip():
        raise ApiError.rule("ROLE_NAME_REQUIRED", "角色名称不能为空")
    if not (edit.code or "").strip() or not _ROLE_CODE.fullmatch(edit.code):
        raise ApiError.rule("ROLE_CODE_INVALID", "角色代码用小写字母开头，只含小写字母、数字、下划线，2–32 位")
    unknown = [p for p in edit.permissions if p not in ALL_PERMISSIONS | RETIRED_PERMISSIONS]
    if unknown:
        raise ApiError.rule("ROLE_PERMISSION_UNKNOWN", f"未知的功能权限：{'、'.join(unknown)}")
    bad = [c for c in edit.classifications if c not in Classification.ALL]
    if bad:
        raise ApiError.rule("ROLE_CLASSIFICATION_UNKNOWN", f"未知的密级：{'、'.join(map(str, bad))}")


def _log_role(action: str, me: CurrentUser, role: Role) -> None:
    write_audit(action, user=me, target_type="role", target_id=role.id,
                detail={"Code": role.code, "Classifications": list(role.classifications),
                        "Permissions": list(role.permissions)})


def create_role(db: Session, me: CurrentUser, edit) -> uuid.UUID:  # noqa: ANN001
    _validate_role(edit)
    if db.scalar(select(Role.id).where(Role.code == edit.code)) is not None:
        raise ApiError.rule("ROLE_CODE_TAKEN", f"角色代码 {edit.code} 已存在")
    role = Role(id=new_id(), code=edit.code, name=edit.name,
                classifications=list(edit.classifications), permissions=_live_permissions(edit.permissions))
    db.add(role)
    db.commit()
    _log_role("role.create", me, role)
    return role.id


def update_role(db: Session, me: CurrentUser, role_id: uuid.UUID, edit) -> None:  # noqa: ANN001
    role = db.get(Role, role_id)
    if role is None:
        raise ApiError.rule("ROLE_NOT_FOUND", "角色不存在")
    if role.is_system and role.code != edit.code:
        raise ApiError.rule("SYSTEM_ROLE_CODE", "内置角色代码不可改（密级与权限映射可改，FR-7.2）")
    _validate_role(edit)
    if edit.code != role.code and db.scalar(select(Role.id).where(Role.code == edit.code)) is not None:
        raise ApiError.rule("ROLE_CODE_TAKEN", f"角色代码 {edit.code} 已存在")
    # 防止把自己锁在门外：去掉「用户与权限」后，必须还有别的在用账号能管用户
    key = PermissionKeys.USER_MANAGE
    if key in (role.permissions or []) and key not in edit.permissions:
        manager_roles = [r.id for r in db.scalars(select(Role)).all()
                         if r.id != role.id and key in (r.permissions or [])]
        others = bool(manager_roles) and db.scalar(
            select(AppUser.id).where(AppUser.is_active.is_(True), AppUser.role_id.in_(manager_roles)).limit(1)
        ) is not None
        if not others:
            raise ApiError.rule("ROLE_LAST_USER_MANAGER",
                                "去掉以后就没有人能管用户和权限了。先让别的角色也有「用户与权限」，再来去掉")
    role.code = edit.code
    role.name = edit.name
    role.classifications = list(edit.classifications)
    role.permissions = _live_permissions(edit.permissions)
    db.commit()
    _log_role("role.update", me, role)


# ── 用户管理 ─────────────────────────────────────────────

def user_row(u: AppUser) -> dict[str, Any]:
    return {
        "id": u.id, "username": u.username, "displayName": u.display_name, "employeeNo": u.employee_no,
        "department": u.department,
        "roleCode": u.role.code if u.role else None, "roleName": u.role.name if u.role else None,
        "companyName": u.company.name if u.company else "-",
        "kind": u.kind, "customerNo": u.customer_no, "isActive": u.is_active,
        "lastLoginAt": u.last_login_at, "createdAt": u.created_at, "departmentId": u.department_id,
        "avatar": avatar_path(u.id, u.avatar_url),
    }


def list_users(db: Session, include_inactive: bool) -> list[dict[str, Any]]:
    q = select(AppUser).order_by(AppUser.username)
    if not include_inactive:
        q = q.where(AppUser.is_active.is_(True))
    return [user_row(u) for u in db.scalars(q).all()]


def _get_user(db: Session, user_id: uuid.UUID) -> AppUser:
    user = db.get(AppUser, user_id)
    if user is None:
        raise ApiError.rule("USER_NOT_FOUND", "用户不存在")
    return user


def _log_user(action: str, me: CurrentUser, target: AppUser, detail: dict[str, Any] | None = None) -> None:
    write_audit(action, user=me, target_type="app_user", target_id=target.id, detail=detail)


def create_user(db: Session, me: CurrentUser, req) -> uuid.UUID:  # noqa: ANN001
    from app.modules.accounts.models import Company

    if req.kind not in UserKind.ALL:
        raise ApiError.rule("USER_KIND_INVALID", "账号类型只能是 Employee 或 Customer")
    if db.scalar(select(AppUser.id).where(AppUser.username == req.username)) is not None:
        raise ApiError.rule("USERNAME_TAKEN", f"账号 {req.username} 已存在")
    if req.kind == UserKind.CUSTOMER and not (req.customer_no or "").strip():
        raise ApiError.rule("CUSTOMER_NO_REQUIRED", "客户账号必须绑定客户编号（FR-7.4）")
    company_id = req.company_id or me.company_id
    if db.get(Company, company_id) is None:
        raise ApiError.rule("COMPANY_NOT_FOUND", "公司不存在")
    if req.role_id is not None and db.get(Role, req.role_id) is None:
        raise ApiError.rule("ROLE_NOT_FOUND", "角色不存在")
    user = AppUser(
        id=new_id(), username=req.username, display_name=req.display_name,
        password_hash=hash_password(req.initial_password), role_id=req.role_id, company_id=company_id,
        kind=req.kind, employee_no=req.employee_no, department=req.department,
        customer_no=req.customer_no, created_at=utcnow(),
    )
    db.add(user)
    db.commit()
    _log_user("user.create", me, user,
              {"Username": req.username, "RoleId": str(req.role_id) if req.role_id else None, "Kind": req.kind})
    return user.id


def assign_role(db: Session, me: CurrentUser, user_id: uuid.UUID, role_id: uuid.UUID) -> None:
    user = _get_user(db, user_id)
    role = db.get(Role, role_id)
    if role is None:
        raise ApiError.rule("ROLE_NOT_FOUND", "角色不存在")
    old = user.role_id
    user.role_id = role_id
    # 角色变了，能看的密级跟着变：旧会话马上作废，重新登录后按新角色算
    user.active_session_id = None
    db.commit()
    _log_user("user.assign_role", me, user,
              {"from": str(old) if old else None, "to": str(role_id), "roleCode": role.code})


def _deactivate(user: AppUser, now: datetime) -> None:
    user.is_active = False
    user.deactivated_at = now
    # 停用后马上失去全部访问权：清会话，手里的令牌下一次请求就是 401
    user.active_session_id = None
    user.active_terminal_id = None


def deactivate_user(db: Session, me: CurrentUser, user_id: uuid.UUID) -> None:
    user = _get_user(db, user_id)
    if user.id == me.id:
        raise ApiError.rule("SELF_DEACTIVATE", "不能停用自己的账号")
    _deactivate(user, utcnow())
    db.commit()
    _log_user("user.deactivate", me, user)


def deactivate_batch(db: Session, me: CurrentUser, user_ids: list[uuid.UUID]) -> int:
    if me.id in user_ids:
        raise ApiError.rule("SELF_DEACTIVATE", "批量停用名单里不能包含自己")
    if not user_ids:
        return 0
    users = db.scalars(select(AppUser).where(AppUser.id.in_(user_ids), AppUser.is_active.is_(True))).all()
    now = utcnow()
    for user in users:
        _deactivate(user, now)
    db.commit()
    for user in users:
        _log_user("user.deactivate", me, user, {"batch": True})
    return len(users)


def reactivate_user(db: Session, me: CurrentUser, user_id: uuid.UUID) -> None:
    user = _get_user(db, user_id)
    user.is_active = True
    user.deactivated_at = None
    db.commit()
    _log_user("user.reactivate", me, user)


def reset_password(db: Session, me: CurrentUser, user_id: uuid.UUID, new_password: str) -> None:
    if len(new_password or "") < 8:
        raise ApiError.rule("PASSWORD_TOO_SHORT", "口令至少 8 位")
    user = _get_user(db, user_id)
    user.password_hash = hash_password(new_password)
    # 重置要留痕：谁、什么时候
    user.password_reset_at = utcnow()
    user.password_reset_by = me.id
    user.active_session_id = None      # 旧会话作废
    user.must_change_password = True   # 重置的口令管理员知道，本人登录后先改掉
    db.commit()
    _log_user("user.reset_password", me, user)


def bind_terminal(db: Session, me: CurrentUser, user_id: uuid.UUID, terminal_id: str, name: str) -> None:
    user = _get_user(db, user_id)
    existing = db.scalar(select(UserTerminal).where(
        UserTerminal.user_id == user_id, UserTerminal.terminal_id == terminal_id))
    if existing is not None:
        existing.is_active = True
        existing.name = name
    else:
        db.add(UserTerminal(id=new_id(), user_id=user_id, terminal_id=terminal_id, name=name, bound_at=utcnow()))
    db.commit()
    _log_user("user.bind_terminal", me, user, {"terminalId": terminal_id, "name": name})


def unbind_terminal(db: Session, me: CurrentUser, binding_id: uuid.UUID) -> None:
    binding = db.get(UserTerminal, binding_id)
    if binding is None:
        raise ApiError.rule("BINDING_NOT_FOUND", "绑定不存在")
    binding.is_active = False
    db.commit()
    write_audit("user.unbind_terminal", user=me, target_type="app_user", target_id=binding.user_id,
                detail={"TerminalId": binding.terminal_id})


# ── 操作记录导出（离职回收用；个人中心的自助导出共用这两个函数）──

def audit_rows_of_user(db: Session, user_id: uuid.UUID, start: datetime | None, end: datetime | None,
                       limit: int = 50_000) -> list[AuditLog]:
    q = select(AuditLog).where(AuditLog.user_id == user_id)
    if start is not None:
        q = q.where(AuditLog.at >= start)
    if end is not None:
        q = q.where(AuditLog.at < end)
    return list(db.scalars(q.order_by(AuditLog.at.desc(), AuditLog.id.desc()).limit(limit)).all())


def detail_text(detail: Any) -> str | None:
    """操作记录的细节转成文字（和老接口一样是一段 JSON 文字）。"""
    if detail is None:
        return None
    return json.dumps(detail, ensure_ascii=False, separators=(", ", ": "), default=str)


def _csv_cell(v: str | None) -> str:
    if v is None:
        return ""
    # = + - @ 制表符 回车 开头的，表格软件会当公式执行；前面垫一个单引号让它只当文字
    if v and v[0] in "=+-@\t\r":
        v = "'" + v
    return '"' + v.replace('"', '""') + '"'


def audit_csv(rows: list[AuditLog]) -> bytes:
    """操作记录的 CSV（带 UTF-8 BOM），时间是北京时间。"""
    lines = ["id,at,username,action,target_type,target_id,result,ip,terminal_id,detail"]
    for r in rows:
        lines.append(",".join([
            str(r.id), f"{to_beijing(r.at):%Y-%m-%d %H:%M:%S}", _csv_cell(r.username), _csv_cell(r.action),
            _csv_cell(r.target_type), _csv_cell(r.target_id), r.result, _csv_cell(r.ip),
            _csv_cell(r.terminal_id), _csv_cell(detail_text(r.detail)),
        ]))
    return b"\xef\xbb\xbf" + ("\n".join(lines) + "\n").encode("utf-8")


def export_user_audit(db: Session, me: CurrentUser, user_id: uuid.UUID,
                      start: datetime | None, end: datetime | None) -> bytes:
    rows = audit_rows_of_user(db, user_id, start, end)
    data = audit_csv(rows)
    db.rollback()
    write_audit("user.export_audit", user=me, target_type="app_user", target_id=user_id,
                detail={"rows": len(rows), "from": start.isoformat() if start else None,
                        "to": end.isoformat() if end else None})
    return data
