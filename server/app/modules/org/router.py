"""组织这块的接口。地址、字段、报错的代号都和老后端一样：

- /api/auth/options、/positions、/signup   登录页和注册页（不用登录）
- /api/departments                          组织架构树、整批导入、钉钉同步（要「用户与权限」）
- /api/approvals                            审批收件箱（能不能审、能审谁由组织架构定）
- /api/signups                              注册审批
- /api/positions                            职位表（要「用户与权限」）
- /api/profile                              个人中心
- /api/avatars/{编号}                       头像图片（不用登录）
- /api/audit                                操作记录查询（要「审计查询」）
- /api/config                               系统设置（要「系统设置」）
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db, utcnow
from app.core.deps import CurrentUser, client_ip, current_user, require_permission
from app.core.errors import ApiError
from app.modules.accounts import service as accounts
from app.modules.accounts.models import AppUser, AuditLog, UserTerminal
from app.modules.accounts.permissions import PermissionKeys
from app.modules.org import (
    avatar_service, config_service, dingtalk, export_file, import_service, service, signup_service,
)
from app.modules.org import seed as org_seed
from app.modules.org.schemas import (
    AddCustomerBody, ApproveCustomerBody, ApproveSignupBody, ConfigSetBody, DeptCreateBody, DeptUpdateBody,
    FilesBody, HeadBody, ImportBody, MemberBody, PositionEdit, RejectBody, RejectFilesBody, SignupBody, SyncBody,
)

# 引入这个文件时顺手接上两件事：登录时认「自己注册的」；老系统的默认运行参数（seed.py 每次启动再接一遍）
org_seed.wire()

_manage = require_permission(PermissionKeys.USER_MANAGE)

# ── 登录页、注册页（不用登录；被顶下线的人带着失效的令牌也要能打开）────────

signup_router = APIRouter(prefix="/api/auth", tags=["signup"])


@signup_router.get("/options")
def auth_options(db: Session = Depends(get_db)):
    """登录页要的开关：能不能自己注册、是不是只开资料夹。"""
    return signup_service.options(db)


@signup_router.get("/positions")
def auth_positions(db: Session = Depends(get_db)):
    """注册页的职位下拉。没开自己注册时是空的。"""
    return signup_service.pick_list(db)


@signup_router.post("/signup")
def auth_signup(body: SignupBody, request: Request, db: Session = Depends(get_db)):
    """提交注册：审批通过才建账号。"""
    return signup_service.submit(db, body.display_name, body.username, body.password, body.employee_no,
                                 body.position_id, client_ip(request))


# ── 组织架构树 ───────────────────────────────────────────

dept_router = APIRouter(prefix="/api/departments", tags=["departments"])


@dept_router.get("")
def dept_tree(me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.tree_rows(db, me)


def _import_data(body: ImportBody) -> import_service.ImportData:
    return import_service.ImportData(
        company=body.data.company,
        departments=[import_service.ImportDept(d.key, d.name, d.parent_key, d.head_key) for d in body.data.departments],
        users=[import_service.ImportUser(u.key, u.username, u.display_name, u.dept_key, u.dept_keys, u.title, u.avatar)
               for u in body.data.users],
    )


@dept_router.post("/import")
def dept_import(body: ImportBody, dry_run: bool = Query(False, alias="dryRun"),
                me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    """整批导入组织架构（deploy/org-import/import_org.py 调）：部门树、主管、账号（默认口令，登录后必须先改）。
    dryRun=true 只算不存。"""
    return import_service.run_import(db, me, _import_data(body), body.password, dry_run)


@dept_router.post("/import-file")
async def dept_import_file(file: UploadFile = File(...), password: str = Form(""),
                           dry_run: bool = Query(False, alias="dryRun"),
                           me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    """直接交钉钉导出的「组织架构全览.html」：后端转成名单再导入。多回一份 accounts（姓名、账号名、部门、职位、备注）给人核对。"""
    raw = await file.read(20 * 1024 * 1024 + 1)
    if len(raw) > 20 * 1024 * 1024:
        raise ApiError(413, "TOO_LARGE", "导出文件太大了（最多 20 MB）")
    try:
        html = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ApiError.rule("ORG_FILE_INVALID", "导出文件不是 UTF-8 编码的网页，请用钉钉原样导出的那份") from None
    data, rows = export_file.convert(html)
    report = import_service.run_import(db, me, data, password, dry_run)
    return {**report, "accounts": rows}


@dept_router.post("/sync-dingtalk")
def dept_sync_dingtalk(body: SyncBody, dry_run: bool = Query(False, alias="dryRun"),
                       me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    """和钉钉同步组织架构（deploy/org-import/sync_dingtalk.py 调）：后端直接调钉钉接口拉部门和人。
    binds：重名分不清时人工指定「账号名 → 钉钉人员编号」。dryRun=true 只算不存。"""
    return dingtalk.sync(db, me, body.password, body.binds, dry_run)


@dept_router.post("")
def dept_create(body: DeptCreateBody, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return service.create_dept(db, me, body.name, body.parent_id)


@dept_router.put("/members/{user_id}", status_code=204)
def dept_set_member(user_id: uuid.UUID, body: MemberBody, me: CurrentUser = Depends(_manage),
                    db: Session = Depends(get_db)) -> Response:
    service.set_user_department(db, me, user_id, body.department_id)
    return Response(status_code=204)


@dept_router.put("/{dept_id}", status_code=204)
def dept_update(dept_id: uuid.UUID, body: DeptUpdateBody, me: CurrentUser = Depends(_manage),
                db: Session = Depends(get_db)) -> Response:
    service.update_dept(db, me, dept_id, body.name, body.parent_id, body.move_parent)
    return Response(status_code=204)


@dept_router.put("/{dept_id}/head", status_code=204)
def dept_set_head(dept_id: uuid.UUID, body: HeadBody, me: CurrentUser = Depends(_manage),
                  db: Session = Depends(get_db)) -> Response:
    service.set_head(db, me, dept_id, body.user_id)
    return Response(status_code=204)


@dept_router.delete("/{dept_id}", status_code=204)
def dept_delete(dept_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> Response:
    service.delete_dept(db, me, dept_id)
    return Response(status_code=204)


# ── 审批收件箱（不挂固定权限：归不归你审由组织架构定）────────

approvals_router = APIRouter(prefix="/api/approvals", tags=["approvals"])


@approvals_router.get("/summary")
def approvals_summary(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.approvals_summary(db, me)


@approvals_router.get("/files")
def approvals_files(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.approvals_files(db, me)


@approvals_router.post("/files/approve")
def approvals_files_approve(body: FilesBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return {"approved": service.approve_files(db, me, body.doc_ids)}


@approvals_router.post("/files/reject")
def approvals_files_reject(body: RejectFilesBody, me: CurrentUser = Depends(current_user),
                           db: Session = Depends(get_db)):
    return {"rejected": service.reject_files(db, me, body.doc_ids, body.reason)}


@approvals_router.get("/customers")
def approvals_customers(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.pending_customer_requests(db, me)


@approvals_router.post("/customers/{request_id}/approve", status_code=204)
def approvals_customer_approve(request_id: uuid.UUID, body: ApproveCustomerBody | None = None,
                               me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    service.approve_customer(db, me, request_id, body.name if body else None)
    return Response(status_code=204)


@approvals_router.post("/customers/{request_id}/reject", status_code=204)
def approvals_customer_reject(request_id: uuid.UUID, body: RejectBody, me: CurrentUser = Depends(current_user),
                              db: Session = Depends(get_db)) -> Response:
    service.reject_customer(db, me, request_id, body.reason)
    return Response(status_code=204)


@approvals_router.post("/customers", status_code=204)
def approvals_customer_add(body: AddCustomerBody, me: CurrentUser = Depends(current_user),
                           db: Session = Depends(get_db)) -> Response:
    service.add_customer(db, me, body.name)
    return Response(status_code=204)


@approvals_router.get("/history")
def approvals_history(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """我处理过的：最近审过的文件和客户申请。"""
    return service.approvals_history(db, me)


# ── 注册审批 ─────────────────────────────────────────────

signups_router = APIRouter(prefix="/api/signups", tags=["signups"])


@signups_router.get("")
def signups_pending(everything: bool = Query(False, alias="all"), me: CurrentUser = Depends(current_user),
                    db: Session = Depends(get_db)):
    return signup_service.pending(db, me, everything)


@signups_router.post("/{signup_id}/approve", status_code=204)
def signups_approve(signup_id: uuid.UUID, body: ApproveSignupBody | None = None,
                    me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    signup_service.approve(db, me, signup_id, bool(body and body.set_head))
    return Response(status_code=204)


@signups_router.post("/{signup_id}/reject", status_code=204)
def signups_reject(signup_id: uuid.UUID, body: RejectBody, me: CurrentUser = Depends(current_user),
                   db: Session = Depends(get_db)) -> Response:
    signup_service.reject(db, me, signup_id, body.reason)
    return Response(status_code=204)


# ── 职位表 ───────────────────────────────────────────────

positions_router = APIRouter(prefix="/api/positions", tags=["positions"])


@positions_router.get("")
def positions_list(me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return signup_service.positions(db, me)


@positions_router.post("")
def positions_create(body: PositionEdit, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)):
    return signup_service.save_position(db, me, None, body)


@positions_router.put("/{position_id}")
def positions_update(position_id: uuid.UUID, body: PositionEdit, me: CurrentUser = Depends(_manage),
                     db: Session = Depends(get_db)):
    return signup_service.save_position(db, me, position_id, body)


@positions_router.delete("/{position_id}", status_code=204)
def positions_delete(position_id: uuid.UUID, me: CurrentUser = Depends(_manage),
                     db: Session = Depends(get_db)) -> Response:
    signup_service.delete_position(db, me, position_id)
    return Response(status_code=204)


# ── 个人中心（只看自己的，不用额外权限）────────────────────

profile_router = APIRouter(prefix="/api/profile", tags=["profile"])


@profile_router.get("")
def profile_get(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    user = db.get(AppUser, me.id)
    if user is None:
        raise ApiError.unauthorized("SESSION_EXPIRED", "会话已失效，请重新登录")
    terminals = db.scalars(select(UserTerminal).where(
        UserTerminal.user_id == me.id, UserTerminal.is_active.is_(True))).all()
    role = user.role
    return {
        "username": user.username,
        "displayName": user.display_name,
        "employeeNo": user.employee_no,
        "department": user.department,
        "role": {"code": role.code, "name": role.name} if role is not None else None,
        "company": user.company.name if user.company else "-",
        "classifications": list(role.classifications or []) if role is not None else [],
        # 口令不能自己改；界面上显示上次重置的时间和经手人
        "password": {"selfServiceChange": False, "passwordResetAt": user.password_reset_at,
                     "passwordResetBy": user.password_reset_by},
        "currentTerminal": user.active_terminal_id,
        "lastLoginAt": user.last_login_at,
        "terminals": [{"id": t.id, "terminalId": t.terminal_id, "name": t.name, "lastSeenAt": t.last_seen_at,
                       "lastIp": t.last_ip} for t in terminals],
    }


@profile_router.get("/my-audit")
def profile_my_audit(days: int = 30, limit: int = 200, me: CurrentUser = Depends(current_user),
                     db: Session = Depends(get_db)):
    """我的操作记录（近 N 天）。"""
    start = utcnow() - timedelta(days=min(max(days, 1), 366))
    rows = db.scalars(select(AuditLog).where(AuditLog.user_id == me.id, AuditLog.at >= start)
                      .order_by(AuditLog.at.desc(), AuditLog.id.desc()).limit(min(max(limit, 1), 1000))).all()
    return [{"id": a.id, "at": a.at, "action": a.action, "targetType": a.target_type, "targetId": a.target_id,
             "result": a.result, "detail": accounts.detail_text(a.detail)} for a in rows]


@profile_router.get("/my-audit/export")
def profile_my_audit_export(start: datetime | None = Query(None, alias="from"),
                            end: datetime | None = Query(None, alias="to"),
                            me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    """自己导出自己的操作记录：和管理员的离职导出走同一个查询、同一种 CSV。"""
    data = accounts.export_user_audit(db, me, me.id, start, end)
    return Response(content=data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="my-operations.csv"'})


# ── 头像 ─────────────────────────────────────────────────

avatars_router = APIRouter(prefix="/api/avatars", tags=["avatars"])


@avatars_router.get("/{token}")
def avatar_get(token: str, db: Session = Depends(get_db)) -> Response:
    """头像图片。网页用 <img> 直接取，带不上登录令牌，所以不要求登录；地址里的编号带着头像地址的指纹，猜不出来。
    一个编号对应的图不会变（头像换了编号也换），所以让浏览器长期存着。"""
    img = avatar_service.get(db, token)
    if img is None:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    data, kind = img
    return Response(content=data, media_type=kind,
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


# ── 操作记录查询 ─────────────────────────────────────────

_audit_read = require_permission(PermissionKeys.AUDIT_READ)

audit_router = APIRouter(prefix="/api/audit", tags=["audit"])


def _audit_query(username: str | None, action: str | None, start: datetime | None, end: datetime | None,
                 target_type: str | None, target_id: str | None):
    q = select(AuditLog)
    if username and username.strip():
        q = q.where(AuditLog.username == username)
    if action and action.strip():
        q = q.where(AuditLog.action.startswith(action, autoescape=True))
    if start is not None:
        q = q.where(AuditLog.at >= start)
    if end is not None:
        q = q.where(AuditLog.at < end)
    if target_type and target_type.strip():
        q = q.where(AuditLog.target_type == target_type)
    if target_id and target_id.strip():
        q = q.where(AuditLog.target_id == target_id)
    return q.order_by(AuditLog.at.desc(), AuditLog.id.desc())


@audit_router.get("/logs")
def audit_logs(username: str | None = None, action: str | None = None,
               start: datetime | None = Query(None, alias="from"), end: datetime | None = Query(None, alias="to"),
               target_type: str | None = Query(None, alias="targetType"),
               target_id: str | None = Query(None, alias="targetId"), limit: int = 200,
               _: CurrentUser = Depends(_audit_read), db: Session = Depends(get_db)):
    """按人员、时间段、操作类型（前缀）、涉及对象组合着查。"""
    rows = db.scalars(_audit_query(username, action, start, end, target_type, target_id)
                      .limit(min(max(limit, 1), 2000))).all()
    return [{"id": a.id, "at": a.at, "username": a.username, "action": a.action, "targetType": a.target_type,
             "targetId": a.target_id, "result": a.result, "ip": a.ip, "terminalId": a.terminal_id,
             "detail": accounts.detail_text(a.detail)} for a in rows]


@audit_router.get("/logs/export")
def audit_logs_export(username: str | None = None, action: str | None = None,
                      start: datetime | None = Query(None, alias="from"), end: datetime | None = Query(None, alias="to"),
                      target_type: str | None = Query(None, alias="targetType"),
                      target_id: str | None = Query(None, alias="targetId"),
                      _: CurrentUser = Depends(_audit_read), db: Session = Depends(get_db)) -> Response:
    rows = list(db.scalars(_audit_query(username, action, start, end, target_type, target_id).limit(100_000)).all())
    return Response(content=accounts.audit_csv(rows), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="audit-logs.csv"'})


# ── 系统设置 ─────────────────────────────────────────────

_config = require_permission(PermissionKeys.SYSTEM_CONFIG)

config_router = APIRouter(prefix="/api/config", tags=["config"])


@config_router.get("")
def config_get(_: CurrentUser = Depends(_config), db: Session = Depends(get_db)):
    return config_service.get_all(db)


@config_router.put("", status_code=204)
def config_set(body: ConfigSetBody, me: CurrentUser = Depends(_config), db: Session = Depends(get_db)) -> Response:
    config_service.set_values(db, me, body.values)
    return Response(status_code=204)


routers = [signup_router, dept_router, approvals_router, signups_router, positions_router, profile_router,
           avatars_router, audit_router, config_router]
