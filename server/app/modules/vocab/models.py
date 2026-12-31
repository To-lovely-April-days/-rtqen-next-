"""词表的表。表名列名沿用老库（vocab_term）。全公司共用一份，不分公司（老库就是这样）。"""
from __future__ import annotations

import uuid

from sqlalchemy import Boolean, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, new_id


class VocabTerm(Base):
    __tablename__ = "vocab_term"
    __table_args__ = (Index("ix_vocab_term_vocab_key_value", "vocab_key", "value", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    vocab_key: Mapped[str] = mapped_column(Text)        # device_type / doc_category / customer_name / term_domain …
    value: Mapped[str] = mapped_column(Text)
    aliases: Mapped[str | None] = mapped_column(Text)   # 客户简称等别名，用「、」隔开
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
