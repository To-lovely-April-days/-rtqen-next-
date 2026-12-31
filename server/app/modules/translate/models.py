"""翻译任务：整份翻译的一次结果（译文存在原件存储里）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class TranslationTask(Base):
    __tablename__ = "translation_task"
    __table_args__ = (Index("ix_translation_task_user_id_created_at", "user_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    source_file_name: Mapped[str] = mapped_column(Text)
    direction: Mapped[str] = mapped_column(Text)                     # zh2en / en2zh
    term_domain: Mapped[str | None] = mapped_column(Text)
    output_file_key: Mapped[str] = mapped_column(Text)
    report: Mapped[Any | None] = mapped_column(JSONType)             # 回填报告：段落数、译出数、没法回填的清单
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
