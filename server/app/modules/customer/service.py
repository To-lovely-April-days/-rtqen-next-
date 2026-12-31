"""客户入口和报修工单（老系统 CustomerService）。

客户能看到什么，是按他账号上的客户编号在查询里收的（只查客户编号是他的那些行），不是靠界面少画一个入口。
客户账号没绑客户编号的，一律 ``NOT_CUSTOMER``。
"""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.beijing import beijing_now
from app.core.db import Base, new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser
from app.modules.customer.models import CustomerDevice, Ticket, TicketStatus

CONFIG_TICKET_NO_PREFIX = "ticket.no_prefix"
runtime_config.register_defaults({CONFIG_TICKET_NO_PREFIX: "RT"})


# ── 项目台账（别的块的）──────────────────────────────────
# 登记设备时要核「项目编号在不在台账里」，设备清单里要带「交付状态」。项目台账是另一块，这里不直接依赖它：
# 那块可以登记一个查法；没登记时，库里要是有老库那张 project 表（带 project_no 列）就直接查它；都没有就不核、状态留空。

ProjectLookup = Callable[[Session, str], "dict[str, Any] | None"]
_project_lookup: ProjectLookup | None = None


def register_project_lookup(fn: ProjectLookup | None) -> None:
    """项目台账那块登记：``fn(db, 项目编号) -> {"deliveryStatus": "..."|None}``，台账里没有这个编号返回 None。"""
    global _project_lookup
    _project_lookup = fn


def _project_table():  # noqa: ANN202
    t = Base.metadata.tables.get("project")
    return t if t is not None and "project_no" in t.c else None


def project_ledger_available() -> bool:
    return _project_lookup is not None or _project_table() is not None


def lookup_project(db: Session, project_no: str) -> dict[str, Any] | None:
    if _project_lookup is not None:
        return _project_lookup(db, project_no)
    t = _project_table()
    if t is None:
        return None
    cols = [t.c.project_no] + ([t.c.delivery_status] if "delivery_status" in t.c else [])
    row = db.execute(select(*cols).where(t.c.project_no == project_no).limit(1)).first()
    if row is None:
        return None
    status = row[1] if len(row) > 1 else None
    return {"deliveryStatus": None if status is None else str(status)}


# ── 设备 ─────────────────────────────────────────────────

def register_device(db: Session, me: CurrentUser, customer_no: str | None, device_no: str | None, model: str | None,
                    project_no: str | None, delivered_at: date | None) -> uuid.UUID:
    if not (customer_no or "").strip() or not (device_no or "").strip():
        raise ApiError.rule("DEVICE_FIELDS", "客户编号与设备编号必填")
    customer_no, device_no = customer_no.strip(), device_no.strip()       # type: ignore[union-attr]
    project_no = project_no.strip() if project_no and project_no.strip() else None
    if project_no and project_ledger_available() and lookup_project(db, project_no) is None:
        raise ApiError.rule("PROJECT_NOT_FOUND", f"项目编号 {project_no} 不在台账中")
    if db.scalar(select(CustomerDevice.id).where(CustomerDevice.customer_no == customer_no,
                                                 CustomerDevice.device_no == device_no)) is not None:
        raise ApiError.rule("DEVICE_DUP", "该客户名下已有同号设备")
    device = CustomerDevice(id=new_id(), customer_no=customer_no, device_no=device_no, model=(model or "").strip(),
                            project_no=project_no, delivered_at=delivered_at)
    db.add(device)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError.rule("DEVICE_DUP", "该客户名下已有同号设备") from None
    write_audit("device.register", user=me, target_type="customer_device", target_id=device.id,
                detail={"customerNo": customer_no, "deviceNo": device_no, "model": model})
    return device.id


def _devices(db: Session, customer_no: str | None) -> list[dict[str, Any]]:
    q = select(CustomerDevice)
    if customer_no is not None:
        q = q.where(CustomerDevice.customer_no == customer_no)
    rows = db.scalars(q.order_by(CustomerDevice.customer_no, CustomerDevice.device_no).limit(500)).all()
    status_cache: dict[str, str | None] = {}
    out = []
    for d in rows:
        status = None
        if d.project_no:
            if d.project_no not in status_cache:
                found = lookup_project(db, d.project_no)
                status_cache[d.project_no] = (found or {}).get("deliveryStatus")
            status = status_cache[d.project_no]
        out.append({"id": d.id, "customerNo": d.customer_no, "deviceNo": d.device_no, "model": d.model,
                    "projectNo": d.project_no, "deliveredAt": d.delivered_at, "deliveryStatus": status})
    return out


