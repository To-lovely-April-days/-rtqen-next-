"""总部审核故障案例（老系统 CaseReviewService）。只在「总部」那一套上能用（``NODE_IS_HEADQUARTERS=true``）。

各公司交上来的案例在这里排队；审核的人可以改了再通过。通过的写进集团共享案例库（正文末尾标上来源公司和录入时间），
驳回要写原因，原因原样回给提交人。

和老系统不一样的两处（都是为了「只有一套」时也说得通，两套时行为不变）：
- 收到的案例如果就是这一套自己的人录的那一行（总部地址填的是自己，或者根本没走网络），不覆盖它的内容和来源；
  公司撤回时只把它标回「本地」，不删。别家交来的照旧：撤回就删掉总部这份。
- 删掉总部这份时，它在共享库里的那份文件一起拿掉（老系统会留下一个没人管的分块）。
"""
from __future__ import annotations

import hmac
import json
import uuid
from typing import Any

from sqlalchemy import case as sql_case
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.config import settings
from app.core.db import utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway
from app.modules.accounts.models import Company
from app.modules.cases import kbpush
from app.modules.cases import service as cases
from app.modules.cases.models import NO_USER, CaseSyncStatus, FaultCase
from app.modules.cases.schemas import CaseEdit, SubmittedCase


def ensure_hq() -> None:
    if not settings.is_headquarters:
        raise ApiError.rule("NOT_HQ", "案例审核只在总部节点进行（3.4：公司隔离为架构级约束）")


def token_ok(db: Session, given: str | None) -> bool:
    """两套之间的通道认不认这个令牌：总部在系统设置里填的 ``sync.accept_token``，至少 16 个字符才算数。"""
    accept = runtime_config.get_str(db, cases.CONFIG_SYNC_ACCEPT_TOKEN, "")
    return len(accept) >= 16 and hmac.compare_digest(accept.encode("utf-8"), (given or "").encode("utf-8"))


def _extra_of(raw: Any) -> dict[str, str] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else None
        except ValueError:
            return None
    if not isinstance(raw, dict) or not raw:
        return None
    return {str(k): "" if v is None else (v if isinstance(v, str) else str(v)) for k, v in raw.items()}


# ── 两套之间的通道（公司那一套来调）─────────────────────

def receive(db: Session, s: SubmittedCase) -> None:
    ensure_hq()
    existing = db.get(FaultCase, s.case_id)
    now = utcnow()
    if existing is None:
        if db.scalar(select(FaultCase.id).where(FaultCase.case_no == s.case_no)) is not None:
            # 两家公司的案例编号撞了（多半是编号前缀配成了一样的）
            raise ApiError.rule("CASE_NO_CONFLICT",
                                f"总部已有编号为 {s.case_no} 的案例。请给各公司配不同的案例编号前缀（case.no_prefix）。")
        hq_company = db.scalars(select(Company).order_by(Company.created_at)).first()
        if hq_company is None:
            raise ApiError.rule("NOT_HQ", "总部这一套还没有初始化公司")
        existing = FaultCase(
            id=s.case_id, case_no=s.case_no, company_id=hq_company.id,
            device_model=s.device_model, alarm_code=s.alarm_code, phenomenon=s.phenomenon,
            cause_analysis=s.cause_analysis, steps=s.steps, spare_parts=s.spare_parts, result=s.result,
            extra=_extra_of(s.extra), source_company=s.source_company,     # 标上是哪家公司的
            created_by_id=NO_USER, created_at=s.created_at,                # 录入时间留原来的
            updated_at=now)
        db.add(existing)
    elif existing.is_received:
        # 改过以后再交一次：内容盖掉，回到待审
        existing.device_model = s.device_model
        existing.alarm_code = s.alarm_code
        existing.phenomenon = s.phenomenon
        existing.cause_analysis = s.cause_analysis
        existing.steps = s.steps
        existing.spare_parts = s.spare_parts
        existing.result = s.result
        existing.extra = _extra_of(s.extra)
        existing.source_company = s.source_company
        existing.updated_at = now
    # 不然就是这一套自己的人录的那一行：内容本来就是它，不用盖
    existing.reviewed_by = None
    existing.reviewed_at = None
    existing.reject_reason = None
    existing.sync_status = CaseSyncStatus.PENDING
    existing.submitted_at = now
    db.commit()
    write_audit("case.receive", username=f"sync-node({s.source_company})", target_type="fault_case",
                target_id=s.case_id,
                detail={"caseNo": s.case_no, "sourceCompany": s.source_company, "submitterName": s.submitter_name})


def status_of(db: Session, case_ids: list[uuid.UUID]) -> list[dict[str, Any]]:
    ensure_hq()
    if not case_ids:
        return []
    rows = db.execute(select(FaultCase.id, FaultCase.sync_status, FaultCase.reject_reason)
                      .where(FaultCase.id.in_(case_ids))).all()
    return [{"caseId": r[0], "syncStatus": r[1], "rejectReason": r[2]} for r in rows]


