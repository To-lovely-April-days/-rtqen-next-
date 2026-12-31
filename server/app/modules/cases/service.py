"""故障案例（老系统 FaultCaseService）。

一条案例有两个去处：库里的一行（按型号、报警代码精确查）和知识库里的一份小文件（按意思查），改的时候两边一起改。
录入后本公司马上查得到，不等审核。要给别的公司看，就提交总部，总部审核通过后进集团共享案例库。

**总部和公司是两套系统时**（公司这一套在系统设置里填了 ``sync.hq_url``）：提交、撤回都是去调总部那一套的
``/api/sync/cases``（带 ``sync.token``），审核结果由后台定时去总部问回来（``pull_review_status``）。

**只有一套时**（这一套就是总部，``NODE_IS_HEADQUARTERS=true``，又没填 ``sync.hq_url``）：提交就是把这一行直接标成待审，
同一套里有「审核案例」权限的人在审核台上审；撤回就是标回来。不走网络。

既不是总部、又没填总部地址：提交、撤回报 ``SYNC_NOT_CONFIGURED``，案例照旧在本公司生效。
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any

import httpx
from sqlalchemy import case as sql_case
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.beijing import beijing_now
from app.core.config import settings
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway
from app.modules.accounts.models import Company
from app.modules.cases import kbpush, rules
from app.modules.cases.models import NO_USER, CaseSyncStatus, FaultCase
from app.modules.cases.schemas import CaseEdit, CaseSearchRequest

log = logging.getLogger("rtqen.cases")

# 运行参数的键（和老系统同名）
CONFIG_CASE_NO_PREFIX = "case.no_prefix"
CONFIG_SYNC_HQ_URL = "sync.hq_url"
CONFIG_SYNC_TOKEN = "sync.token"
CONFIG_SYNC_ACCEPT_TOKEN = "sync.accept_token"
CONFIG_PROJECT_NO_PATTERN = "intent.project_no_pattern"

runtime_config.register_defaults({
    CONFIG_CASE_NO_PREFIX: "FC",
    CONFIG_SYNC_HQ_URL: "",
    CONFIG_SYNC_TOKEN: "",
    CONFIG_SYNC_ACCEPT_TOKEN: "",
})
runtime_config.DEFAULTS.setdefault(CONFIG_PROJECT_NO_PATTERN, r"P-\d{4}-\d+")

# 测试里换成假的传输层（httpx.MockTransport），就不会真去连总部
http_transport: httpx.BaseTransport | None = None

SYNC_TOKEN_HEADER = "X-Sync-Token"


# ── 给界面的样子 ─────────────────────────────────────────

def row_of(c: FaultCase) -> dict[str, Any]:
    return {
        "id": c.id, "caseNo": c.case_no, "deviceModel": c.device_model, "alarmCode": c.alarm_code,
        "phenomenon": c.phenomenon, "result": c.result, "syncStatus": c.sync_status,
        "sourceCompany": c.source_company, "createdAt": c.created_at, "updatedAt": c.updated_at,
    }


def detail_of(c: FaultCase) -> dict[str, Any]:
    return {
        "id": c.id, "caseNo": c.case_no, "deviceModel": c.device_model, "alarmCode": c.alarm_code,
        "phenomenon": c.phenomenon, "causeAnalysis": c.cause_analysis, "steps": c.steps,
        "spareParts": c.spare_parts, "result": c.result, "extra": dict(c.extra or {}),
        "syncStatus": c.sync_status, "rejectReason": c.reject_reason, "sourceCompany": c.source_company,
        "createdById": c.created_by_id, "createdAt": c.created_at, "updatedAt": c.updated_at,
        "chunkId": c.chunk_id,
    }


# ── 录入和修改 ───────────────────────────────────────────

def validate(e: CaseEdit) -> None:
    for name, v in (("设备型号", e.device_model), ("故障现象", e.phenomenon), ("原因判断", e.cause_analysis),
                    ("处理步骤", e.steps), ("处理结果", e.result)):
        if v is None or not v.strip():
            raise ApiError.rule("CASE_FIELD_REQUIRED", f"{name}必填（FR-8.1）")


def apply_edit(c: FaultCase, e: CaseEdit, *, keep_extra_if_empty: bool = False) -> None:
    c.device_model = (e.device_model or "").strip()
    c.alarm_code = e.alarm_code.strip() if e.alarm_code and e.alarm_code.strip() else None
    c.phenomenon = (e.phenomenon or "").strip()
    c.cause_analysis = (e.cause_analysis or "").strip()
    c.steps = (e.steps or "").strip()
    c.spare_parts = e.spare_parts
    c.result = (e.result or "").strip()
    if e.extra:
        c.extra = dict(e.extra)
    elif not keep_extra_if_empty:
        c.extra = None


def _visible():  # noqa: ANN202
    """案例清单里看得到的行：这一套自己人录的；总部从别家收来的，要审核通过了才算。

    老系统里总部收来的待审件、驳回件也混在总部员工的案例清单里。那些还没人审过，可能带着客户信息，
    只该审核的人在审核台上看，所以这里收掉。
    """
    return or_(FaultCase.created_by_id != NO_USER, FaultCase.sync_status == CaseSyncStatus.SHARED)


def _mine(db: Session, me: CurrentUser, case_id: uuid.UUID) -> FaultCase | None:
    return db.scalar(select(FaultCase).where(FaultCase.id == case_id, FaultCase.company_id == me.company_id, _visible()))


def _need_mine(db: Session, me: CurrentUser, case_id: uuid.UUID) -> FaultCase:
    c = _mine(db, me, case_id)
    if c is None:
        raise ApiError.rule("CASE_NOT_FOUND", "案例不存在")
    return c


def create(db: Session, me: CurrentUser, kb: KbGateway, edit: CaseEdit) -> uuid.UUID:
    validate(edit)
    year = beijing_now().year
    prefix = runtime_config.get_str(db, CONFIG_CASE_NO_PREFIX, "FC")
    head = f"{prefix}-{year}-"
    entity: FaultCase | None = None
    # 编号：数一数今年已有几条再加一；两个人同时录撞了号，靠唯一索引拦住，换下一个号再试
    for attempt in range(7):
        seq = (db.scalar(select(func.count()).select_from(FaultCase).where(
            FaultCase.company_id == me.company_id, FaultCase.case_no.startswith(head, autoescape=True))) or 0) + 1 + attempt
        now = utcnow()
        entity = FaultCase(id=new_id(), case_no=f"{head}{seq:04d}", company_id=me.company_id,
                           sync_status=CaseSyncStatus.LOCAL, created_by_id=me.id, created_at=now, updated_at=now)
        apply_edit(entity, edit)
        db.add(entity)
        try:
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            entity = None
    if entity is None:
        raise ApiError.rule("CASE_NO_BUSY", "案例编号一直撞号，没存上。请稍后再试一次。")

    # 放进知识库（本公司马上查得到）。知识库连不上不拦录入，后台会补
    kbpush.push_local(db, kb, entity)
    db.commit()
    write_audit("case.create", user=me, target_type="fault_case", target_id=entity.id,
                detail={"caseNo": entity.case_no, "deviceModel": edit.device_model, "alarmCode": edit.alarm_code})
    return entity.id


def update(db: Session, me: CurrentUser, kb: KbGateway, case_id: uuid.UUID, edit: CaseEdit) -> None:
    validate(edit)
    entity = _need_mine(db, me, case_id)
    # 已经进了共享库的案例本地照样能改（改的是本公司这份）；要让共享库里那份跟着变，得再提交一次总部
    apply_edit(entity, edit)
    entity.updated_at = utcnow()
    db.commit()
    # 知识库里那份跟着换掉
    if not entity.is_received:
        kbpush.push_local(db, kb, entity)
    elif entity.sync_status == CaseSyncStatus.SHARED and entity.shared_kb_doc_id:
        # 总部的人改了一条已经通过的、别家交来的案例：共享库里那份跟着换
        kbpush.push_shared(db, kb, entity)
    db.commit()
    write_audit("case.update", user=me, target_type="fault_case", target_id=case_id, detail={"caseNo": entity.case_no})


# ── 查 ───────────────────────────────────────────────────

def _search_rows(db: Session, me: CurrentUser, req: CaseSearchRequest, limit: int) -> list[FaultCase]:
    q = select(FaultCase).where(FaultCase.company_id == me.company_id, _visible())
    if req.device_model and req.device_model.strip():
        q = q.where(FaultCase.device_model.contains(req.device_model, autoescape=True))
    if req.alarm_code and req.alarm_code.strip():
        q = q.where(FaultCase.alarm_code == req.alarm_code)
    if req.sync_status:
        if req.sync_status not in CaseSyncStatus.ALL:
            raise ApiError.rule("VALIDATION_ERROR", "请求内容不对：syncStatus 取值不在允许的范围里")
        q = q.where(FaultCase.sync_status == req.sync_status)
    kw = req.keyword if req.keyword and req.keyword.strip() else None
    if kw is not None:
        in_phenomenon = FaultCase.phenomenon.contains(kw, autoescape=True)
        q = q.where(or_(in_phenomenon, FaultCase.cause_analysis.contains(kw, autoescape=True),
                        FaultCase.steps.contains(kw, autoescape=True)))
        # 现象里就有这个词的排前面，同一档里新的在前
        q = q.order_by(sql_case((in_phenomenon, 1), else_=0).desc(), FaultCase.updated_at.desc())
    else:
        q = q.order_by(FaultCase.updated_at.desc())
    return list(db.scalars(q.limit(max(1, min(500, limit)))).all())


def search(db: Session, me: CurrentUser, req: CaseSearchRequest) -> list[dict[str, Any]]:
    """按设备型号、报警代码、关键词查本公司的案例。"""
    return [row_of(c) for c in _search_rows(db, me, req, req.limit)]


def search_grouped(db: Session, me: CurrentUser, req: CaseSearchRequest) -> list[dict[str, Any]]:
    """同一个型号的折成一组（免得同类的占满一屏），组里取最前面三条，条数多的组在前。"""
    rows = _search_rows(db, me, req, 500)
    groups: dict[str, list[FaultCase]] = {}
    for r in rows:
        groups.setdefault(r.device_model, []).append(r)
    out = [{
        "deviceModel": model, "count": len(items),
        "ownCount": sum(1 for r in items if r.source_company is None),
        "sharedCount": sum(1 for r in items if r.source_company is not None),
        "top": [row_of(r) for r in items[:3]],
    } for model, items in groups.items()]
    out.sort(key=lambda g: -g["count"])
    return out


def get(db: Session, me: CurrentUser, case_id: uuid.UUID) -> dict[str, Any] | None:
    c = _mine(db, me, case_id)
    return None if c is None else detail_of(c)


# ── 提交总部 ─────────────────────────────────────────────

def _split_aliases(text: str | None) -> list[str]:
    """客户简称那一栏：用「、」隔开，逗号、分号、换行也认。"""
    return [a.strip() for a in re.split(r"[、,，;；\n\r]+", text or "") if a.strip()]


def _customer_aliases(db: Session) -> list[str]:
    """客户名单里每个客户的简称（停用的客户也算，停用不等于可以外传）。词表那块没装就没有。"""
    try:
        from app.modules.vocab.models import VocabTerm
    except ImportError:
        return []
    out: list[str] = []
    for text in db.scalars(select(VocabTerm.aliases).where(
            VocabTerm.vocab_key == "customer_name", VocabTerm.aliases.is_not(None))).all():
        out.extend(_split_aliases(text))
    return out


def _customer_names(db: Session, me: CurrentUser) -> list[str]:
    """要查的客户名字：联网搜索隐去内部信息用的那份名单（客户名单、资料信息表、配置里另外写的、别的块登记的），
    再加上客户名单里的简称（老系统就是全称、简称都查；那份名单只给全称）。
    联网那块没装就只用组织那块的客户名单。"""
    try:
        from app.tools import outbound      # 用到才引
    except ImportError:
        outbound = None  # type: ignore[assignment]
    names: list[str]
    if outbound is not None:
        names = list(outbound.sensitive_terms(db, me)[0])
    else:
        try:
            from app.modules.org import service as org_service
            names = [n for n in org_service.customer_names(db, me) if n]
        except ImportError:
            names = []
    seen = set(names)
    for a in _customer_aliases(db):
        if a not in seen:
            seen.add(a)
            names.append(a)
    return names


def sensitive_hits(db: Session, me: CurrentUser, c: FaultCase) -> list[rules.Hit]:
    pattern = runtime_config.get_str(db, CONFIG_PROJECT_NO_PATTERN, "")
    return rules.scan({
        "故障现象": c.phenomenon,
        "原因判断": c.cause_analysis,
        "处理步骤": c.steps,
        "所用备件": c.spare_parts,
        "处理结果": c.result,
        "扩展字段": json.dumps(c.extra, ensure_ascii=False) if c.extra else None,
    }, _customer_names(db, me), pattern)


def check_sensitive(db: Session, me: CurrentUser, case_id: uuid.UUID) -> list[dict[str, str]]:
    return [h.to_json() for h in sensitive_hits(db, me, _need_mine(db, me, case_id))]


def hq_url(db: Session) -> str:
    return runtime_config.get_str(db, CONFIG_SYNC_HQ_URL, "").strip().rstrip("/")


def single_node(db: Session) -> bool:
    """只有一套：这一套就是总部，又没有另外的总部地址。提交、撤回、审核都在这一套里完成。"""
    return settings.is_headquarters and not hq_url(db)


def _client() -> httpx.Client:
    return httpx.Client(transport=http_transport, timeout=httpx.Timeout(20.0, connect=8.0), trust_env=False)


def _hq_headers(db: Session) -> dict[str, str]:
    return {SYNC_TOKEN_HEADER: runtime_config.get_str(db, CONFIG_SYNC_TOKEN, "")}


def payload_of(db: Session, me: CurrentUser, c: FaultCase) -> dict[str, Any]:
    company = db.get(Company, me.company_id)
    source = (company.short_name or company.name) if company is not None else ""
    return {
        "caseId": str(c.id), "caseNo": c.case_no, "sourceCompany": source, "submitterName": me.username,
        "deviceModel": c.device_model, "alarmCode": c.alarm_code, "phenomenon": c.phenomenon,
        "causeAnalysis": c.cause_analysis, "steps": c.steps, "spareParts": c.spare_parts, "result": c.result,
        "extra": json.dumps(c.extra, ensure_ascii=False) if c.extra else None,
        "createdAt": c.created_at.isoformat(),
    }


def submit(db: Session, me: CurrentUser, case_id: uuid.UUID, acknowledged: bool) -> None:
    c = _need_mine(db, me, case_id)
    if c.sync_status == CaseSyncStatus.PENDING:
        raise ApiError.rule("CASE_ALREADY_SUBMITTED", "该案例已在总部待审")
    if c.sync_status == CaseSyncStatus.SHARED:
        raise ApiError.rule("CASE_ALREADY_SHARED", "该案例已并入共享库；修改后如需重新共享请再次提交")

    # 查到疑似敏感的内容、用户又没确认：不让提交
    hits = sensitive_hits(db, me, c)
    if hits and not acknowledged:
        raise ApiError.rule(
            "SENSITIVE_HITS",
            "检测到疑似敏感内容，请核对命中项；确认无泄漏后带 acknowledged=true 重新提交："
            + "；".join(f"{h.field}·{h.kind}「{h.match}」" for h in hits[:6]))

    url = hq_url(db)
    if not url:
        if not settings.is_headquarters:
            raise ApiError.rule("SYNC_NOT_CONFIGURED", "尚未配置总部节点地址（sync.hq_url）")
        # 只有一套：这一行直接进审核台，不走网络
    else:
        try:
            with _client() as http:
                resp = http.post(f"{url}/api/sync/cases", json=payload_of(db, me, c), headers=_hq_headers(db))
        except httpx.HTTPError as e:
            raise ApiError.rule(
                "SUBMIT_HQ_UNREACHABLE",
                f"总部节点不可达：{type(e).__name__}。案例仍在本地生效，稍后重新提交即可（10.3）") from e
        if not resp.is_success:
            raise ApiError.rule("SUBMIT_HQ_REFUSED", f"总部节点拒收（HTTP {resp.status_code}）")

    c.sync_status = CaseSyncStatus.PENDING
    c.submitted_at = utcnow()
    c.reject_reason = None
    c.reviewed_by = None
    c.reviewed_at = None
    db.commit()
    write_audit("case.submit", user=me, target_type="fault_case", target_id=case_id,
                detail={"caseNo": c.case_no, "sensitiveHits": len(hits), "acknowledged": acknowledged})


def withdraw(db: Session, me: CurrentUser, case_id: uuid.UUID) -> None:
    """撤回提交：只有还在待审的能撤。先让总部把待审的那份撤下，成了本地才改回来
    （反过来做，会留下「总部还在审、本地已经撤了」的岔子）。"""
    c = _need_mine(db, me, case_id)
    if c.sync_status != CaseSyncStatus.PENDING:
        raise ApiError.rule("CASE_NOT_PENDING", "只有待总部审核的案例才能撤回")

    url = hq_url(db)
    if not url:
        if not settings.is_headquarters:
            raise ApiError.rule("SYNC_NOT_CONFIGURED", "尚未配置总部节点地址（sync.hq_url）")
    else:
        try:
            with _client() as http:
                resp = http.post(f"{url}/api/sync/cases/{case_id}/withdraw", headers=_hq_headers(db))
        except httpx.HTTPError as e:
            raise ApiError.rule(
                "WITHDRAW_HQ_UNREACHABLE", f"总部节点不可达：{type(e).__name__}。撤回未生效，稍后重试（10.3）") from e
        if resp.status_code == 422:
            raise ApiError.rule("REVIEW_ALREADY_DECIDED", "总部已对该案例作出审核结论，无法撤回——结论稍后会回传到这里")
        if not resp.is_success:
            raise ApiError.rule("WITHDRAW_HQ_REFUSED", f"总部节点拒绝撤回（HTTP {resp.status_code}）")
        # 总部和这里是同一个库时（地址填的就是自己），上面那一下已经把这一行改了，重新读一遍
        db.expire_all()
        c = _need_mine(db, me, case_id)

    c.sync_status = CaseSyncStatus.LOCAL
    c.submitted_at = None
    db.commit()
    write_audit("case.withdraw", user=me, target_type="fault_case", target_id=case_id, detail={"caseNo": c.case_no})


# ── 审核结果问回来（公司那一套的后台定时做）──────────────

def pull_review_status(db: Session) -> int:
    """去总部问一遍：本公司还在待审的案例有结论了没有。有的就把状态和驳回原因写回来。返回改了几条。

    没填总部地址（只有一套、或者还没配）时什么都不做。连不上总部返回 0，下一回再问。不提交之外的事都自己做完。
    """
    url = hq_url(db)
    if not url:
        return 0
    pending = db.scalars(select(FaultCase).where(
        FaultCase.sync_status == CaseSyncStatus.PENDING, FaultCase.source_company.is_(None)).limit(500)).all()
    if not pending:
        return 0
    by_id = {str(c.id): c for c in pending}
    try:
        with _client() as http:
            resp = http.get(f"{url}/api/sync/cases/status", params={"ids": ",".join(by_id)}, headers=_hq_headers(db))
        if not resp.is_success:
            log.warning("案例审核状态回查：总部回了 HTTP %s，下次再问", resp.status_code)
            return 0
        statuses = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("案例审核状态回查失败，下次再问：%s", e)
        return 0
    changed = 0
    for st in statuses if isinstance(statuses, list) else []:
        if not isinstance(st, dict):
            continue
        c = by_id.get(str(st.get("caseId") or "").lower())
        status = st.get("syncStatus")
        if c is None or status not in CaseSyncStatus.ALL or status == c.sync_status:
            continue
        c.sync_status = status
        c.reject_reason = st.get("rejectReason")     # 驳回原因原样写回来，提交人看得到
        changed += 1
    if changed:
        db.commit()
    return changed
