"""启动时把系统自带的技能（仓库根 skills/<代号>/SKILL.md）放进库。反复跑没关系：只加没有的、换没人改过的。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.modules.skills import service

ORDER = 60          # 在账号（公司要先有）之后


def seed(db: Session) -> None:
    if service.ensure_bundled(db):
        db.commit()
