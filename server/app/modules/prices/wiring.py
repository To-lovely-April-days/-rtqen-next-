"""价格库接到别的块上的那几处（启动时 ``wire()`` 登记，能反复调）：

- 后台首页的「价格库概况」（``admin_home.service.register_price_overview``）：现行版本里有多少条价、几家供应商、
  哪些价格该更新了、最近传了什么、这个月传了几次。老系统 AdminHomeService.PricesAsync。
- 首页「今天的正事」里价格那两类候选（``home.service.register_candidates``）：近两周更新的价格表涨跌了什么、
  管价格的人还会看到哪张表很久没更新。老系统 HomeService.CandidatesAsync 的第 ① 段。

那两块没装时就不登记，不影响价格库自己。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.prices import service
from app.modules.prices.models import PriceItem, PriceTable, PriceVersion

log = logging.getLogger("rtqen.prices.wiring")

STALE_TAKE = 8      # 「该更新的价格」列几条
RECENT_TAKE = 5     # 「最近上传」列几条


# ── 后台首页：价格库概况 ───────────────────────────────────

def admin_overview(db: Session, me: CurrentUser) -> dict[str, Any]:
    """现行版本里的价格（旧版本只用来看历史，不算）、多久没更新、最近上传、这个月上传了几次。
    「助手查了几次价格」由后台首页那块自己数。"""
    from app.modules.admin_home import logic

    tables = db.execute(select(PriceTable.id, PriceTable.name, PriceTable.current_version_id).where(
        PriceTable.company_id == me.company_id, PriceTable.current_version_id.is_not(None))).all()
    current = [t.current_version_id for t in tables]
    table_ids = [t.id for t in tables]
    names = {t.id: t.name for t in tables}
    now = logic.cn_now()
    today = now.date()
    version_dates = dict(db.execute(select(PriceVersion.id, PriceVersion.version_date)
                                    .where(PriceVersion.id.in_(current))).all()) if current else {}
    items = db.execute(select(PriceItem.name, PriceItem.spec, PriceItem.group, PriceItem.supplier, PriceItem.price_date,
                              PriceItem.version_id).where(PriceItem.version_id.in_(current))).all() if current else []
    stale_count, stale = logic.stale(
        ((i.name, i.spec, i.group, i.supplier, logic.price_date_of(i.price_date, version_dates.get(i.version_id, today)))
         for i in items), today, STALE_TAKE)
    recent = db.scalars(select(PriceVersion).where(PriceVersion.table_id.in_(table_ids))
                        .order_by(PriceVersion.uploaded_at.desc()).limit(RECENT_TAKE)).all() if table_ids else []
    # 本月 1 号 0 点按北京时间算，拿去查库要转成 UTC
    month_utc = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    this_month = list(db.scalars(select(PriceVersion.item_count).where(
        PriceVersion.table_id.in_(table_ids), PriceVersion.uploaded_at >= month_utc)).all()) if table_ids else []
    return {
        "items": len(items),
        "suppliers": len({i.supplier for i in items if i.supplier and i.supplier.strip()}),
        "staleCount": stale_count, "stale": stale,
        "recent": [{"file": v.file_name, "table": names.get(v.table_id, ""), "date": v.version_date.isoformat(),
                    "uploadedAt": v.uploaded_at.isoformat(), "items": v.item_count} for v in recent],
        "uploadsThisMonth": len(this_month), "itemsThisMonth": sum(this_month),
    }


# ── 首页：价格那两类正事 ───────────────────────────────────

def _trim(x: Any, places: int) -> str:
    """12.50 → 12.5，3.00 → 3（老系统的 0.# / 0.## 写法）。"""
    try:
        s = f"{float(x):.{places}f}"
    except (TypeError, ValueError):
        return str(x)
    return s.rstrip("0").rstrip(".") if "." in s else s


def _md(d: Any) -> str:
    return f"{d.month}月{d.day}日"


