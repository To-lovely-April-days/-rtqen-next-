"""账号这块的接口：/api/auth（登录、退出、我是谁、改口令）、/api/roles、/api/users。

地址、字段、报错的代号都和老后端一样（AuthController / RolesController / UsersController）。
自己注册（/api/auth/options、positions、signup）、部门、职位不在这里，归组织那块。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, client_ip, current_user, require_permission
from app.core.errors import ApiError
from app.modules.accounts import service
from app.modules.accounts.permissions import PermissionKeys
from app.modules.accounts.schemas import (
    AssignRoleBody, BindTerminalBody, ChangePasswordBody, CreateUserBody, DeactivateBatchBody,
    LoginBody, ResetPasswordBody, RoleEdit,
)

# ── /api/auth ────────────────────────────────────────────

ENTRY_HEADER = "X-Rtqen-Entry"

auth_router = APIRouter(prefix="/api/auth", tags=["auth"])


@auth_router.post("/login")
def login(body: LoginBody, request: Request, db: Session = Depends(get_db)):
    """匿名接口：被顶下线的人带着失效的令牌也能重新登录。失败是 401，带原因代号。"""
    terminal_id = body.terminal_id or request.headers.get("X-Terminal-Id") or "unknown"
    # 客户门户的 nginx 会带上这个头（写死的，来访的人改不了）；别处自己带上它只会让自己登不了员工账号
    portal = (request.headers.get(ENTRY_HEADER) or "").strip().lower() == "portal"
    return service.login(db, body.username, body.password, terminal_id, body.terminal_name, client_ip(request),
                         portal=portal)


@auth_router.post("/change-password")
def change_password(body: ChangePasswordBody, me: CurrentUser = Depends(current_user),
                    db: Session = Depends(get_db)):
    """登录后必须先改口令时用（默认口令、被管理员重置过的）。改完返回新的档案。"""
    service.change_password(db, me, body.old_password, body.new_password)
    return service.get_profile(db, me.id)


@auth_router.post("/logout", status_code=204)
def logout(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    service.logout(db, me)
    return Response(status_code=204)


@auth_router.get("/me")
def me_profile(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """当前身份与权限；和登录返回的 profile 一个样，网页刷新后凭令牌恢复工作台用。"""
    profile = service.get_profile(db, me.id)
    if profile is None:
        raise ApiError.unauthorized("SESSION_EXPIRED", "会话已失效，请重新登录")
    return profile


# ── /api/roles ───────────────────────────────────────────

_manage = require_permission(PermissionKeys.USER_MANAGE)

roles_router = APIRouter(prefix="/api/roles", tags=["roles"])


@roles_router.get("")
def list_roles(_: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.list_roles(db)


@roles_router.post("")
def create_role(edit: RoleEdit, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return {"id": service.create_role(db, me, edit)}


@roles_router.put("/{role_id}", status_code=204)
def update_role(role_id: uuid.UUID, edit: RoleEdit, me: CurrentUser = Depends(_manage),
                db: Session = Depends(get_db)) -> Response:
    service.update_role(db, me, role_id, edit)
    return Response(status_code=204)


# ── /api/users ───────────────────────────────────────────

users_router = APIRouter(prefix="/api/users", tags=["users"])


@users_router.get("")
def list_users(include_inactive: bool = Query(True, alias="includeInactive"),
               _: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.list_users(db, include_inactive)


@users_router.post("")
def create_user(body: CreateUserBody, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return {"id": service.create_user(db, me, body)}


@users_router.post("/deactivate-batch")
def deactivate_batch(body: DeactivateBatchBody, me: CurrentUser = Depends(_manage),
                     db: Session = Depends(get_db)):
    """按人员批量停用（离职回收的前半步），逐人记操作记录。"""
    return {"deactivated": service.deactivate_batch(db, me, body.user_ids)}


@users_router.delete("/terminals/{binding_id}", status_code=204)
def unbind_terminal(binding_id: uuid.UUID, me: CurrentUser = Depends(_manage),
                    db: Session = Depends(get_db)) -> Response:
    service.unbind_terminal(db, me, binding_id)
    return Response(status_code=204)


@users_router.post("/{user_id}/role", status_code=204)
def assign_role(user_id: uuid.UUID, body: AssignRoleBody, me: CurrentUser = Depends(_manage),
                db: Session = Depends(get_db)) -> Response:
    service.assign_role(db, me, user_id, body.role_id)
    return Response(status_code=204)


@users_router.post("/{user_id}/deactivate", status_code=204)
def deactivate(user_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> Response:
    service.deactivate_user(db, me, user_id)
    return Response(status_code=204)


@users_router.post("/{user_id}/reactivate", status_code=204)
def reactivate(user_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> Response:
    service.reactivate_user(db, me, user_id)
    return Response(status_code=204)


@users_router.post("/{user_id}/reset-password", status_code=204)
def reset_password(user_id: uuid.UUID, body: ResetPasswordBody, me: CurrentUser = Depends(_manage),
                   db: Session = Depends(get_db)) -> Response:
    """重置口令：系统没有自助改密，这是唯一能把口令换掉的入口。"""
    service.reset_password(db, me, user_id, body.new_password)
    return Response(status_code=204)


@users_router.get("/{user_id}/audit-export")
def export_audit(user_id: uuid.UUID,
                 start: datetime | None = Query(None, alias="from"),
                 end: datetime | None = Query(None, alias="to"),
                 me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> Response:
    """导出这个人的操作记录（离职回收），CSV。"""
    data = service.export_user_audit(db, me, user_id, start, end)
    return Response(content=data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="audit-{user_id.hex}.csv"'})


@users_router.post("/{user_id}/terminals", status_code=204)
def bind_terminal(user_id: uuid.UUID, body: BindTerminalBody, me: CurrentUser = Depends(_manage),
                  db: Session = Depends(get_db)) -> Response:
    service.bind_terminal(db, me, user_id, body.terminal_id, body.name)
    return Response(status_code=204)


routers = [auth_router, roles_router, users_router]
