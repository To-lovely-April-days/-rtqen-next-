"""自我改进的表。表名、列名沿用老库（improvement）。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow


class ImprovementStatus:
    PROPOSED = "Proposed"      # 提了，等着试
    TESTING = "Testing"        # 正在拿测试题试
    READY = "Ready"            # 试过了，等管理员定
    ADOPTED = "Adopted"
    REJECTED = "Rejected"
    REVERTED = "Reverted"
    FAILED = "Failed"          # 试的时候出错了（可以再试）


# 还没定的
PENDING = (ImprovementStatus.PROPOSED, ImprovementStatus.TESTING, ImprovementStatus.READY, ImprovementStatus.FAILED)
# 现在能采用、能改了再测的
DECIDABLE = (ImprovementStatus.PROPOSED, ImprovementStatus.READY, ImprovementStatus.FAILED)


class Improvement(Base):
    """一条「改法」：系统从答错的题里找原因、提的（别名 / 技能 / 公司规则 / 记忆），先拿测试题在不上线的情况下试一遍，
    再等管理员定：采用才上线，随时能撤回。采用时那道错题存成测试题，以后改别的也拿它来测。

    JSON 列里的键是 camelCase（和老库存的一样）。"""

    __tablename__ = "improvement"
    __table_args__ = (
        Index("ix_improvement_company_id_created_at", "company_id", "created_at"),
        Index("ix_improvement_company_id_status", "company_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    code: Mapped[str] = mapped_column(Text)                         # 编号 E-001…，界面上和改动记录里用
    type: Mapped[str] = mapped_column(Text)                         # alias / skill / rule / memory
    title: Mapped[str] = mapped_column(Text)                        # 一句话：改什么
    # 要改的内容：别名 {value, aliases}；技能 {skillId, skillName, add}；规则 {text}；记忆 {userId, userName, kind, text}
    change: Mapped[Any] = mapped_column(JSONType)
    before: Mapped[Any | None] = mapped_column(JSONType)            # 上线前的样子，撤回时照着恢复
    diagnosis: Mapped[str | None] = mapped_column(Text)             # 系统判断：错在哪一步、为什么
    category: Mapped[str | None] = mapped_column(Text)              # 和「回答质量」的「错在哪一步」一致
    evidence: Mapped[Any | None] = mapped_column(JSONType)          # 判断的依据（一句一条）
    issue_ids: Mapped[list[str]] = mapped_column(JSONType, default=list)     # 从哪几条错题来
    expect_doc: Mapped[str | None] = mapped_column(Text)            # 应该查到的资料、答案要点（采用时存成测试题用）
    expect_point: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default=ImprovementStatus.PROPOSED)
    test: Mapped[Any | None] = mapped_column(JSONType)              # 试的结果
    error: Mapped[str | None] = mapped_column(Text)
    auto: Mapped[bool] = mapped_column(Boolean, default=False)      # 按「自动程度」自动上线的
    eval_question_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    tested_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    decided_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    reverted_at: Mapped[datetime | None] = mapped_column(UtcDateTime)

    def issue_uuids(self) -> list[uuid.UUID]:
        return [uuid.UUID(str(i)) for i in self.issue_ids or []]
