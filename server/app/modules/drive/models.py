"""资料夹这块的表。表名、列名沿用老库（doc_folder、sync_log）。文件本身记在 document 表上（资料那块）。"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class DocFolder(Base):
    """员工资料夹里的一个文件夹。parent_id 空的是最外层。"""

    __tablename__ = "doc_folder"
    __table_args__ = (Index("ix_doc_folder_owner_id_parent_id", "owner_id", "parent_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class SyncLog(Base):
    """同步记录。kind：shared_pull（从总部拉共享库）等。上一次成功的时间就是下一次增量的起点。"""

    __tablename__ = "sync_log"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    kind: Mapped[str] = mapped_column(Text)
    batch_no: Mapped[str] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    ok: Mapped[bool | None] = mapped_column(Boolean)
    detail: Mapped[dict | None] = mapped_column(JSONType)
