"""第一次启动放进去的词表（和老系统 Seeder 一样）：文档类别、设备类型。客户名单是空的，由人维护。"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.db import new_id
from app.modules.vocab.models import VocabTerm
from app.modules.vocab.service import VocabKeys

ORDER = 30

DOC_CATEGORIES = ("方案", "合同", "报价", "图纸", "交付报告", "故障记录", "手册", "资料", "技术协议")
DEVICE_TYPES = ("反应釜", "光化学反应仪", "平行合成仪", "旋转蒸发仪", "真空干燥箱")
# 后来加的取值：老库里没有就补上（已经有的不动）
ADDED = ((VocabKeys.DOC_CATEGORY, "技术协议"), (VocabKeys.DOC_CATEGORY, "标准规范"))


def _ensure(db: Session, key: str, value: str) -> None:
    if db.scalar(select(VocabTerm.id).where(VocabTerm.vocab_key == key, VocabTerm.value == value)) is not None:
        return
    top = db.scalar(select(func.max(VocabTerm.sort_order)).where(VocabTerm.vocab_key == key))
    db.add(VocabTerm(id=new_id(), vocab_key=key, value=value, sort_order=0 if top is None else top + 1))
    db.flush()


def _backfill_customers(db: Session) -> None:
    """词表这块接上之前，组织那块把「已通过的新增客户申请」当客户名单用；把那些名字补进词表，免得接上后名单变空。"""
    try:
        from app.modules.org.models import CustomerRequest, CustomerRequestStatus
    except ImportError:
        return
    rows = db.execute(select(CustomerRequest.final_name, CustomerRequest.name).where(
        CustomerRequest.status == CustomerRequestStatus.APPROVED).order_by(CustomerRequest.requested_at)).all()
    for final, name in rows:
        n = (final or name or "").strip()
        if n:
            _ensure(db, VocabKeys.CUSTOMER_NAME, n)


def seed(db: Session) -> None:
    if db.scalar(select(VocabTerm.id).limit(1)) is None:
        for i, v in enumerate(DOC_CATEGORIES):
            db.add(VocabTerm(id=new_id(), vocab_key=VocabKeys.DOC_CATEGORY, value=v, sort_order=i))
        for i, v in enumerate(DEVICE_TYPES):
            db.add(VocabTerm(id=new_id(), vocab_key=VocabKeys.DEVICE_TYPE, value=v, sort_order=i))
        db.flush()
    for key, value in ADDED:
        _ensure(db, key, value)
    _backfill_customers(db)
    db.commit()
