"""对话附件和助手做的文件。表名、列名沿用老库（chat_attachment、made_file）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class ChatAttachment(Base):
    """对话里传的文件：只在这条对话（或这个项目）里当资料用，不进知识库，密级按内部。"""

    __tablename__ = "chat_attachment"
    __table_args__ = (Index("ix_chat_attachment_uploader_id_qa_session_id", "uploader_id", "qa_session_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    uploader_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # 绑定的对话；空 = 已上传、还没随问题发出（或者是项目资料）
    qa_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    # 项目资料：属于哪个项目（项目里的每个对话都能读）。和 qa_session_id 二选一
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    file_name: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(Text, default="application/octet-stream")
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    file_key: Mapped[str] = mapped_column(Text)
    classification: Mapped[str] = mapped_column(Text, default="Internal")
    # Queued / Parsing / Parsed / Failed / Waiting
    status: Mapped[str] = mapped_column(Text, default="Queued")
    error: Mapped[str | None] = mapped_column(Text)
    # [{seq, section, page, text}]
    chunks: Mapped[Any | None] = mapped_column(JSONType)
    char_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    next_attempt_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    parsed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class MadeFile(Base):
    """助手做的文件（Excel、Word、PPT、PDF、图、三维模型……）。只有让助手做的那个人能下；过了保留期删文件。"""

    __tablename__ = "made_file"
    __table_args__ = (Index("ix_made_file_user_id_session_id", "user_id", "session_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    message_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)      # 做出这份文件的那条回答
    file_name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)                         # xlsx / docx / pptx / pdf / csv / png / dxf / step …
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    file_key: Mapped[str | None] = mapped_column(Text)              # 检查没过、或过了保留期删掉了的为空
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    problems: Mapped[str | None] = mapped_column(Text)              # 检查发现的问题，一行一条
    info: Mapped[Any | None] = mapped_column(JSONType)              # 检查给的信息（工作表数、页数……）
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)
