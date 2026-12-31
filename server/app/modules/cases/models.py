"""故障案例的表。表名、列名沿用老库（fault_case）。

比老库多的列（记知识库那边的编号用；老库是直接往分块表里写，现在分块归知识库管）：
- ``kb_dataset_id`` / ``kb_doc_id`` / ``kb_dirty``：这条案例在「本公司故障案例」那个库里对应的文件；
  ``kb_dirty`` 是「库里改了、知识库那边还没跟上」，后台会补。
- ``shared_kb_dataset_id`` / ``shared_kb_doc_id`` / ``shared_kb_dirty``：总部审核通过后，在「集团共享故障案例」那个库里对应的文件。

``chunk_id`` 是老库的分块编号，现在不用，留着是为了导老数据不用改表。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class CaseSyncStatus:
    LOCAL = "Local"          # 只在本公司生效
    PENDING = "Pending"      # 已提交总部，等审核
    SHARED = "Shared"        # 总部审核通过，进了集团共享库
    REJECTED = "Rejected"    # 总部驳回（原因回传给提交人）
    ALL = ("Local", "Pending", "Shared", "Rejected")


# 总部收到的别家公司的案例没有本地的录入人，录入人这一栏放全零的编号（和老库一样）
NO_USER = uuid.UUID(int=0)


class FaultCase(Base):
    __tablename__ = "fault_case"
    __table_args__ = (
        Index("ix_fault_case_case_no", "case_no", unique=True),
        Index("ix_fault_case_device_model_alarm_code", "device_model", "alarm_code"),
        Index("ix_fault_case_sync_status", "sync_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    case_no: Mapped[str] = mapped_column(Text)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    device_model: Mapped[str] = mapped_column(Text)
    alarm_code: Mapped[str | None] = mapped_column(Text)
    phenomenon: Mapped[str] = mapped_column(Text)
    cause_analysis: Mapped[str] = mapped_column(Text)
    steps: Mapped[str] = mapped_column(Text)
    spare_parts: Mapped[str | None] = mapped_column(Text)
    result: Mapped[str] = mapped_column(Text)
    extra: Mapped[dict | None] = mapped_column(JSONType)                    # 另外加的表单栏，键值都是文字
    sync_status: Mapped[str] = mapped_column(Text, default=CaseSyncStatus.LOCAL)
    chunk_id: Mapped[int | None] = mapped_column(BigInteger().with_variant(Integer, "sqlite"))   # 老库有，现在不用
    source_company: Mapped[str | None] = mapped_column(Text)                # 总部收到的案例是哪家公司交的
    created_by_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    reject_reason: Mapped[str | None] = mapped_column(Text)

    # ── 知识库那边（新加的列）──
    kb_dataset_id: Mapped[str | None] = mapped_column(Text)
    kb_doc_id: Mapped[str | None] = mapped_column(Text)
    kb_dirty: Mapped[bool] = mapped_column(Boolean, default=False)
    shared_kb_dataset_id: Mapped[str | None] = mapped_column(Text)
    shared_kb_doc_id: Mapped[str | None] = mapped_column(Text)
    shared_kb_dirty: Mapped[bool] = mapped_column(Boolean, default=False)

    @property
    def is_received(self) -> bool:
        """是不是总部从别的公司那里收来的（不是这一套自己的人录的）。"""
        return self.created_by_id == NO_USER
