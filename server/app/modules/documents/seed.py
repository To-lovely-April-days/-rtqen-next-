"""第一次启动时放进三个资料库（和老系统 Seeder 一样）：本公司私有库、对外公开库、集团共享库。已经有库就不动
（只把「集团共享库」那句默认说明和这一套是不是总部对上，管理员自己写的说明不碰）。"""
from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import new_id, utcnow
from app.modules.accounts.models import Company
from app.modules.documents.enums import ChunkStrategy, KbTier
from app.modules.documents.models import KnowledgeBase

ORDER = 20

# 「集团共享库」的默认说明：总部直接在这里管，公司那一套只能看
SHARED_AT_HQ = "全公司共用，在这里直接维护"
SHARED_FROM_HQ = "总部下发，本地只读"
_SHARED_DEFAULTS = (SHARED_AT_HQ, SHARED_FROM_HQ, "总部下发，本地只读（FR-2.2 单向覆盖）")


def seed(db: Session) -> None:
    shared_note = SHARED_AT_HQ if settings.is_headquarters else SHARED_FROM_HQ
    if db.scalar(select(KnowledgeBase.id).limit(1)) is not None:
        stale = [d for d in _SHARED_DEFAULTS if d != shared_note]
        db.execute(update(KnowledgeBase).where(
            KnowledgeBase.tier == KbTier.SHARED, KnowledgeBase.description.in_(stale)).values(description=shared_note))
        db.commit()
        return
    company = db.scalars(select(Company).order_by(Company.created_at)).first()
    if company is None:
        return
    now = utcnow()
    db.add_all([
        KnowledgeBase(id=new_id(), name="本公司私有库", tier=KbTier.PRIVATE, company_id=company.id,
                      default_chunk_strategy=ChunkStrategy.GENERAL, created_at=now),
        KnowledgeBase(id=new_id(), name="对外公开库", tier=KbTier.PUBLIC, company_id=company.id,
                      default_chunk_strategy=ChunkStrategy.GENERAL, description="仅承载审定发布的副本",
                      created_at=now),
        KnowledgeBase(id=new_id(), name="集团共享库", tier=KbTier.SHARED, company_id=None,
                      default_chunk_strategy=ChunkStrategy.GENERAL, description=shared_note,
                      created_at=now),
    ])
    db.commit()
