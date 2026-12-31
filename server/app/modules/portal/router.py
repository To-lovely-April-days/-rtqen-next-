"""客户门户的接口（老系统 PortalController）。全部不用登录，所以不挂「当前是谁」那两个依赖。

客户登录以后用的是 ``/api/auth/login`` 和 ``/api/customer/*``（见 app/modules/customer）。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.core.schemas import CamelModel
from app.modules.portal import service

router = APIRouter(prefix="/api/portal", tags=["portal"])


class SearchBody(CamelModel):
    query: str | None = None


class PortalRepairRequest(CamelModel):
    device_no: str | None = None
    model: str | None = None
    description: str | None = None
    contact: str | None = None
    customer_name: str | None = None


@router.post("/search")
def search(body: SearchBody, db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway)):
    """自助查询：只查公开资料，给片段和来源，不给下载。"""
    return service.search(db, kb, body.query)


@router.post("/tickets")
def repair(body: PortalRepairRequest, db: Session = Depends(get_db)):
    """不登录报修。报修单号是从提交到开户之间唯一的凭据。"""
    return service.create_ticket(db, body.device_no, body.model, body.description, body.contact, body.customer_name)


@router.get("/tickets/{ticket_no}")
def track(ticket_no: str, contact: str = Query(""), db: Session = Depends(get_db)):
    """凭报修单号和报修时留的联系方式查进度。查不到一律说没找到。"""
    view = service.track(db, ticket_no, contact)
    if view is None:
        raise ApiError.not_found("TICKET_NOT_FOUND", "没有找到匹配的报修单。请核对报修单号与提交时留下的联系电话。")
    return view
