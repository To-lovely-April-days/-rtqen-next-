"""第一次启动时放进三个资料库（和老系统 Seeder 一样）：本公司私有库、对外公开库、集团共享库。已经有库就不动。"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import new_id, utcnow
from app.modules.accounts.models import Company
from app.modules.documents.enums import ChunkStrategy, KbTier
from app.modules.documents.models import KnowledgeBase

ORDER = 20


def seed(db: Session) -> None:
    if db.scalar(select(KnowledgeBase.id).limit(1)) is not None:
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
                      default_chunk_strategy=ChunkStrategy.GENERAL, description="总部下发，本地只读",
                      created_at=now),
    ])
    db.commit()
