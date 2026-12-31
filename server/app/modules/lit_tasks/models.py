"""文献任务的表（表名、列名沿用老库 lit_task）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class LitTaskStatus:
    QUEUED = "Queued"        # 排着，等前面的做完
    RUNNING = "Running"
    STOPPING = "Stopping"    # 用户点了「停下」：先把已经读到的整理出来再结束
    DONE = "Done"
    FAILED = "Failed"
    ACTIVE = ("Queued", "Running", "Stopping")


class LitTask(Base):
    """文献任务：要汇总很多篇论文、专利的问题，在后台单独跑（检索 → 筛选 → 下全文 → 读全文 → 整理）。
    关掉页面也接着跑；做完往发起的那条对话里加一条回答（结论、条件范围、对比表、文件）。
    范围（查什么、关键词、查多少）用户在对话里的卡片上确认过才开始。"""

    __tablename__ = "lit_task"
    __table_args__ = (
        Index("ix_lit_task_session_id", "session_id"),
        Index("ix_lit_task_status_created_at", "status", "created_at"),
        Index("ix_lit_task_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid)                 # 发起的那条对话；做完的回答加在这里
    offer_message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)    # 出「要不要开文献任务」卡片的那条回答
    title: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default=LitTaskStatus.QUEUED)
    spec: Mapped[Any] = mapped_column(JSONType)                         # 范围：查什么、关键词、去哪查、查多少、对比哪几项、交什么
    progress: Mapped[Any | None] = mapped_column(JSONType)              # 进度：在哪一段、各段数字、刚才在做的几行、每篇的情况
    result_message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)   # 做完的回答
    error: Mapped[str | None] = mapped_column(Text)                     # 没做成的原因
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
