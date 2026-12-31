"""术语表的接口（老系统 TermsController）。读与提交 = 翻译权限；维护与审定 = meta.manage。"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.terms import service

router = APIRouter(prefix="/api/terms", tags=["terms"])


class TermEdit(CamelModel):
    domain: str | None = None
    zh: str | None = None
    en: str | None = None
    note: str | None = None


class ImportBody(CamelModel):
    rows: list[TermEdit]


@router.get("")
def list_terms(domain: str | None = None, status: str | None = None, me: CurrentUser = Depends(current_user),
               db: Session = Depends(get_db)):
    # 术语是内部资料，客户角色不可读；翻译或元数据权限皆可
    if not (me.has(P.TRANSLATE) or me.has(P.META_MANAGE)):
        write_audit("authz.denied", "Denied", user=me, detail={"path": "/api/terms"})
        raise ApiError.forbidden("FORBIDDEN", "你的角色不能读取术语表。本次请求已被记录。")
    return service.list_terms(db, domain, status)


@router.post("")
def add(body: TermEdit, me: CurrentUser = Depends(require_permission(P.META_MANAGE)), db: Session = Depends(get_db)):
    return {"id": service.add(db, me, body.domain, body.zh, body.en, body.note)}


@router.post("/import")
def import_rows(body: ImportBody, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
                db: Session = Depends(get_db)):
    """批量导入。"""
    return {"imported": service.import_rows(db, me, [r.model_dump() for r in body.rows])}


@router.post("/suggest")
def suggest(body: TermEdit, me: CurrentUser = Depends(require_permission(P.TRANSLATE)), db: Session = Depends(get_db)):
    """翻译结果里标记译法不当并提交补充，待管理员确认。"""
    return {"id": service.suggest(db, me, body.domain, body.zh, body.en, body.note)}


@router.post("/{term_id}/approve", status_code=204)
def approve(term_id: uuid.UUID, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
            db: Session = Depends(get_db)):
    service.approve(db, me, term_id)
    return Response(status_code=204)


@router.post("/{term_id}/reject", status_code=204)
def reject(term_id: uuid.UUID, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
           db: Session = Depends(get_db)):
    service.reject(db, me, term_id)
    return Response(status_code=204)
