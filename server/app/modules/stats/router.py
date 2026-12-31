"""使用统计（老系统 StatsController）：各功能调用次数、活跃人数、命中率、没答上来的问题。
数据源就是操作记录，统计只是换个切面读。要「审计查询与使用统计」权限；只看本公司的。

- GET /api/stats/usage?weeks=8        按周
- GET /api/stats/daily?days=30&tz=480&year=false   按天（统计页、后台首页）
- GET /api/stats/no-result?days=7     没答上来的问题（语料缺口清单）
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.beijing import BEIJING
from app.core.db import get_db, utcnow
from app.core.deps import CurrentUser, require_permission
from app.modules.accounts.models import AppUser, AuditLog, Role
from app.modules.accounts.permissions import AuditResult, PermissionKeys
from app.modules.chat.models import QaMessage, QaSession
from app.modules.quality.service import EVAL_TERMINAL
from app.modules.stats import usage

router = APIRouter(prefix="/api/stats", tags=["stats"])

_read = require_permission(PermissionKeys.AUDIT_READ)


def events_since(db: Session, me: CurrentUser, since: datetime, user_ids: list | None = None) -> list[usage.Event]:
    """本公司从 since 起成功的操作记录。别的块（后台首页）也用它。"""
    q = select(AuditLog.at, AuditLog.action, AuditLog.user_id, AuditLog.detail).where(
        AuditLog.at >= since, AuditLog.result == AuditResult.SUCCESS, AuditLog.company_id == me.company_id,
        # 后台「跑测试题」的那些提问不算进使用统计（它们的操作记录带着这个终端号）
        or_(AuditLog.terminal_id.is_(None), AuditLog.terminal_id != EVAL_TERMINAL))
    if user_ids is not None:
        q = q.where(AuditLog.user_id.in_(user_ids))
    return [usage.Event(at, action, uid, detail) for at, action, uid, detail in db.execute(q)]


@router.get("/usage")
def usage_weekly(weeks: int = Query(8), me: CurrentUser = Depends(_read), db: Session = Depends(get_db)):
    weeks = max(1, min(26, weeks))
    start = usage.start_of_week(utcnow()) - timedelta(days=7 * (weeks - 1))
    since = datetime(start.year, start.month, start.day, tzinfo=BEIJING)
    return usage.weekly(events_since(db, me, since))


@router.get("/daily")
def daily(days: int = Query(30), tz: int = Query(480), year: bool = Query(False),
          me: CurrentUser = Depends(_read), db: Session = Depends(get_db)):
    """days 天内每天各功能的调用、与上一个同长周期的对比、按人员；year=true 再带一年的活跃热力图。
    tz 为调用方时区相对 UTC 的分钟数（中国 480），日期按它切。"""
    days = max(1, min(365, days))
    offset = timedelta(minutes=max(-720, min(840, tz)))
    now = utcnow()
    today = now.astimezone(timezone(offset)).date()
    span = max(days * 2, 365 if year else 0)
    # 多读一天，给时区留余量；精确的日期切分在 usage.build 里按调用方时区做
    events = events_since(db, me, now - timedelta(days=span + 1))
    people = {uid: usage.Person(uid, name, role or "") for uid, name, role in db.execute(
        select(AppUser.id, AppUser.display_name, Role.name).outerjoin(Role, Role.id == AppUser.role_id)
        .where(AppUser.company_id == me.company_id))}
    total_users = int(db.scalar(select(func.count()).select_from(AppUser).where(
        AppUser.is_active.is_(True), AppUser.company_id == me.company_id)) or 0)
    return usage.build(events, today, days, offset, people, total_users, events if year else None)


@router.get("/no-result")
def no_result(days: int = Query(7), me: CurrentUser = Depends(_read), db: Session = Depends(get_db)):
    """没答上来的问题：查了资料却一条没用上的。这个数要读成资料缺口的线索，不是错误率。"""
    since = utcnow() - timedelta(days=max(1, min(90, days)))
    rows = db.execute(
        select(QaMessage.question, QaMessage.rewritten_query, QaMessage.at, QaMessage.no_result_hints)
        .join(QaSession, QaSession.id == QaMessage.session_id)
        .where(QaMessage.at >= since, QaMessage.no_result_hints.is_not(None), QaSession.company_id == me.company_id)
        .order_by(QaMessage.at.desc()).limit(500)).all()
    groups: dict[str, dict] = {}
    for question, rewritten, at, hints in rows:
        key = rewritten or question
        g = groups.get(key)
        if g is None:
            groups[key] = {"question": key, "count": 1, "lastAt": at, "hints": hints}
        else:
            g["count"] += 1
            g["lastAt"] = max(g["lastAt"], at)
    out = sorted(groups.values(), key=lambda g: -g["count"])[:50]
    return [{**g, "lastAt": g["lastAt"].isoformat()} for g in out]
