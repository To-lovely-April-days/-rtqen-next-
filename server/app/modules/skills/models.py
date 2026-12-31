"""技能的表。表名、列名沿用老库（assistant_skill、assistant_skill_version、skill_use）。
本人卸载了哪些技能记在 app_user.skills_off（账号那块的表）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, Index, Integer, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow

# SQLite 只有 INTEGER 的主键才会自己长号
_BigId = BigInteger().with_variant(Integer, "sqlite")


class AssistantSkill(Base):
    __tablename__ = "assistant_skill"
    __table_args__ = (UniqueConstraint("company_id", "code", name="ix_assistant_skill_company_id_code"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    code: Mapped[str] = mapped_column(Text)                    # 英文代号 = goose 技能的 name = 文件夹名
    name: Mapped[str] = mapped_column(Text)                    # 中文名
    category: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)             # 什么时候用。模型只凭这一句决定要不要加载
    body: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(Text, default="own")   # own 自写 / adapted 改编开源 / library 用开源计算库
    license: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default="Draft")  # Draft / Review / Enabled
    roles: Mapped[Any] = mapped_column(JSONType, default=list)  # 给哪些角色用（角色代码）；空 = 所有内部员工
    ref_doc_ids: Mapped[Any] = mapped_column(JSONType, default=list)
    in_menu: Mapped[bool] = mapped_column(Boolean, default=True)  # 出不出现在聊天「＋ → 技能」清单里
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class AssistantSkillVersion(Base):
    """技能的每一版，保存时留底，可回看、可退回。"""

    __tablename__ = "assistant_skill_version"
    __table_args__ = (Index("ix_assistant_skill_version_skill_id_version", "skill_id", "version"),)

    id: Mapped[int] = mapped_column(_BigId, primary_key=True, autoincrement=True)
    skill_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str | None] = mapped_column(Text)
    edited_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    edited_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class SkillUse(Base):
    """一次「加载技能」：哪条回答用了哪个技能哪一版。统计使用次数和「用了它的回答被点没帮上」。"""

    __tablename__ = "skill_use"
    __table_args__ = (Index("ix_skill_use_company_id_at", "company_id", "at"),)

    id: Mapped[int] = mapped_column(_BigId, primary_key=True, autoincrement=True)
    skill_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    message_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version: Mapped[int] = mapped_column(Integer)
    at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
