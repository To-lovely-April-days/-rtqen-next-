"""客户自助、售后处理工单、客户设备登记（老系统 CustomerController.cs 里的三个控制器）。

- ``/api/customer``：客户自己用（``customer.self``）：我的设备、报修、我的工单。只看得到自己客户编号名下的。
- ``/api/tickets``：售后处理工单（``ticket.handle``）：清单、指派、改状态。
- ``/api/customer-devices``：登记客户设备（``meta.manage``）。
"""
from __future__ import annotations

import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, require_permission
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.customer import service

# ═══ 客户自己用 ═══════════════════════════════════════════

customer_router = APIRouter(prefix="/api/customer", tags=["customer"])


class RepairBody(CamelModel):
    device_no: str | None = None
    description: str | None = None
    contact: str | None = None


@customer_router.get("/my-devices")
def my_devices(me: CurrentUser = Depends(require_permission(P.CUSTOMER_SELF)), db: Session = Depends(get_db)):
    return service.my_devices(db, me)


@customer_router.post("/tickets")
def repair(body: RepairBody, me: CurrentUser = Depends(require_permission(P.CUSTOMER_SELF)),
           db: Session = Depends(get_db)):
    """报修：设备编号 + 现象描述 + 联系方式 → 一张工单。"""
    return service.create_ticket(db, me, body.device_no, body.description, body.contact)


@customer_router.get("/tickets")
def my_tickets(me: CurrentUser = Depends(require_permission(P.CUSTOMER_SELF)), db: Session = Depends(get_db)):
    return service.my_tickets(db, me)


# ═══ 售后处理工单 ═════════════════════════════════════════

tickets_router = APIRouter(prefix="/api/tickets", tags=["tickets"])


class AssignBody(CamelModel):
    assignee_id: uuid.UUID


class StatusBody(CamelModel):
    status: str
    note: str | None = None
    for_customer: bool = False


@tickets_router.get("")
def list_tickets(status: str | None = Query(None), me: CurrentUser = Depends(require_permission(P.TICKET_HANDLE)),
                 db: Session = Depends(get_db)):
    return service.list_tickets(db, status)


@tickets_router.post("/{ticket_id}/assign", status_code=204)
def assign(ticket_id: uuid.UUID, body: AssignBody, me: CurrentUser = Depends(require_permission(P.TICKET_HANDLE)),
           db: Session = Depends(get_db)) -> Response:
    service.assign_ticket(db, me, ticket_id, body.assignee_id)
    return Response(status_code=204)


@tickets_router.post("/{ticket_id}/status", status_code=204)
def update_status(ticket_id: uuid.UUID, body: StatusBody,
                  me: CurrentUser = Depends(require_permission(P.TICKET_HANDLE)),
                  db: Session = Depends(get_db)) -> Response:
    """``forCustomer`` 为真的备注会出现在客户那边的进度里；内部的记录保持假。"""
    service.update_ticket_status(db, me, ticket_id, body.status, body.note, body.for_customer)
    return Response(status_code=204)


# ═══ 客户设备登记 ═════════════════════════════════════════

devices_router = APIRouter(prefix="/api/customer-devices", tags=["customer-devices"])


class DeviceEdit(CamelModel):
    customer_no: str | None = None
    device_no: str | None = None
    model: str | None = None
    project_no: str | None = None
    delivered_at: date | None = None


@devices_router.post("")
def register_device(body: DeviceEdit, me: CurrentUser = Depends(require_permission(P.META_MANAGE)),
                    db: Session = Depends(get_db)):
    return {"id": service.register_device(db, me, body.customer_no, body.device_no, body.model, body.project_no,
                                          body.delivered_at)}


@devices_router.get("")
def list_devices(customer_no: str | None = Query(None, alias="customerNo"),
                 me: CurrentUser = Depends(require_permission(P.META_MANAGE)), db: Session = Depends(get_db)):
    return service.list_devices(db, customer_no)


routers = [customer_router, tickets_router, devices_router]
