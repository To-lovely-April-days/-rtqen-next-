"""组织这块自己的表：自己注册、新增客户申请。表名列名沿用老库。
部门、职位、账号、运行参数、操作记录的表在账号那块（app.modules.accounts.models），这里不重复定义。"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UtcDateTime, new_id, utcnow


class SignupStatus:
    PENDING = "Pending"
    APPROVED = "Approved"
    REJECTED = "Rejected"


class CustomerRequestStatus:
    PENDING = "Pending"
    APPROVED = "Approved"
    REJECTED = "Rejected"


class Signup(Base):
    """员工自己提交的注册：审批通过才建账号（建之前不能登录）；驳回写原因，改了能用同一个账号名重新提交。"""

    __tablename__ = "signup"
    __table_args__ = (Index("ix_signup_company_id_status", "company_id", "status"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    username: Mapped[str] = mapped_column(Text, index=True)
    display_name: Mapped[str] = mapped_column(Text)
    employee_no: Mapped[str | None] = mapped_column(Text)
    password_hash: Mapped[str] = mapped_column(Text)
    position_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text, default=SignupStatus.PENDING)
    note: Mapped[str | None] = mapped_column(Text)           # 驳回原因
    submitted_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # 通过后建的账号


class CustomerRequest(Base):
    """新增客户申请：客户名单里没有这个客户，提给部门主管确认；通过后进客户名单。"""

    __tablename__ = "customer_request"
    __table_args__ = (Index("ix_customer_request_company_id_status", "company_id", "status"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    requested_by_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    requested_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    status: Mapped[str] = mapped_column(Text, default=CustomerRequestStatus.PENDING)
    final_name: Mapped[str | None] = mapped_column(Text)     # 主管改名后通过时的最终名称；否则同 name
    review_note: Mapped[str | None] = mapped_column(Text)
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
