"""项目台账的表。表名列名沿用老库（project），主键是项目编号。"""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Index, Integer, Numeric, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UtcDateTime, utcnow


class DeliveryStatus:
    IN_PROGRESS = "InProgress"
    DELIVERED = "Delivered"
    CLOSED = "Closed"
    ALL = ("InProgress", "Delivered", "Closed")
    LABELS = {"InProgress": "进行中", "Delivered": "已交付", "Closed": "已结项"}


class Project(Base):
    __tablename__ = "project"
    __table_args__ = (Index("ix_project_customer_name_year_device_type", "customer_name", "year", "device_type"),)

    project_no: Mapped[str] = mapped_column(String(64), primary_key=True)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    customer_name: Mapped[str] = mapped_column(Text)
    year: Mapped[int] = mapped_column(Integer)
    device_type: Mapped[str] = mapped_column(Text)
    device_model: Mapped[str | None] = mapped_column(Text)
    spec_params: Mapped[str | None] = mapped_column(Text)                       # 规模参数：容积、通道数、功率等关键规格
    contract_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))     # 合同金额，机密：按字段裁剪，不是按行
    delivery_status: Mapped[str | None] = mapped_column(Text)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    doc_path: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
