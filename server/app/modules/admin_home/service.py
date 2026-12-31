"""后台首页按角色拼的那几块里，现有接口算不出来的数（老系统 AdminHomeService）：
各部门用量、本部门（部门主管）、今天、价格库概况、回答质量概况。
权限在接口上挂；本部门这块不挂固定权限，按组织架构认主管，只算他管的人。
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.db import utcnow
from app.core.deps import CurrentUser
from app.modules.accounts.models import AppUser, Department
from app.modules.accounts.permissions import UserKind
from app.modules.admin_home import logic
from app.modules.chat.models import QaMessage, QaSession
from app.modules.org import service as org_service
from app.modules.quality.models import AnswerIssue, IssueSource
from app.modules.stats import usage
from app.modules.stats.router import events_since

log = logging.getLogger("rtqen.admin_home")

# 价格库概况由价格那块来算（它的表在它那里）：fn(db, me) -> {"items", "suppliers", "staleCount", "stale", "recent",
# "uploadsThisMonth", "itemsThisMonth"}。没人登记时这几项给 0 / 空，只有「助手查了几次价格」照算。
_price_overview: Callable[[Session, CurrentUser], dict[str, Any]] | None = None


def register_price_overview(fn: Callable[[Session, CurrentUser], dict[str, Any]] | None) -> None:
    global _price_overview
    _price_overview = fn


def calls_since(db: Session, me: CurrentUser, since: datetime, user_ids: list[uuid.UUID] | None = None) -> list[logic.Call]:
    """调用记录（操作记录里成功的、能认出功能的那些）。"""
    out = []
    for e in events_since(db, me, since, user_ids):
        m = usage.module_of(e)
        if m is not None and e.user_id is not None:
            out.append(logic.Call(e.user_id, e.at, m))
    return out


def departments(db: Session, me: CurrentUser, days: int) -> dict[str, Any]:
    now = utcnow()
    start, prev_start = now - timedelta(days=days), now - timedelta(days=2 * days)
    users = db.execute(select(AppUser.id, AppUser.department_id).where(
        AppUser.is_active.is_(True), AppUser.kind == UserKind.EMPLOYEE, AppUser.company_id == me.company_id)).all()
    names = dict(db.execute(select(Department.id, Department.name).where(Department.company_id == me.company_id)).all())
    calls = calls_since(db, me, prev_start)
    return {"days": days, "rows": logic.departments([(u, d) for u, d in users], names, calls, start, prev_start)}


def _messages(db: Session, me: CurrentUser):
    return select(QaMessage).join(QaSession, QaSession.id == QaMessage.session_id).where(
        QaSession.company_id == me.company_id)


def _count(db: Session, stmt) -> int:
    return int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)


def my_dept(db: Session, me: CurrentUser, days: int) -> dict[str, Any]:
    """部门主管看本部门：他管的部门（含下级）里的人，加上他自己。不是主管的返回 isHead=false。"""
    scope = org_service.scope_of(db, me)
    if not scope.is_head:
        return {"isHead": False, "name": "", "days": days, "members": 0, "active": 0, "calls": 0, "prevCalls": 0,
                "notHelpful": 0, "people": [], "modules": []}
    ids = list({*scope.user_ids, me.id})
    members = db.execute(select(AppUser.id, AppUser.display_name).where(
        AppUser.id.in_(ids), AppUser.is_active.is_(True))).all()
    dept_names = db.scalars(select(Department.name).where(Department.head_user_id == me.id)
                            .order_by(Department.sort_order)).all()
    now = utcnow()
    start, prev_start = now - timedelta(days=days), now - timedelta(days=2 * days)
    # 「最近一次用」看得远一点（一年），本期、上期的数在里面切
    calls = calls_since(db, me, now - timedelta(days=365), ids)
    cur = [c for c in calls if c.at >= start]
    not_helpful = _count(db, select(QaMessage.id).join(QaSession, QaSession.id == QaMessage.session_id).where(
        QaMessage.at >= start, QaMessage.helpful.is_(False), QaSession.user_id.in_(ids)))
    rows = logic.people([(u, n) for u, n in members], calls, start)
    return {
        "isHead": True, "name": "、".join(dept_names), "days": days, "members": len(members),
        "active": len({c.user_id for c in cur}), "calls": len(cur),
        "prevCalls": sum(1 for c in calls if prev_start <= c.at < start), "notHelpful": not_helpful,
        "people": [{"userId": str(r["userId"]), "name": r["name"], "calls": r["calls"],
                    "lastAt": r["lastAt"].isoformat() if r["lastAt"] else None} for r in rows],
        "modules": [{"name": m, "n": n} for m, n in logic.modules(calls, start)],
    }


def prices(db: Session, me: CurrentUser) -> dict[str, Any]:
    """价格库概况：现行版本里的价格、多久没更新、最近上传、助手这个月查了几次价格。"""
    base: dict[str, Any] = {"items": 0, "suppliers": 0, "staleCount": 0, "stale": [], "recent": [],
                            "uploadsThisMonth": 0, "itemsThisMonth": 0}
    if _price_overview is not None:
        try:
            base.update(_price_overview(db, me) or {})
        except Exception:  # noqa: BLE001 价格那块出错不耽误首页别的块
            log.exception("取价格库概况出错")
    now = logic.cn_now()
    # 本月 1 号 0 点按北京时间算，拿去查库要转成 UTC
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_month = (month_start - timedelta(days=1)).replace(day=1)
    month_utc, prev_utc = month_start.astimezone(timezone.utc), prev_month.astimezone(timezone.utc)
    # 助手查价格：回答里查价格的步骤
    rows = db.execute(select(QaMessage.at, QaMessage.payload).join(QaSession, QaSession.id == QaMessage.session_id)
                      .where(QaMessage.at >= prev_utc, QaSession.company_id == me.company_id,
                             QaMessage.payload.is_not(None))).all()
    base["lookupsThisMonth"] = sum(logic.count_tool(p, logic.PRICE_TOOLS) for at, p in rows if at >= month_utc)
    base["lookupsPrevMonth"] = sum(logic.count_tool(p, logic.PRICE_TOOLS) for at, p in rows if at < month_utc)
    return base


def today(db: Session, me: CurrentUser) -> dict[str, Any]:
    """今天（北京时间 0 点起）：每个钟点用了多少次、问了几个问题、几个人在问、平均回答用时、平均每问查几次资料。"""
    now = logic.cn_now()
    since = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    calls = calls_since(db, me, since)
    hrs = logic.hours(c.at.astimezone(logic.CN) for c in calls)
    msgs = db.execute(select(QaMessage.payload, QaSession.user_id).join(QaSession, QaSession.id == QaMessage.session_id)
                      .where(QaMessage.at >= since, QaSession.company_id == me.company_id)).all()
    secs = [s for s in (logic.seconds_of(p) for p, _ in msgs) if s is not None]
    top = max(hrs, key=lambda h: h[1]) if hrs else None
    return {
        "hours": [{"hour": h, "n": n} for h, n in hrs], "questions": len(msgs),
        "people": len({u for _, u in msgs}),
        "avgSeconds": round(sum(secs) / len(secs), 1) if secs else None,
        "avgLookups": round(sum(logic.lookups(p) for p, _ in msgs) / len(msgs), 1) if msgs else None,
        "busiestHour": top[0] if top is not None and top[1] > 0 else None,
    }


def quality(db: Session, me: CurrentUser, days: int) -> dict[str, Any]:
    """回答质量概况（只读，给有「审计与统计」的人看）：回答几次、点了有帮助 / 没帮上、资料里找不到答案的问题。"""
    now = utcnow()
    start, prev_start = now - timedelta(days=days), now - timedelta(days=2 * days)

    def msgs(*where) -> int:
        return _count(db, select(QaMessage.id).join(QaSession, QaSession.id == QaMessage.session_id).where(
            QaSession.company_id == me.company_id, *where))

    no_result = int(db.scalar(select(func.count()).select_from(AnswerIssue).where(
        AnswerIssue.company_id == me.company_id, AnswerIssue.created_at >= start,
        AnswerIssue.source == IssueSource.NO_EVIDENCE)) or 0)
    return {"days": days, "answers": msgs(QaMessage.at >= start),
            "helpful": msgs(QaMessage.at >= start, QaMessage.helpful.is_(True)),
            "notHelpful": msgs(QaMessage.at >= start, QaMessage.helpful.is_(False)),
            "prevNotHelpful": msgs(QaMessage.at >= prev_start, QaMessage.at < start, QaMessage.helpful.is_(False)),
            "noResult": no_result}
