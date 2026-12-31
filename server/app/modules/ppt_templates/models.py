"""PPT 模板库的一套模板，全公司共用。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class PptTemplate(Base):
    __tablename__ = "ppt_template"

    # 系统自带的编号按名字算出来，和 make_ppt 认的是同一个（见 service.built_in_id）
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    slug: Mapped[str] = mapped_column(Text, unique=True)             # 自带的用文件名（不含 .pptx），上传的用随机编号
    name: Mapped[str] = mapped_column(Text)
    tags: Mapped[str] = mapped_column(Text, default="")              # 风格标签，用「,」隔开
    built_in: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    source: Mapped[str] = mapped_column(Text, default="")            # 从哪来的（网址）
    license: Mapped[str] = mapped_column(Text, default="")
    credit: Mapped[str | None] = mapped_column(Text)                 # 做出来的 PPT 最后一页要写的署名（CC BY 要求）
    file_key: Mapped[str | None] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    slides: Mapped[int] = mapped_column(Integer, default=0)
    page_types: Mapped[str] = mapped_column(Text, default="")        # 认出的页面类型，用「,」隔开
    analysis: Mapped[Any | None] = mapped_column(JSONType)           # 每页的分析结果（沙箱里 htppt.analyze 的输出）；自带主题记的是样页版本
    previews: Mapped[int] = mapped_column(Integer, default=0)        # 缩略图有几页（存储里 ppt-templates/{编号}/p{n}.jpg）
    status: Mapped[str] = mapped_column(Text, default="ready")       # ready / failed
    problem: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