def list_devices(db: Session, customer_no: str | None) -> list[dict[str, Any]]:
    """后台看的设备清单（可以按客户编号筛）。"""
    return _devices(db, customer_no.strip() if customer_no and customer_no.strip() else None)


def need_customer_no(me: CurrentUser) -> str:
    if not me.customer_no:
        raise ApiError.rule("NOT_CUSTOMER", "当前账号未绑定客户编号")
    return me.customer_no


def my_devices(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """我的设备：只有本人名下的。"""
    return _devices(db, need_customer_no(me))


# ── 工单 ─────────────────────────────────────────────────

def trail_entry(by: str, status: str, note: str | None, for_customer: bool = False) -> dict[str, Any]:
    """处理过程里的一条。键照老库的写法（首字母大写），老数据导过来能接着用。"""
    return {"At": utcnow().isoformat(), "By": by, "Status": status, "Note": note, "ForCustomer": for_customer}


def _pick(e: dict[str, Any], *names: str) -> Any:
    for n in names:
        if n in e:
            return e[n]
    return None


def read_trail(ticket: Ticket) -> list[dict[str, Any]]:
    """处理过程（给界面的样子）。老写法、新写法的键都认。"""
    out = []
    for e in ticket.updates or []:
        if not isinstance(e, dict):
            continue
        out.append({"at": _pick(e, "At", "at"), "by": _pick(e, "By", "by") or "", "status": _pick(e, "Status", "status") or "",
                    "note": _pick(e, "Note", "note"), "forCustomer": bool(_pick(e, "ForCustomer", "forCustomer"))})
    return out


def new_ticket(db: Session, *, customer_no: str, device_no: str, description: str, contact: str,
               first: dict[str, Any]) -> Ticket:
    """建一张工单并提交。单号：数一数今年已有几张再加一；撞了号靠唯一索引拦住，换下一个号再试。"""
    prefix = runtime_config.get_str(db, CONFIG_TICKET_NO_PREFIX, "RT")
    head = f"{prefix}-{beijing_now().year}-"
    for attempt in range(7):
        seq = (db.scalar(select(func.count()).select_from(Ticket)
                         .where(Ticket.ticket_no.startswith(head, autoescape=True))) or 0) + 1 + attempt
        now = utcnow()
        ticket = Ticket(id=new_id(), ticket_no=f"{head}{seq:04d}", customer_no=customer_no, device_no=device_no,
                        description=description, contact=contact, status=TicketStatus.SUBMITTED,
                        updates=[first], created_at=now, updated_at=now)
        db.add(ticket)
        try:
            db.commit()
            return ticket
        except IntegrityError:
            db.rollback()
    raise ApiError.rule("TICKET_NO_BUSY", "报修单号一直撞号，没存上。请稍后再试一次。")


def ticket_row(db: Session, t: Ticket, names: dict[uuid.UUID, str] | None = None) -> dict[str, Any]:
    assignee_name = None
    if t.assignee_id is not None:
        assignee_name = names.get(t.assignee_id) if names is not None else db.scalar(
            select(AppUser.display_name).where(AppUser.id == t.assignee_id))
    return {
        "id": t.id, "ticketNo": t.ticket_no, "customerNo": t.customer_no, "deviceNo": t.device_no,
        "description": t.description, "contact": t.contact, "status": t.status,
        "assigneeId": t.assignee_id, "assigneeName": assignee_name, "trail": read_trail(t),
        "createdAt": t.created_at, "updatedAt": t.updated_at,
    }


def customer_row(db: Session, me: CurrentUser, t: Ticket) -> dict[str, Any]:
    """给客户看的一张工单：内部的处理记录（不是写给客户的备注）整条不给，处理人是谁、账号名叫什么也不给。
    客户自己提交的那一条照给。

    老系统是把全部过程都发给客户的页面、由页面自己挑着显示；内部备注不该出这个门，所以改成在这里就收掉。
    页面上看到的和原来一样。
    """
    row = ticket_row(db, t, {})
    row["assigneeId"] = None
    row["assigneeName"] = None
    row["trail"] = [{**e, "by": e["by"] if e["by"] == me.username else "售后"}
                    for e in row["trail"] if e["forCustomer"] or not e["note"] or e["by"] == me.username]
    return row


def _rows(db: Session, tickets: list[Ticket]) -> list[dict[str, Any]]:
    ids = {t.assignee_id for t in tickets if t.assignee_id is not None}
    names = dict(db.execute(select(AppUser.id, AppUser.display_name).where(AppUser.id.in_(ids))).all()) if ids else {}
    return [ticket_row(db, t, names) for t in tickets]


def create_ticket(db: Session, me: CurrentUser, device_no: str | None, description: str | None,
                  contact: str | None) -> dict[str, Any]:
    """客户报修：设备编号 + 现象描述 + 联系方式。"""
    customer_no = need_customer_no(me)
    if not (description or "").strip() or not (contact or "").strip():
        raise ApiError.rule("TICKET_FIELDS", "现象描述与联系方式必填（FR-8.8）")
    device_no = (device_no or "").strip()
    # 报修的设备必须在本人名下：报修这个口子不能拿来试探别人的设备编号
    owns = db.scalar(select(CustomerDevice.id).where(CustomerDevice.customer_no == customer_no,
                                                     CustomerDevice.device_no == device_no)) is not None
    if not owns:
        raise ApiError.rule("DEVICE_NOT_YOURS", "该设备不在你的名下。设备编号见铭牌，如有疑问请联系售后。")
    ticket = new_ticket(db, customer_no=customer_no, device_no=device_no, description=description.strip(),   # type: ignore[union-attr]
                        contact=contact.strip(),                                                              # type: ignore[union-attr]
                        first=trail_entry(me.username, TicketStatus.SUBMITTED, "客户提交报修"))
    write_audit("ticket.create", user=me, target_type="ticket", target_id=ticket.id,
                detail={"ticketNo": ticket.ticket_no, "deviceNo": device_no})
    return customer_row(db, me, ticket)


def my_tickets(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    """客户看自己的工单。"""
    customer_no = need_customer_no(me)
    tickets = list(db.scalars(select(Ticket).where(Ticket.customer_no == customer_no)
                              .order_by(Ticket.updated_at.desc()).limit(100)).all())
    return [customer_row(db, me, t) for t in tickets]


def list_tickets(db: Session, status: str | None) -> list[dict[str, Any]]:
    """售后看的工单清单。"""
    q = select(Ticket)
    if status:
        if status not in TicketStatus.ALL:
            raise ApiError.rule("VALIDATION_ERROR", "请求内容不对：status 取值不在允许的范围里")
        q = q.where(Ticket.status == status)
    return _rows(db, list(db.scalars(q.order_by(Ticket.updated_at.desc()).limit(300)).all()))


def _need_ticket(db: Session, ticket_id: uuid.UUID) -> Ticket:
    t = db.get(Ticket, ticket_id)
    if t is None:
        raise ApiError.rule("TICKET_NOT_FOUND", "工单不存在")
    return t


def _append(ticket: Ticket, me: CurrentUser, status: str, note: str | None, for_customer: bool = False) -> None:
    # 换一个新的列表再赋回去：JSON 列原地改，SQLAlchemy 看不出来变了
    ticket.updates = [*(ticket.updates or []), trail_entry(me.username, status, note, for_customer)]
    ticket.updated_at = utcnow()


def assign_ticket(db: Session, me: CurrentUser, ticket_id: uuid.UUID, assignee_id: uuid.UUID) -> None:
    ticket = _need_ticket(db, ticket_id)
    assignee = db.scalar(select(AppUser).where(AppUser.id == assignee_id, AppUser.is_active.is_(True)))
    if assignee is None:
        raise ApiError.rule("ASSIGNEE_NOT_FOUND", "被指派人不存在或已停用")
    ticket.assignee_id = assignee_id
    if ticket.status == TicketStatus.SUBMITTED:
        ticket.status = TicketStatus.ASSIGNED
    _append(ticket, me, ticket.status, f"指派给 {assignee.display_name}")
    db.commit()
    write_audit("ticket.assign", user=me, target_type="ticket", target_id=ticket.id,
                detail={"assigneeId": str(assignee_id), "displayName": assignee.display_name})


def update_ticket_status(db: Session, me: CurrentUser, ticket_id: uuid.UUID, status: str, note: str | None,
                         for_customer: bool = False) -> None:
    """改状态。``for_customer`` 为真的备注是写给客户看的，会出现在客户那边的进度里；
    内部的记录（技术判断、备件）保持假，客户那边看不到。"""
    if status not in TicketStatus.ALL:
        raise ApiError.rule("VALIDATION_ERROR", "请求内容不对：status 取值不在允许的范围里")
    ticket = _need_ticket(db, ticket_id)
    ticket.status = status
    _append(ticket, me, status, note, for_customer)
    db.commit()
    write_audit("ticket.status", user=me, target_type="ticket", target_id=ticket.id,
                detail={"status": status, "note": note, "forCustomer": for_customer})
