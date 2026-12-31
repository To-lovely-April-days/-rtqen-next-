"""词表的接口（老系统 VocabController）。

读词表限员工：客户名称词表就是全公司的客户名册（含别名），外部客户不能翻；整份客户名单只给后台
（维护词表、管理资料的人），其余员工用 ``customer_name/match`` 核对自己填的那一个。维护要 meta.manage。
"""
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
from app.modules.vocab import service
from app.modules.vocab.service import VocabKeys

router = APIRouter(prefix="/api/vocab", tags=["vocab"])


def _employee_facing(me: CurrentUser) -> bool:
    return me.has(P.QA_INTERNAL) or me.has(P.CORPUS_MANAGE) or me.has(P.META_MANAGE) or me.has(P.PROJECT_SEARCH)


class MatchBody(CamelModel):
    name: str | None = None


# 写在 /{key} 前面：不然会被当成往叫 customer_name 的词表里加值
@router.post("/customer_name/match")
def match_customer(body: MatchBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """上传资料时核对客户名称。用 POST 是不让客户名留在访问日志的地址里。"""
    if not (_employee_facing(me) or me.has(P.CORPUS_UPLOAD)):
        raise ApiError.forbidden("FORBIDDEN", "你的角色不能核对客户名称。")
    return service.match_customer(db, body.name)


@router.get("/{key}")
def list_terms(key: str, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    if not _employee_facing(me):
        write_audit("authz.denied", "Denied", user=me, detail={"path": f"/api/vocab/{key}"})
        raise ApiError.forbidden("FORBIDDEN", "你的角色不能读取词表。本次请求已被记录。")
    if key == VocabKeys.CUSTOMER_NAME and not (me.has(P.CORPUS_MANAGE) or me.has(P.META_MANAGE)):
        raise ApiError.forbidden("FORBIDDEN", "客户名单只在管理后台里看。")
    return service.list_terms(db, key)


class AddBody(CamelModel):
    value: str
    aliases: str | None = None


@router.post("/{key}")
def add(key: str, body: AddBody, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
        db: Session = Depends(get_db)):
    return {"id": service.add(db, me, key, body.value, body.aliases)}


class AliasBody(CamelModel):
    aliases: str | None = None


@router.put("/items/{term_id}", status_code=204)
def update_aliases(term_id: uuid.UUID, body: AliasBody, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
                   db: Session = Depends(get_db)):
    service.update_aliases(db, me, term_id, body.aliases)
    return Response(status_code=204)


@router.delete("/items/{term_id}", status_code=204)
def disable(term_id: uuid.UUID, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
            db: Session = Depends(get_db)):
    service.disable(db, me, term_id)
    return Response(status_code=204)


# ═══ 启停 ═════════════════════════════════════════════════

def wire() -> None:
    """把客户名单登记给组织那块；把客户名登记成「出外网前要隐去的词」。能反复调。"""
    from app.modules.org import hooks

    hooks.register_customer_directory(names=service.customer_names, add=service.add_customer,
                                      rename=service.rename_customer)
    try:
        from app.tools.outbound import register_sensitive_terms
    except ImportError:
        return
    register_sensitive_terms(service.sensitive_terms)


def on_startup(app) -> None:  # noqa: ANN001
    wire()
