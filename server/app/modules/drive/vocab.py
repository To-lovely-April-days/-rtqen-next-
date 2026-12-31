"""猜资料类型、客户、设备时用的词表：直接读词表那块（app/modules/vocab，/api/vocab 管的就是它），只认启用中的。

和老系统一样（DriveService 用 IVocabService）：管理员在词表里加的资料类型，这里立刻能选、能猜；停用的不再认。
key 是 ``doc_category`` / ``device_type`` / ``customer_name``。

``register_source`` 只给测试用：登记以后用登记的，不读库。
词表那块整个不在（没装这个模块）时才退回老系统初始化时放的那几个，客户用组织那块的客户名单。
"""
from __future__ import annotations

import importlib
import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser

log = logging.getLogger("rtqen.drive.vocab")

DOC_CATEGORY = "doc_category"
DEVICE_TYPE = "device_type"
CUSTOMER_NAME = "customer_name"

# 老系统 Seeder 放进词表的资料类型
DEFAULT_CATEGORIES = ("方案", "合同", "报价", "图纸", "交付报告", "故障记录", "手册", "资料", "技术协议", "标准规范")
DEFAULT_DEVICE = "通用"
UNKNOWN_CUSTOMER = "未注明客户"

Source = Callable[[Session, CurrentUser, str], list[tuple[str, str | None]]]
_source: Source | None = None


def register_source(fn: Source | None) -> None:
    """登记词表的来源；给 None 是拿掉（测试用）。"""
    global _source
    _source = fn


def has_source() -> bool:
    return _source is not None


def terms(db: Session, me: CurrentUser, key: str) -> list[tuple[str, str | None]]:
    """某个词表里启用中的取值和别名。"""
    if _source is not None:
        return [(str(v), a) for v, a in _source(db, me, key)]
    real = _from_vocab(db, key)
    if real is not None:
        return real
    if key == DOC_CATEGORY:
        return [(c, None) for c in DEFAULT_CATEGORIES]
    if key == DEVICE_TYPE:
        return [(DEFAULT_DEVICE, None)]
    if key == CUSTOMER_NAME:
        return [(n, None) for n in _org_customers(db, me)]
    return []


def _from_vocab(db: Session, key: str) -> list[tuple[str, str | None]] | None:
    """词表那块里这个词表启用中的取值和别名（按词表的顺序）。词表那块不在返回 None。"""
    try:
        models: Any = importlib.import_module("app.modules.vocab.models")
    except ImportError:
        return None
    term = models.VocabTerm
    rows = db.execute(select(term.value, term.aliases).where(term.vocab_key == key, term.is_active.is_(True))
                      .order_by(term.sort_order, term.value)).all()
    return [(str(v), a) for v, a in rows]


def _org_customers(db: Session, me: CurrentUser) -> list[str]:
    try:
        org: Any = importlib.import_module("app.modules.org.service")
        return list(org.customer_names(db, me))
    except Exception:  # noqa: BLE001 名单拿不到不挡上传，客户就记「未注明客户」
        log.debug("客户名单没拿到", exc_info=True)
        return []


def is_valid(db: Session, me: CurrentUser, key: str, value: str) -> bool:
    return any(v == value for v, _ in terms(db, me, key))
