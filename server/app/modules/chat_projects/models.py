"""对话的「项目」。表名、列名沿用老库（chat_project）。项目资料是 chat_attachment 里 project_id 有值的行。"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UtcDateTime, new_id, utcnow


class ChatProject(Base):
    __tablename__ = "chat_project"
    __table_args__ = (Index("ix_chat_project_owner_id_updated_at", "owner_id", "updated_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)      # 项目说明：每次在这个项目里提问，助手都先看这段
    ledger_no: Mapped[str | None] = mapped_column(Text)        # 关联的台账项目号（只读引用，不改台账）
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(UtcDateTime)   # 归档了就不在侧栏里显示；对话和资料都还在
