"""当前是谁、有没有权限（老系统的 SessionGuardMiddleware + RequirePermission）。

用法::

    @router.get("/x")
    def x(me: CurrentUser = Depends(current_user)): ...

    @router.post("/y")
    def y(me: CurrentUser = Depends(require_permission("user.manage"))): ...

    router = APIRouter(dependencies=[Depends(require_permission("user.manage"))])  # 整组都要

每个请求都查库取这个人最新的状态和角色，所以停用、改角色、被顶下线都是下一个请求就生效。
匿名接口（登录、注册）不要挂这两个依赖：被顶下线的人带着失效的令牌也得能重新登录。
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import get_db
from app.core.errors import ApiError
from app.core.security import TokenError, decode_jwt

MSG_DISABLED = "账号已停用。如需恢复请联系系统管理员。"
MSG_SUPERSEDED = "你的账号已在其他终端登录，本处会话被终止。同一账号同一时刻只允许一处在线。"
MSG_FORBIDDEN = "你的角色没有这项功能的权限。本次请求已被记录。"

# 必须先改口令的人，改之前只放行这三个
_MUST_CHANGE_ALLOWED = ("/api/auth/me", "/api/auth/logout", "/api/auth/change-password")


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    username: str
    display_name: str
    role_code: str
    role_id: uuid.UUID
    company_id: uuid.UUID
    permissions: frozenset[str]            # 已经按「只开资料夹」收过
    classifications: frozenset[str]        # 可看的密级：Confidential / Internal / Public
    kind: str = "Employee"                 # Employee / Customer
    customer_no: str | None = None
    department_id: uuid.UUID | None = None
    department: str | None = None
    session_id: uuid.UUID | None = None    # 登录的会话号；后台自己发起的没有
    ip: str | None = None
    terminal_id: str | None = None
    drive_only: bool = False
    must_change_password: bool = False
    extra: dict = field(default_factory=dict, compare=False)

    def has(self, permission: str) -> bool:
        return permission in self.permissions

    def can_see(self, classification: str) -> bool:
        return classification in self.classifications

    @property
    def is_admin(self) -> bool:
        return self.role_code == "admin"

    @property
    def is_customer(self) -> bool:
        return self.kind == "Customer"


def _segments_start_with(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def must_change_allowed(path: str) -> bool:
    return any(_segments_start_with(path, p) for p in _MUST_CHANGE_ALLOWED)


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def build_current_user(
    db: Session,
    user_id: uuid.UUID,
    *,
    session_id: uuid.UUID | None = None,
    check_session: bool = True,
    path: str | None = None,
    ip: str | None = None,
    terminal_id: str | None = None,
) -> CurrentUser:
    """查库核对这个人现在的状态，过了就给 CurrentUser；不过抛 ApiError（401 / 403）。

    ``check_session=False`` 给后台自己发起的工具令牌用：不比网页会话号，其余（停用、没角色、先改口令）照查。
    ``path`` 传了才查「必须先改口令」的放行名单；不传（工具）一律拦。
    """
    from app.modules.accounts.models import AppUser
    from app.modules.accounts.permissions import ConfigKeys
    from app.modules.accounts.rules import drive_only_applies, drive_only_filter

    user = db.get(AppUser, user_id)
    if user is None or not user.is_active:
        raise ApiError(401, "ACCOUNT_DISABLED", MSG_DISABLED)
    if check_session and user.active_session_id != session_id:
        raise ApiError(401, "SESSION_SUPERSEDED", MSG_SUPERSEDED)
    role = user.role
    if role is None:
        raise ApiError(401, "SESSION_EXPIRED", "账号尚未指派角色")
    if user.must_change_password and not (path is not None and must_change_allowed(path)):
        raise ApiError(403, "PASSWORD_CHANGE_REQUIRED", "请先改掉默认口令")

    on = runtime_config.get_str(db, ConfigKeys.DRIVE_ONLY, "off") == "on"
    drive_only = drive_only_applies(on, role.code, user.kind)
    perms = list(role.permissions or [])
    if drive_only:
        perms = drive_only_filter(perms)
    return CurrentUser(
        id=user.id, username=user.username, display_name=user.display_name,
        role_code=role.code, role_id=role.id, company_id=user.company_id,
        permissions=frozenset(perms), classifications=frozenset(role.classifications or []),
        kind=user.kind, customer_no=user.customer_no,
        department_id=user.department_id, department=user.department,
        session_id=session_id, ip=ip, terminal_id=terminal_id,
        drive_only=drive_only, must_change_password=user.must_change_password,
    )


def bearer_token(request: Request) -> str | None:
    header = request.headers.get("Authorization") or ""
    if header[:7].lower() == "bearer ":
        return header[7:].strip() or None
    return None


def current_user(request: Request, db: Session = Depends(get_db)) -> CurrentUser:
    """FastAPI 依赖：从 ``Authorization: Bearer <token>`` 认人。"""
    cached = getattr(request.state, "current_user", None)
    if cached is not None:
        return cached
    token = bearer_token(request)
    if not token:
        raise ApiError(401, "UNAUTHENTICATED", "请先登录")
    try:
        claims = decode_jwt(token)
        user_id = uuid.UUID(str(claims.get("sub")))
        session_id = uuid.UUID(str(claims.get("sid")))
    except (TokenError, ValueError):
        raise ApiError(401, "SESSION_EXPIRED", "令牌无效") from None
    me = build_current_user(
        db, user_id, session_id=session_id, path=request.url.path,
        ip=client_ip(request), terminal_id=request.headers.get("X-Terminal-Id"),
    )
    # 认完人就把连接还回去（到这里只读过）：后面可能要排队等线程、等模型几十秒，捏着连接会把连接池占满。
    # 用 commit 不用 rollback，是因为 rollback 会让已经读出来的东西作废、下次用又要重查
    db.commit()
    request.state.current_user = me
    return me


def deny(me: CurrentUser, permission: str, path: str | None = None, method: str | None = None) -> ApiError:
    """记一条越权记录，返回要抛的 403。工具里查权限不过也用它：``raise deny(me, "price.view")``。"""
    write_audit("authz.denied", "Denied", user=me,
                detail={"permission": permission, "path": path, "method": method})
    return ApiError(403, "FORBIDDEN", MSG_FORBIDDEN)


def require_permission(permission: str) -> Callable[..., CurrentUser]:
    """要有这项功能权限；没有 → 403 FORBIDDEN，并记一条 authz.denied。"""

    def _dep(request: Request, me: CurrentUser = Depends(current_user)) -> CurrentUser:
        if permission not in me.permissions:
            raise deny(me, permission, request.url.path, request.method)
        return me

    _dep.__name__ = f"require_{permission.replace('.', '_')}"
    return _dep


def require_any_permission(*permissions: str) -> Callable[..., CurrentUser]:
    """这几项里有一项就行。"""

    def _dep(request: Request, me: CurrentUser = Depends(current_user)) -> CurrentUser:
        if not any(p in me.permissions for p in permissions):
            raise deny(me, " | ".join(permissions), request.url.path, request.method)
        return me

    return _dep
