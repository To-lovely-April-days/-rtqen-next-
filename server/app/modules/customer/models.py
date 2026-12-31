"""报修工单和客户设备的表。表名、列名沿用老库（ticket、customer_device）。"""
from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import Date, Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class TicketStatus:
    SUBMITTED = "Submitted"      # 已提交
    ASSIGNED = "Assigned"        # 已受理（指派了人）
    IN_PROGRESS = "InProgress"   # 处理中
    RESOLVED = "Resolved"        # 已解决
    CLOSED = "Closed"            # 已关闭
    ALL = ("Submitted", "Assigned", "InProgress", "Resolved", "Closed")


# 没登录的人从门户报的修，又对不上哪个客户时，客户编号记这个
GUEST_CUSTOMER_NO = "GUEST"


class Ticket(Base):
    """报修工单：最简单的流转（提交 → 指派 → 处理 → 解决 → 关闭），不管派工调度和备件。"""

    __tablename__ = "ticket"
    __table_args__ = (
        Index("ix_ticket_ticket_no", "ticket_no", unique=True),
        Index("ix_ticket_customer_no", "customer_no"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    ticket_no: Mapped[str] = mapped_column(Text)
    customer_no: Mapped[str] = mapped_column(Text)
    device_no: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    contact: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default=TicketStatus.SUBMITTED)
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # 处理过程，一个数组。每项的键照老库写成首字母大写：At / By / Status / Note / ForCustomer
    updates: Mapped[list | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class CustomerDevice(Base):
    """客户名下的设备（客户登录后「我的设备」看的就是这张表里客户编号是他的那些）。"""

    __tablename__ = "customer_device"
    __table_args__ = (Index("ix_customer_device_customer_no_device_no", "customer_no", "device_no", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    customer_no: Mapped[str] = mapped_column(Text)
    device_no: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    project_no: Mapped[str | None] = mapped_column(Text)
    delivered_at: Mapped[date | None] = mapped_column(Date)
