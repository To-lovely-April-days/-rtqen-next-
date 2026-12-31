"""客户门户（老系统 PortalService）。三个接口都不用登录：登录只是进「我的设备」的门，不是报修的前提——
账号是售后处理报修时才给开的，要是先登录才能报修，就成了「没账号报不了修、没报修拿不到账号」。

- 查资料：只查公开库里、密级是公开、已通过、没下架的文件；给片段和出自哪份文件，不给下载。
- 报修：设备编号可以不填（没开户的客户不知道编号怎么写也要能报上）。
- 查进度：报修单号和报修时留的联系方式两样都对上才给；查不到一律说没找到，不说是哪样不对（不然就能拿它试单号）。
  只给状态和写给客户的留言，内部的处理记录不给。

返回里不出现任何内部的说法。
"""
from __future__ import annotations

import hmac
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway
from app.modules.customer import service as customer
from app.modules.customer.models import GUEST_CUSTOMER_NO, CustomerDevice, Ticket, TicketStatus

log = logging.getLogger("rtqen.portal")

MAX_HITS = 6
EXCERPT_CHARS = 240
MAX_QUERY_CHARS = 200
MAX_TEXT_CHARS = 4000        # 报修描述最长收这么多字（没登录的人填的，不能想填多长填多长）
MAX_SHORT_CHARS = 200


# ── 查公开资料 ───────────────────────────────────────────

def _public_documents(db: Session) -> dict[str, Any]:
    """现在对外公开的文件：知识库那边的文件编号 → 我们库里的那一行。资料那块没装就是空的。"""
    try:
        from app.modules.documents.enums import KbTier, ParseStatus, ReviewStatus    # 用到才引
        from app.modules.documents.models import Document, KnowledgeBase
    except ImportError:
        return {}
    rows = db.scalars(
        select(Document).join(KnowledgeBase, KnowledgeBase.id == Document.kb_id).where(
            KnowledgeBase.tier == KbTier.PUBLIC, KnowledgeBase.is_active.is_(True),
            Document.classification == "Public", Document.parse_status == ParseStatus.PARSED,
            Document.review == ReviewStatus.APPROVED, Document.is_withdrawn.is_(False),
            Document.deleted_at.is_(None), Document.superseded_at.is_(None),
            Document.kb_doc_id.is_not(None), Document.kb_dataset_id.is_not(None),
            Document.kb_enabled.is_(True))).all()
    return {d.kb_doc_id: d for d in rows}


def search(db: Session, kb: KbGateway, query: str | None) -> list[dict[str, Any]]:
    q = (query or "").strip()[:MAX_QUERY_CHARS]
    if not q:
        return []
    docs = _public_documents(db)
    if not docs:
        return []
    dataset_ids = sorted({d.kb_dataset_id for d in docs.values()})
    try:
        chunks = kb.retrieve(q, dataset_ids, list(docs), top_k=MAX_HITS)
    except Exception as e:  # noqa: BLE001 知识库出错，对没登录的人只说没找到
        log.warning("门户查资料：知识库没查成：%s", e)
        return []
    hits: list[dict[str, Any]] = []
    for c in chunks:
        doc = docs.get(c.doc_id)
        # 回来的每条再核一遍：必须是公开的那些文件里的，而且确实在它该在的库里
        if doc is None or (c.dataset_id is not None and c.dataset_id != doc.kb_dataset_id):
            continue
        hits.append({"docTitle": doc.title, "section": None, "pageNo": c.page, "excerpt": c.text[:EXCERPT_CHARS]})
        if len(hits) >= MAX_HITS:
            break
    return hits


# ── 报修 ─────────────────────────────────────────────────

def create_ticket(db: Session, device_no: str | None, model: str | None, description: str | None,
                  contact: str | None, customer_name: str | None) -> dict[str, Any]:
    if not (description or "").strip():
        raise ApiError.rule("TICKET_FIELDS", "请描述设备出现的情况")
    if not (contact or "").strip() or len(contact.strip()) < 6:       # type: ignore[union-attr]
        raise ApiError.rule("TICKET_CONTACT", "请留可联系到你的电话——查询进度时也要用它核对身份")
    if len(description) > MAX_TEXT_CHARS or any(                       # type: ignore[arg-type]
            len(x or "") > MAX_SHORT_CHARS for x in (device_no, model, contact, customer_name)):
        raise ApiError.rule("TICKET_TOO_LONG", "填的内容太长了，请精简一些再提交")

    # 设备编号可以不填；填了又对得上登记过的设备，就挂到那个客户名下，售后开户时省一步
    customer_no = GUEST_CUSTOMER_NO
    device = (device_no or "").strip()
    if device:
        owner = db.scalar(select(CustomerDevice.customer_no).where(CustomerDevice.device_no == device).limit(1))
        if owner is not None:
            customer_no = owner
    else:
        device = f"型号 {model.strip()}" if model and model.strip() else "未提供"

    text = description.strip()        # type: ignore[union-attr]
    if customer_name and customer_name.strip():
        text = f"[单位：{customer_name.strip()}] {text}"

    ticket = customer.new_ticket(
        db, customer_no=customer_no, device_no=device, description=text, contact=contact.strip(),   # type: ignore[union-attr]
        first=customer.trail_entry("客户（未登录）", TicketStatus.SUBMITTED, "客户经门户提交报修", True))
    write_audit("portal.ticket.create", username="portal-anonymous", target_type="ticket", target_id=ticket.ticket_no,
                detail={"customerNo": customer_no, "deviceNo": device})
    return {"ticketNo": ticket.ticket_no, "createdAt": ticket.created_at}


# ── 查进度 ───────────────────────────────────────────────

def track(db: Session, ticket_no: str | None, contact: str | None) -> dict[str, Any] | None:
    if not (ticket_no or "").strip() or not (contact or "").strip():
        return None
    no = ticket_no.strip()[:MAX_SHORT_CHARS]          # type: ignore[union-attr]
    ticket = db.scalar(select(Ticket).where(Ticket.ticket_no == no))
    given = contact.strip().encode("utf-8")            # type: ignore[union-attr]
    # 单号、联系方式两样都对上才给。两种不对的情况走一样的路、回一样的话
    stored = ticket.contact.encode("utf-8") if ticket is not None else b""
    if ticket is None or not hmac.compare_digest(stored, given):
        write_audit("portal.ticket.track", "Denied", username="portal-anonymous", target_type="ticket", target_id=no)
        return None
    # 只给状态和写给客户的留言；内部的记录（技术判断、备件）不给
    nodes = [{"at": e["at"], "status": e["status"], "message": e["note"] if e["forCustomer"] else None}
             for e in customer.read_trail(ticket)]
    return {"ticketNo": ticket.ticket_no, "status": ticket.status, "deviceNo": ticket.device_no,
            "createdAt": ticket.created_at, "nodes": nodes}
