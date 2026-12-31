"""长期记忆。表名、列名沿用老库（user_memory）。开关在 app_user.memory_off 上（账号那块的表）。"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UtcDateTime, new_id, utcnow


class UserMemory(Base):
    __tablename__ = "user_memory"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    kind: Mapped[str] = mapped_column(Text)            # 偏好 / 工作 / 客户
    text: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)          # chat：对话里助手记下的；manual：本人在个人中心加的
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