def home_candidates(db: Session, me: CurrentUser, hay: list[str], now: datetime) -> list[Any]:
    """近两周更新的价格表（系统比过新旧版本），和管价格的人要知道的「哪张表很久没更新」。"""
    from app.modules.home import brief
    from app.modules.home.service import mentioned

    if not (me.has(P.PRICE_VIEW) or me.has(P.PRICE_MANAGE)):
        return []
    out: list[Any] = []
    since = now.astimezone(timezone.utc) - timedelta(days=14)
    versions = db.execute(
        select(PriceTable.name, PriceVersion.diff, PriceVersion.version_date)
        .join(PriceVersion, PriceTable.current_version_id == PriceVersion.id)
        .where(PriceTable.company_id == me.company_id, PriceVersion.uploaded_at >= since)
        .order_by(PriceVersion.uploaded_at.desc()).limit(4)).all()
    i = 0
    for name, diff_text, version_date in versions:
        try:
            diff = json.loads(diff_text or "{}")
        except ValueError:
            continue
        if not isinstance(diff, dict):
            continue
        up, down = int(diff.get("up") or 0), int(diff.get("down") or 0)
        if up + down == 0:
            continue
        tops = [t for t in diff.get("top") or [] if isinstance(t, dict) and isinstance(t.get("pct"), (int, float))]
        top = max(tops, key=lambda t: abs(t["pct"]), default=None)
        hit = next((t for t in tops if mentioned(str(t.get("name") or ""), hay)), None)
        focus = hit or top
        if focus is None:
            badge, what = f"{up} 涨 {down} 跌", ""
        else:
            badge = f"{'+' if focus['pct'] > 0 else ''}{_trim(focus['pct'], 1)}%"
            what = f"{focus.get('name') or ''}{' ' + focus['spec'] if focus.get('spec') else ''}"
        facts = f"价格表《{name}》{_md(version_date)} 更新：上涨 {up} 项、下降 {down} 项"
        if focus is not None:
            supplier = f"（{focus['supplier']}）" if focus.get("supplier") else ""
            facts += f"；{what}{supplier} 从 {_trim(focus.get('old'), 2)} 到 {_trim(focus.get('new'), 2)}（{badge}）"
        if hit is not None:
            facts += "；这个物料他最近问过或在跟"
        i += 1
        out.append(brief.Candidate(
            f"P{i}", "price", "📈", badge, "ok" if focus is not None and focus["pct"] < 0 else "up", facts,
            f"《{name}》价格更新了" if focus is None else f"{what} {'涨价' if focus['pct'] > 0 else '降价'}了",
            f"《{name}》上涨 {up} 项、下降 {down} 项", "看看",
            f"价格表《{name}》最近更新了，哪些物料涨价最多？" if focus is None
            else f"{what} 最近价格变了，对我在估的设备材料成本有什么影响？"))
    if me.has(P.PRICE_MANAGE):                           # 管价格的：哪些表很久没更新
        months = service.stale_months(db)
        year, month = now.year, now.month - months
        while month <= 0:
            year, month = year - 1, month + 12
        last_day = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                    31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
        cutoff = now.date().replace(year=year, month=month, day=min(now.day, last_day))
        stale = db.execute(
            select(PriceTable.name, PriceVersion.version_date)
            .join(PriceVersion, PriceTable.current_version_id == PriceVersion.id)
            .where(PriceTable.company_id == me.company_id, PriceVersion.version_date < cutoff)
            .order_by(PriceVersion.version_date).limit(2)).all()
        for name, version_date in stale:
            m = (now.year - version_date.year) * 12 + now.month - version_date.month
            when = f"{version_date.year}年{version_date.month}月"
            i += 1
            out.append(brief.Candidate(
                f"P{i}", "stale", "🗂️", f"{m} 个月", "warn",
                f"价格表《{name}》最近一版是 {when}，已经 {m} 个月没更新",
                f"《{name}》该更新了", f"最近一版是 {when}", "看看", f"《{name}》里哪些价格最可能已经过时？"))
    return out


# ── 登记 ─────────────────────────────────────────────────

def wire() -> None:
    try:
        from app.modules.admin_home import service as admin_home
    except ImportError:
        log.info("后台首页那块没装，价格库概况不登记")
    else:
        admin_home.register_price_overview(admin_overview)
    try:
        from app.modules.home import service as home
    except ImportError:
        log.info("首页那块没装，价格的近况不登记")
    else:
        home.register_candidates(home_candidates)
