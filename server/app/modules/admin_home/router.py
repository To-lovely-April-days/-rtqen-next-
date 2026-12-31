"""后台首页按角色拼块要的数（老系统 AdminHomeController）。每样各挂各的权限：
各部门用量、今天、回答质量概况要「审计与统计」；价格库概况要「管理价格库」；本部门不挂固定权限，按组织架构认主管。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, current_user, require_permission
from app.modules.accounts.permissions import PermissionKeys
from app.modules.admin_home import service

router = APIRouter(prefix="/api/admin-home", tags=["admin-home"])

_audit = require_permission(PermissionKeys.AUDIT_READ)


def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


@router.get("/departments")
def departments(days: int = Query(30), me: CurrentUser = Depends(_audit), db: Session = Depends(get_db)):
    return service.departments(db, me, _clamp(days, 1, 365))


@router.get("/quality")
def quality(days: int = Query(30), me: CurrentUser = Depends(_audit), db: Session = Depends(get_db)):
    return service.quality(db, me, _clamp(days, 1, 90))


@router.get("/today")
def today(me: CurrentUser = Depends(_audit), db: Session = Depends(get_db)):
    return service.today(db, me)


@router.get("/my-dept")
def my_dept(days: int = Query(30), me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.my_dept(db, me, _clamp(days, 1, 365))


@router.get("/prices")
def prices(me: CurrentUser = Depends(require_permission(PermissionKeys.PRICE_MANAGE)), db: Session = Depends(get_db)):
    return service.prices(db, me)
