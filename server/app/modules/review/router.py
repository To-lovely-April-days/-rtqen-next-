"""总部审核台和两套之间收案例的通道（老系统 ReviewController.cs 里的两个控制器）。

- ``/api/sync/cases``：公司那一套来调的，不是人。不认登录，只认请求头 ``X-Sync-Token``（要和总部系统设置里的
  ``sync.accept_token`` 一样，至少 16 个字符）。
- ``/api/review/cases``：审核的人用的，要 ``case.review``（内置角色里只有「总部审核人」有）。

这一套不是总部时（``NODE_IS_HEADQUARTERS`` 没开），这些接口一律回 422 ``NOT_HQ``。
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.cases.schemas import ApproveBody, RejectBody, SubmittedCase
from app.modules.cases.service import SYNC_TOKEN_HEADER
from app.modules.review import service

# ═══ 两套之间的通道 ═══════════════════════════════════════

sync_router = APIRouter(prefix="/api/sync/cases", tags=["sync-cases"])


def node_token(request: Request, db: Session = Depends(get_db)) -> None:
    if service.token_ok(db, request.headers.get(SYNC_TOKEN_HEADER)):
        return
    write_audit("case.receive", "Denied", username="sync-node", detail={"reason": "token", "ip": client_ip(request)},
                ip=client_ip(request))
    raise ApiError(403, "SYNC_TOKEN_INVALID", "节点令牌无效。本次请求已被记录。")


@sync_router.post("", status_code=204, dependencies=[Depends(node_token)])
def receive(body: SubmittedCase, db: Session = Depends(get_db)) -> Response:
    service.receive(db, body)
    return Response(status_code=204)


@sync_router.post("/{case_id}/withdraw", status_code=204, dependencies=[Depends(node_token)])
def sync_withdraw(case_id: uuid.UUID, db: Session = Depends(get_db),
                  kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    """公司撤回还在待审的案例。已经有结论的回 422 ``REVIEW_ALREADY_DECIDED``，公司那边据此提示「撤不回」。"""
    service.withdraw(db, kb, case_id)
    return Response(status_code=204)


@sync_router.get("/status", dependencies=[Depends(node_token)])
def sync_status(ids: str = Query(""), db: Session = Depends(get_db)):
    parsed: list[uuid.UUID] = []
    for part in ids.split(","):
        try:
            parsed.append(uuid.UUID(part.strip()))
        except ValueError:
            continue
        if len(parsed) >= 500:
            break
    return service.status_of(db, parsed)


# ═══ 审核台 ═══════════════════════════════════════════════

review_router = APIRouter(prefix="/api/review/cases", tags=["review"])


@review_router.get("")
def pending(me: CurrentUser = Depends(require_permission(P.CASE_REVIEW)), db: Session = Depends(get_db)):
    return service.pending(db)


@review_router.get("/{case_id}")
def get(case_id: uuid.UUID, me: CurrentUser = Depends(require_permission(P.CASE_REVIEW)),
        db: Session = Depends(get_db)):
    detail = service.get(db, case_id)
    if detail is None:
        raise ApiError.not_found("CASE_NOT_FOUND", "案例不存在")
    return detail


@review_router.get("/{case_id}/similar")
def similar(case_id: uuid.UUID, me: CurrentUser = Depends(require_permission(P.CASE_REVIEW)),
            db: Session = Depends(get_db)):
    """查重对照：同型号、已经进了共享库的案例。"""
    return service.similar_shared(db, case_id)


@review_router.post("/{case_id}/approve", status_code=204)
def approve(case_id: uuid.UUID, body: ApproveBody | None = None,
            me: CurrentUser = Depends(require_permission(P.CASE_REVIEW)), db: Session = Depends(get_db),
            kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    service.approve(db, me, kb, case_id, body.edited if body else None)
    return Response(status_code=204)


@review_router.post("/{case_id}/reject", status_code=204)
def reject(case_id: uuid.UUID, body: RejectBody | None = None,
           me: CurrentUser = Depends(require_permission(P.CASE_REVIEW)), db: Session = Depends(get_db)) -> Response:
    service.reject(db, me, case_id, body.reason if body else None)
    return Response(status_code=204)


routers = [sync_router, review_router]
