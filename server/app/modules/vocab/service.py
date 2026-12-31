"""词表的增、停、改别名、校验（老系统 VocabService），和客户名单的几件事。"""
from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import new_id
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.vocab.match import customer_name_match, split_aliases
from app.modules.vocab.models import VocabTerm


class VocabKeys:
    DEVICE_TYPE = "device_type"
    DOC_CATEGORY = "doc_category"
    CUSTOMER_NAME = "customer_name"
    TERM_DOMAIN = "term_domain"


_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}")


def row(v: VocabTerm) -> dict[str, Any]:
    return {"id": v.id, "vocabKey": v.vocab_key, "value": v.value, "aliases": v.aliases, "isActive": v.is_active,
            "sortOrder": v.sort_order}


def list_terms(db: Session, key: str) -> list[dict[str, Any]]:
    rows = db.scalars(select(VocabTerm).where(VocabTerm.vocab_key == key)
                      .order_by(VocabTerm.sort_order, VocabTerm.value)).all()
    return [row(v) for v in rows]


def values(db: Session, key: str, active_only: bool = True) -> list[str]:
    q = select(VocabTerm.value).where(VocabTerm.vocab_key == key)
    if active_only:
        q = q.where(VocabTerm.is_active.is_(True))
    return list(db.scalars(q.order_by(VocabTerm.sort_order, VocabTerm.value)).all())


def is_valid(db: Session, key: str, value: str | None) -> bool:
    if value is None:
        return False
    return db.scalar(select(VocabTerm.id).where(VocabTerm.vocab_key == key, VocabTerm.value == value,
                                                VocabTerm.is_active.is_(True)).limit(1)) is not None


def _next_order(db: Session, key: str) -> int:
    top = db.scalar(select(func.max(VocabTerm.sort_order)).where(VocabTerm.vocab_key == key))
    return 0 if top is None else top + 1


def _clean_aliases(aliases: str | None) -> str | None:
    cleaned = "、".join(split_aliases(aliases))
    return cleaned[:500] or None


def add(db: Session, me: CurrentUser, key: str, value: str, aliases: str | None = None) -> uuid.UUID:
    key = (key or "").strip()
    if not _KEY.fullmatch(key):
        raise ApiError.rule("VOCAB_KEY", "词表的名字不对")
    value = (value or "").strip()
    if not value or len(value) > 200:
        raise ApiError.rule("VOCAB_VALUE", "取值不能空，也不能超过 200 个字")
    term = db.scalar(select(VocabTerm).where(VocabTerm.vocab_key == key, VocabTerm.value == value))
    if term is not None:
        if term.is_active:
            raise ApiError.rule("VOCAB_DUP", f"词表 {key} 已有取值「{value}」")
        # 停用过的同名项直接启用，不重复建（老系统这里报重复，停用了就再也加不回来）
        term.is_active = True
        if aliases is not None:
            term.aliases = _clean_aliases(aliases)
    else:
        term = VocabTerm(id=new_id(), vocab_key=key, value=value, aliases=_clean_aliases(aliases),
                         sort_order=_next_order(db, key))
        db.add(term)
    term_id = term.id
    db.commit()
    write_audit("vocab.add", user=me, target_type="vocab_term", target_id=term_id, detail={"vocabKey": key, "value": value})
    return term_id


def disable(db: Session, me: CurrentUser, term_id: uuid.UUID) -> None:
    term = db.get(VocabTerm, term_id)
    if term is None:
        raise ApiError.rule("VOCAB_NOT_FOUND", "词表项不存在")
    term.is_active = False
    detail = {"VocabKey": term.vocab_key, "Value": term.value}
    db.commit()
    write_audit("vocab.disable", user=me, target_type="vocab_term", target_id=term_id, detail=detail)


def update_aliases(db: Session, me: CurrentUser, term_id: uuid.UUID, aliases: str | None) -> None:
    term = db.get(VocabTerm, term_id)
    if term is None:
        raise ApiError.rule("VOCAB_NOT_FOUND", "这个取值不存在")
    term.aliases = _clean_aliases(aliases)
    detail = {"VocabKey": term.vocab_key, "Value": term.value, "aliases": term.aliases}
    db.commit()
    write_audit("vocab.aliases", user=me, target_type="vocab_term", target_id=term_id, detail=detail)