def withdraw(db: Session, kb: KbGateway, case_id: uuid.UUID) -> None:
    """公司撤回还在待审的案例。总部这边已经没有这条了也算成功（公司那边照常改回去）；已经有结论的不让撤。"""
    ensure_hq()
    c = db.get(FaultCase, case_id)
    if c is None:
        return
    if c.sync_status != CaseSyncStatus.PENDING:
        raise ApiError.rule("REVIEW_ALREADY_DECIDED", "该案例已有审核结论，不能撤回")
    case_no, source = c.case_no, c.source_company
    if c.is_received:
        kbpush.drop_shared(kb, c)
        db.delete(c)
    else:
        c.sync_status = CaseSyncStatus.LOCAL
        c.submitted_at = None
    db.commit()
    write_audit("case.withdraw", username=f"sync-node({source or '本套'})", target_type="fault_case",
                target_id=case_id, detail={"caseNo": case_no})


# ── 审核台 ───────────────────────────────────────────────

def pending(db: Session) -> list[dict[str, Any]]:
    ensure_hq()
    rows = db.scalars(select(FaultCase).where(FaultCase.sync_status == CaseSyncStatus.PENDING)
                      .order_by(func.coalesce(FaultCase.submitted_at, FaultCase.updated_at))).all()
    return [cases.row_of(c) for c in rows]


def get(db: Session, case_id: uuid.UUID) -> dict[str, Any] | None:
    ensure_hq()
    c = db.get(FaultCase, case_id)
    return None if c is None else cases.detail_of(c)


def _must_pending(db: Session, case_id: uuid.UUID) -> FaultCase:
    c = db.get(FaultCase, case_id)
    if c is None:
        raise ApiError.rule("CASE_NOT_FOUND", "案例不存在")
    if c.sync_status != CaseSyncStatus.PENDING:
        raise ApiError.rule("CASE_NOT_PENDING", f"案例不在待审状态（当前：{c.sync_status}）")
    return c


def approve(db: Session, me: CurrentUser, kb: KbGateway, case_id: uuid.UUID, edited: CaseEdit | None) -> None:
    """通过（可以先改）：写进集团共享案例库，标上来源公司和录入时间。"""
    ensure_hq()
    c = _must_pending(db, case_id)
    if edited is not None:
        cases.validate(edited)
        cases.apply_edit(c, edited, keep_extra_if_empty=True)
    now = utcnow()
    c.sync_status = CaseSyncStatus.SHARED
    c.reviewed_by = me.id
    c.reviewed_at = now
    c.updated_at = now
    c.reject_reason = None
    db.commit()
    kbpush.push_shared(db, kb, c)
    if edited is not None and not c.is_received:
        kbpush.push_local(db, kb, c)      # 这一套自己的案例被审核的人改过：本公司库里那份也跟着换
    db.commit()
    write_audit("case.approve", user=me, target_type="fault_case", target_id=c.id,
                detail={"caseNo": c.case_no, "edited": edited is not None})


def reject(db: Session, me: CurrentUser, case_id: uuid.UUID, reason: str | None) -> None:
    ensure_hq()
    if reason is None or not reason.strip():
        raise ApiError.rule("REJECT_REASON_REQUIRED", "驳回必须填写原因，会原样回传给提交人（FR-8.4）")
    c = _must_pending(db, case_id)
    now = utcnow()
    c.sync_status = CaseSyncStatus.REJECTED
    c.reject_reason = reason.strip()
    c.reviewed_by = me.id
    c.reviewed_at = now
    c.updated_at = now
    db.commit()
    write_audit("case.reject", user=me, target_type="fault_case", target_id=c.id,
                detail={"caseNo": c.case_no, "reason": reason})


def similar_shared(db: Session, case_id: uuid.UUID) -> list[dict[str, Any]]:
    """查重用的对照：同型号、已经进了共享库的案例（报警代码一样的排前面）。重复不重复由人判，这里只给材料。"""
    ensure_hq()
    c = db.get(FaultCase, case_id)
    if c is None:
        raise ApiError.rule("CASE_NOT_FOUND", "案例不存在")
    same_alarm = (FaultCase.alarm_code == c.alarm_code) if c.alarm_code is not None else FaultCase.alarm_code.is_(None)
    rows = db.scalars(select(FaultCase).where(
        FaultCase.id != case_id, FaultCase.device_model == c.device_model,
        FaultCase.sync_status == CaseSyncStatus.SHARED)
        .order_by(sql_case((same_alarm, 1), else_=0).desc(), FaultCase.updated_at.desc()).limit(10)).all()
    return [cases.row_of(x) for x in rows]
