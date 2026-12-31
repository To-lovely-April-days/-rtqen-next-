"""故障案例的接口（老系统 CasesController）。录入要 ``case.write``（售后），查要 ``case.read``（售前、售后）。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import get_db, session_scope
from app.core.deps import CurrentUser, require_permission
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.cases import kbpush, service
from app.modules.cases.schemas import CaseEdit, CaseSearchRequest, SubmitBody

log = logging.getLogger("rtqen.cases")

router = APIRouter(prefix="/api/cases", tags=["cases"])


@router.post("")
def create(body: CaseEdit, me: CurrentUser = Depends(require_permission(P.CASE_WRITE)),
           db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway)):
    return {"id": service.create(db, me, kb, body)}


@router.put("/{case_id}", status_code=204)
def update(case_id: uuid.UUID, body: CaseEdit, me: CurrentUser = Depends(require_permission(P.CASE_WRITE)),
           db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    service.update(db, me, kb, case_id, body)
    return Response(status_code=204)


@router.post("/search")
def search(body: CaseSearchRequest, me: CurrentUser = Depends(require_permission(P.CASE_READ)),
           db: Session = Depends(get_db)):
    return service.search(db, me, body)


@router.post("/search-grouped")
def search_grouped(body: CaseSearchRequest, me: CurrentUser = Depends(require_permission(P.CASE_READ)),
                   db: Session = Depends(get_db)):
    """同一个型号的折成一组。"""
    return service.search_grouped(db, me, body)


@router.get("/{case_id}")
def get(case_id: uuid.UUID, me: CurrentUser = Depends(require_permission(P.CASE_READ)), db: Session = Depends(get_db)):
    detail = service.get(db, me, case_id)
    if detail is None:
        raise ApiError.not_found("CASE_NOT_FOUND", "案例不存在")
    return detail


@router.post("/{case_id}/check-sensitive")
def check_sensitive(case_id: uuid.UUID, me: CurrentUser = Depends(require_permission(P.CASE_WRITE)),
                    db: Session = Depends(get_db)):
    """提交前先查一遍疑似敏感的内容（界面拿它标出来让人核对）。"""
    return service.check_sensitive(db, me, case_id)


@router.post("/{case_id}/submit", status_code=204)
def submit(case_id: uuid.UUID, body: SubmitBody | None = None,
           me: CurrentUser = Depends(require_permission(P.CASE_WRITE)), db: Session = Depends(get_db)) -> Response:
    """提交总部。"""
    service.submit(db, me, case_id, bool(body and body.acknowledged))
    return Response(status_code=204)


@router.post("/{case_id}/withdraw", status_code=204)
def withdraw(case_id: uuid.UUID, me: CurrentUser = Depends(require_permission(P.CASE_WRITE)),
             db: Session = Depends(get_db)) -> Response:
    """撤回提交：总部还没审的才能撤，撤回后回到只在本公司生效。"""
    service.withdraw(db, me, case_id)
    return Response(status_code=204)


# ═══ 后台 ═════════════════════════════════════════════════
# 隔一会儿做两件事：知识库那边没跟上的案例补一遍；去总部问一遍待审的案例有结论了没有。

CONFIG_SYNC_SECONDS = "case.sync_seconds"       # 多少秒跑一轮；0 = 不跑
runtime_config.register_defaults({CONFIG_SYNC_SECONDS: "120"})


def sync_once() -> dict[str, int]:
    """跑一轮（测试里也直接调它）。"""
    with session_scope() as db:
        fixed = kbpush.retry_dirty(db, get_kb_gateway())
    with session_scope() as db:
        pulled = service.pull_review_status(db)
    return {"kbFixed": fixed, "statusPulled": pulled}


def _seconds() -> float:
    try:
        with session_scope() as db:
            return float(runtime_config.get_int(db, CONFIG_SYNC_SECONDS, 120))
    except Exception:  # noqa: BLE001 库一时读不了就按默认的来
        return 120.0


async def _loop() -> None:
    while True:
        seconds = await asyncio.to_thread(_seconds)
        await asyncio.sleep(seconds if seconds > 0 else 300)
        if seconds <= 0:
            continue
        try:
            await asyncio.to_thread(sync_once)
        except Exception:  # noqa: BLE001 这一轮没成，下一轮再来
            log.exception("故障案例：后台对知识库、问总部审核结果时出错")


@asynccontextmanager
async def lifespan(app):  # noqa: ANN001
    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
