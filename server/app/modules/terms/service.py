"""术语表的增、批量导入、提交补充、确认 / 驳回（老系统 TermService）。"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.terms.models import Term, TermStatus

MAX_IMPORT = 5000
LIST_LIMIT = 2000


def row(t: Term) -> dict[str, Any]:
    return {"id": t.id, "domain": t.domain, "zh": t.zh, "en": t.en, "note": t.note, "status": t.status,
            "submittedBy": t.submitted_by, "createdAt": t.created_at}


def list_terms(db: Session, domain: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    q = select(Term)
    if domain and domain.strip():
        q = q.where(Term.domain == domain)
    if status and status.strip():
        # 大小写不论；不认识的状态当没给（和老系统一样）
        match = next((s for s in TermStatus.ALL if s.lower() == status.strip().lower()), None)
        if match is not None:
            q = q.where(Term.status == match)
    return [row(t) for t in db.scalars(q.order_by(Term.domain, Term.zh).limit(LIST_LIMIT)).all()]


def approved_terms(db: Session, domain: str | None = None) -> list[dict[str, str]]:
    """已确认的对照：``[{"zh", "en", "domain"}]``。翻译时带给模型用。"""
    q = select(Term.zh, Term.en, Term.domain).where(Term.status == TermStatus.APPROVED)
    if domain and domain.strip():
        q = q.where(Term.domain == domain)
    return [{"zh": r[0], "en": r[1], "domain": r[2]} for r in db.execute(q.order_by(Term.domain, Term.zh)).all()]


def _clean(domain: str | None, zh: str | None, en: str | None, note: str | None) -> tuple[str, str, str, str | None]:
    domain, zh, en = (domain or "").strip(), (zh or "").strip(), (en or "").strip()
    if not domain:
        raise ApiError.rule("TERM_DOMAIN_REQUIRED", "术语领域必填")
    if not zh or not en:
        raise ApiError.rule("TERM_PAIR_REQUIRED", "中文与英文对照都必填")
    return domain, zh, en, note


def _exists(db: Session, domain: str, zh: str, en: str) -> bool:
    return db.scalar(select(Term.id).where(Term.domain == domain, Term.zh == zh, Term.en == en,
                                           Term.status != TermStatus.REJECTED).limit(1)) is not None


def _log(action: str, me: CurrentUser, term_id: uuid.UUID, domain: str, zh: str, en: str, status: str) -> None:
    write_audit(action, user=me, target_type="term", target_id=term_id,
                detail={"Domain": domain, "Zh": zh, "En": en, "status": status})


def add(db: Session, me: CurrentUser, domain: str | None, zh: str | None, en: str | None, note: str | None = None) -> uuid.UUID:
    domain, zh, en, note = _clean(domain, zh, en, note)
    if _exists(db, domain, zh, en):
        raise ApiError.rule("TERM_DUP", f"术语「{zh} / {en}」已存在")
    term = Term(id=new_id(), domain=domain, zh=zh, en=en, note=note, status=TermStatus.APPROVED, approved_by=me.id,
                created_at=utcnow())
    db.add(term)
    term_id = term.id
    db.commit()
    _log("term.add", me, term_id, domain, zh, en, TermStatus.APPROVED)
    return term_id


def import_rows(db: Session, me: CurrentUser, rows: list[dict[str, Any]]) -> int:
    if len(rows) > MAX_IMPORT:
        raise ApiError.rule("TERM_IMPORT_TOO_LARGE", "单次最多导入 5000 条")
    cleaned = [_clean(r.get("domain"), r.get("zh"), r.get("en"), r.get("note")) for r in rows]   # 有一条不对就整批不导
    have = {(d, z, e) for d, z, e in db.execute(
        select(Term.domain, Term.zh, Term.en).where(Term.status != TermStatus.REJECTED)).all()}
    imported = 0
    now = utcnow()
    for domain, zh, en, note in cleaned:
        if (domain, zh, en) in have:
            continue   # 重复的对照跳过（这一批里自己重复的也只留一条）
        have.add((domain, zh, en))
        db.add(Term(id=new_id(), domain=domain, zh=zh, en=en, note=note, status=TermStatus.APPROVED, approved_by=me.id,
                    created_at=now))
        imported += 1
    db.commit()
    write_audit("term.import", user=me, detail={"requested": len(rows), "imported": imported})
    return imported


def suggest(db: Session, me: CurrentUser, domain: str | None, zh: str | None, en: str | None, note: str | None = None) -> uuid.UUID:
    domain, zh, en, note = _clean(domain, zh, en, note)
    if _exists(db, domain, zh, en):
        raise ApiError.rule("TERM_DUP", "同样的对照已在术语表中")
    term = Term(id=new_id(), domain=domain, zh=zh, en=en, note=note, status=TermStatus.PENDING, submitted_by=me.id,
                created_at=utcnow())
    db.add(term)
    term_id = term.id
    db.commit()
    _log("term.suggest", me, term_id, domain, zh, en, TermStatus.PENDING)
    return term_id


def _decide(db: Session, me: CurrentUser, term_id: uuid.UUID, status: str, action: str) -> None:
    term = db.get(Term, term_id)
    if term is None:
        raise ApiError.rule("TERM_NOT_FOUND", "术语不存在")
    term.status = status
    term.approved_by = me.id
    domain, zh, en = term.domain, term.zh, term.en
    db.commit()
    _log(action, me, term_id, domain, zh, en, status)


def approve(db: Session, me: CurrentUser, term_id: uuid.UUID) -> None:
    _decide(db, me, term_id, TermStatus.APPROVED, "term.approve")


def reject(db: Session, me: CurrentUser, term_id: uuid.UUID) -> None:
    _decide(db, me, term_id, TermStatus.REJECTED, "term.reject")
