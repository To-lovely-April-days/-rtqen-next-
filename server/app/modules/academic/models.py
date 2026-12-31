"""「学术发现」的表（表名、列名沿用老库 academic_sub、paper_mark）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class AcademicSub(Base):
    """「我的订阅」里的一条：期刊、学者或关键词（论文库 OpenAlex 里的）。只管本人。"""

    __tablename__ = "academic_sub"
    __table_args__ = (Index("ix_academic_sub_user_id_kind_lang_key", "user_id", "kind", "lang", "key", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)        # journal 期刊 / author 学者 / keyword 关键词
    lang: Mapped[str] = mapped_column(Text)        # en 英文 / zh 中文。学者不分，记 en
    key: Mapped[str] = mapped_column(Text)         # 期刊、学者是 OpenAlex 编号（S… / A…），关键词是词本身
    name: Mapped[str] = mapped_column(Text)        # 显示的名字
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class PaperMark(Base):
    """对一篇论文的收藏或点赞。收藏只给本人看（「我的收藏」）；点赞按公司算个数，卡片上显示同事点过几次。"""

    __tablename__ = "paper_mark"
    __table_args__ = (
        Index("ix_paper_mark_company_id_work_id_kind", "company_id", "work_id", "kind"),
        Index("ix_paper_mark_user_id_kind_created_at", "user_id", "kind", "created_at"),
        Index("ix_paper_mark_user_id_work_id_kind", "user_id", "work_id", "kind", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    work_id: Mapped[str] = mapped_column(Text)     # OpenAlex 论文编号（W…），或期刊官网取来的（C…）
    kind: Mapped[str] = mapped_column(Text)        # fav 收藏 / like 点赞
    title: Mapped[str] = mapped_column(Text)
    # 收藏时那张卡片的内容，「我的收藏」直接拿它显示，不用再去论文库查
    card: Mapped[Any | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
