"""对话这块的表。表名、列名沿用老库（qa_session、qa_message）。

聊天内容以 goose 存的为准；这里记的是：对话是谁的、标题、归哪个项目、用的哪个智能体和技能、goose 会话编号，
以及每一轮回答当时界面上看到的样子（payload），打开历史、点「有帮助 / 没帮上」、后台看回答质量都靠它。

比老库多的几列（都可空，导老数据不受影响）：``goose_session_id``、``agent_code``、``skill_code``、``local_*`` 三列。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class QaSession(Base):
    """一条对话。"""

    __tablename__ = "qa_session"
    __table_args__ = (Index("ix_qa_session_user_id_updated_at", "user_id", "updated_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    title: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    # 归在哪个项目里（可空）
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    # 本人在侧栏删掉的时间：自己的列表里不再显示；问答记录留着（回答质量、审计还要用）
    hidden_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # ── 新加的 ──
    goose_session_id: Mapped[str | None] = mapped_column(Text)      # goose 那边的会话编号
    agent_code: Mapped[str | None] = mapped_column(Text)            # 从哪个智能体开的
    skill_code: Mapped[str | None] = mapped_column(Text)            # 最近一问点名用的技能
    # 在同事自己电脑上跑的对话：哪台电脑、哪个文件夹。建的时候写好，以后不改；空 = 在服务器上跑
    local_device_id: Mapped[str | None] = mapped_column(Text)
    local_device_name: Mapped[str | None] = mapped_column(Text)
    local_folder: Mapped[str | None] = mapped_column(Text)

    messages: Mapped[list["QaMessage"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", passive_deletes=True, order_by="QaMessage.at")


class QaMessage(Base):
    """一轮问答：问的话、回答、这一轮界面上长出来的东西（payload）、本人的反馈。"""

    __tablename__ = "qa_message"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("qa_session.id", ondelete="CASCADE"), index=True)
    question: Mapped[str] = mapped_column(Text)
    rewritten_query: Mapped[str | None] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    no_result_hints: Mapped[str | None] = mapped_column(Text)
    sources: Mapped[Any | None] = mapped_column(JSONType)
    payload: Mapped[Any | None] = mapped_column(JSONType)
    helpful: Mapped[bool | None] = mapped_column(Boolean)
    feedback_reason: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)

    session: Mapped[QaSession] = relationship(back_populates="messages")
