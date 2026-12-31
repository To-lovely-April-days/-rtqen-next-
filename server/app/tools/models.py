"""工具这块自己的表。

- ``tool_conv`` / ``tool_conv_item``：每条对话的引用编号表（内存里那份的底，见 ``store.py``）。
  老系统是把 RunState 整个和对话存在一起；这里拆成一条一行，每次工具调用只写新增的那几条。
- ``tool_made_file``：工具做出来、已经交给用户的文件记一笔（文件本身存在对话附件那块）。
  「换个配色重做 PPT」要找上一份的每页内容、「接着改这张图」要按文件名找到上一张，靠它。
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class ToolConv(Base):
    """一条对话的编号表的头：编到几号了、第几轮、第几版。"""

    __tablename__ = "tool_conv"

    key: Mapped[str] = mapped_column(Text, primary_key=True)         # 「人:会话编号」
    next_n: Mapped[int] = mapped_column(Integer, default=1)          # 下一条依据编几号
    card_seq: Mapped[int] = mapped_column(Integer, default=0)        # 卡片编到几号
    turn_no: Mapped[int] = mapped_column(Integer, default=0)         # 第几轮（用户每发一句加一）
    version: Mapped[int] = mapped_column(Integer, default=0)         # 每存一次加一；和内存里的不一样就重读
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class ToolConvItem(Base):
    """编号表里的一条：一份依据（kind = e，code = 编号）或一个文档代号（kind = d，code = D1）。"""

    __tablename__ = "tool_conv_item"
    __table_args__ = (Index("ix_tool_conv_item_conv_key_n", "conv_key", "n"),)

    conv_key: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    n: Mapped[int | None] = mapped_column(Integer)                   # 依据的编号（文档代号没有）
    ekey: Mapped[str | None] = mapped_column(Text)                   # 依据的去重键（同一段再查到还是这条）
    data: Mapped[Any] = mapped_column(JSONType)


class ToolMadeFile(Base):
    """工具做出来并交给用户的一个文件。"""

    __tablename__ = "tool_made_file"
    __table_args__ = (Index("ix_tool_made_file_session", "user_id", "session_id", "kind"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    session_id: Mapped[str] = mapped_column(Text)                    # 对话编号（qa_session.id）
    file_id: Mapped[str] = mapped_column(Text)                       # 对话附件那块给的文件编号
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)                          # xlsx / docx / pptx / pdf / csv / dxf / step / png …
    url: Mapped[str] = mapped_column(Text, default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    info: Mapped[Any | None] = mapped_column(JSONType)               # 做 PPT 时的每页内容、出图时的要求……
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