# ── 客户名单 ─────────────────────────────────────────────

def match_customer(db: Session, name: str | None) -> dict[str, Any]:
    """核对一个客户名：名单里有没有；没有的话最多给 3 个相近的。名单本身不给。"""
    rows = db.execute(select(VocabTerm.value, VocabTerm.aliases).where(
        VocabTerm.vocab_key == VocabKeys.CUSTOMER_NAME, VocabTerm.is_active.is_(True))).all()
    exact, similar = customer_name_match(name, [(r[0], r[1]) for r in rows])
    return {"exact": exact, "similar": similar}


def _approved_request_names(db: Session, me: CurrentUser | None) -> list[str]:
    """组织那块「已通过的新增客户申请」里的名字（词表接上之前，那张表就是客户名单）。"""
    try:
        from app.modules.org.models import CustomerRequest, CustomerRequestStatus
    except ImportError:
        return []
    q = select(CustomerRequest.final_name, CustomerRequest.name).where(CustomerRequest.status == CustomerRequestStatus.APPROVED)
    if me is not None:
        q = q.where(CustomerRequest.company_id == me.company_id)
    return [n for n in ((final or name or "").strip() for final, name in db.execute(q.order_by(CustomerRequest.requested_at)).all()) if n]


def customer_names(db: Session, me: CurrentUser | None = None) -> list[str]:
    """名单里在用的客户名（给组织那块的客户名单用）。

    已通过的新增客户申请里、词表里压根没有的名字也算上：正常情况下申请一通过就进了词表，这一步什么都不会多出来；
    只有词表接上之前批的那些才靠它（启动时会补进词表，这里是兜底）。词表里停用了的不会因此又冒出来。"""
    names = values(db, VocabKeys.CUSTOMER_NAME)
    extra = _approved_request_names(db, me)
    if extra:
        known = set(values(db, VocabKeys.CUSTOMER_NAME, active_only=False))
        for n in extra:
            if n not in known:
                known.add(n)
                names.append(n)
    return names


def add_customer(db: Session, me: CurrentUser | None, name: str) -> None:
    """加进客户名单：停用过的同名项直接启用，不重复建。不提交（调用的地方一起提交）。"""
    name = (name or "").strip()
    if not name:
        return
    term = db.scalar(select(VocabTerm).where(VocabTerm.vocab_key == VocabKeys.CUSTOMER_NAME, VocabTerm.value == name))
    if term is not None:
        term.is_active = True
        return
    db.add(VocabTerm(id=new_id(), vocab_key=VocabKeys.CUSTOMER_NAME, value=name,
                     sort_order=_next_order(db, VocabKeys.CUSTOMER_NAME)))
    db.flush()


def rename_customer(db: Session, me: CurrentUser | None, old: str, new: str, requested_by_id: uuid.UUID) -> None:
    """新增客户的申请通过时改了名：申请人这段时间用旧名交的文件，客户名跟着改过来。不提交。"""
    try:
        from app.modules.documents.models import DocMetadata, Document
    except ImportError:
        return
    metas = db.scalars(select(DocMetadata).join(Document, Document.id == DocMetadata.document_id).where(
        DocMetadata.customer_name == old, Document.uploaded_by_id == requested_by_id)).all()
    for m in metas:
        m.customer_name = new


def sensitive_terms(db: Session, user: CurrentUser) -> tuple[list[str], list[str]]:
    """出外网前要隐去的词：客户名单里的全部客户名和它们的简称（别名那一栏；停用的也算，停用不等于可以外传）。
    老系统全称、简称都隐。不满两个字的简称隐的时候不算（太短，会把不相干的字也盖掉）。"""
    rows = db.execute(select(VocabTerm.value, VocabTerm.aliases).where(VocabTerm.vocab_key == VocabKeys.CUSTOMER_NAME)
                      .order_by(VocabTerm.sort_order, VocabTerm.value)).all()
    names = [v for v, _ in rows]
    for _, aliases in rows:
        for a in split_aliases(aliases):
            if a not in names:
                names.append(a)
    return names + [n for n in _approved_request_names(db, None) if n not in names], []
