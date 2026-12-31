"""后台首页按角色拼块用到的纯逻辑（老系统 Logic/AdminHomeLogic.cs）：各部门用量、本部门每个人用了多少、
价格多久没更新、助手查了几次价格、今天各钟点、回答用时。取数在 service.py；这里只算，方便测。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

# 价格超过这么多天没更新，算「该更新」
STALE_DAYS = 180
# 没分部门的人归到这一组
NO_DEPT = "未分配部门"

# 算「查资料」的工具：公司资料、标准、文献、价格、台账、联网搜索和读网页、读原文。
# 新系统的工具名是 search_knowledge / web_search / open_webpage / read_document；老数据里是 search_* / fetch_url / query_projects。
_LOOKUP_NAMES = ("fetch_url", "open_webpage", "query_projects", "read_document")
# 查价格的工具（老的叫 search_prices；新的照约定叫 price_search）
PRICE_TOOLS = ("search_prices", "price_search")


@dataclass(frozen=True)
class Call:
    """一次调用：谁、什么时候、算哪个功能（stats.usage.module_of 认出来的）。"""
    user_id: uuid.UUID
    at: datetime
    module: str


def _utc(t: datetime) -> datetime:
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def departments(users: Iterable[tuple[uuid.UUID, uuid.UUID | None]], dept_names: dict[uuid.UUID, str],
                calls: Iterable[Call], start: datetime, prev_start: datetime) -> list[dict[str, Any]]:
    """各部门：人数（在用账号）、本期用过的人、本期调用、上期调用。按本期调用从多到少。
    本期 = [start, 现在)，上期 = [prev_start, start)。"""
    dept_of = {uid: dept_names.get(did, NO_DEPT) if did is not None else NO_DEPT for uid, did in users}
    cur: dict[str, int] = {}
    prev: dict[str, int] = {}
    active: dict[str, set[uuid.UUID]] = {}
    for c in calls:
        dept = dept_of.get(c.user_id)
        if dept is None:
            continue                                   # 已删除或不在名单里的账号不算
        if _utc(c.at) >= start:
            cur[dept] = cur.get(dept, 0) + 1
            active.setdefault(dept, set()).add(c.user_id)
        elif _utc(c.at) >= prev_start:
            prev[dept] = prev.get(dept, 0) + 1
    members: dict[str, int] = {}
    for dept in dept_of.values():
        members[dept] = members.get(dept, 0) + 1
    rows = [{"name": name, "members": n, "active": len(active.get(name, ())), "calls": cur.get(name, 0),
             "prevCalls": prev.get(name, 0)} for name, n in members.items()]
    rows.sort(key=lambda r: (-r["calls"], -r["members"], r["name"]))
    return rows


def people(users: Iterable[tuple[uuid.UUID, str]], calls: Iterable[Call], start: datetime) -> list[dict[str, Any]]:
    """本部门每个人：本期调用次数、最近一次用（所有时间里最近的一次）。用得多的在前，没用过的排最后。"""
    calls = list(calls)
    rows = []
    for uid, name in users:
        mine = [_utc(c.at) for c in calls if c.user_id == uid]
        rows.append({"userId": uid, "name": name, "calls": sum(1 for t in mine if t >= start),
                     "lastAt": max(mine) if mine else None})
    rows.sort(key=lambda r: (-r["calls"], -(r["lastAt"].timestamp() if r["lastAt"] else float("-inf")), r["name"]))
    return rows


def modules(calls: Iterable[Call], start: datetime) -> list[tuple[str, int]]:
    """本期按功能分：调用次数从多到少。"""
    counts: dict[str, int] = {}
    for c in calls:
        if _utc(c.at) >= start:
            counts[c.module] = counts.get(c.module, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


def price_date_of(item_date: date | None, version_date: date) -> date:
    """价格的日期：采购记录里每行自己的日期优先，没有就用这版价格表的日期。"""
    return item_date or version_date


def is_stale(d: date, today: date) -> bool:
    return (today - d).days > STALE_DAYS


def months_old(d: date, today: date) -> int:
    """旧了几个月（不满一个月算 0）。"""
    m = (today.year - d.year) * 12 + today.month - d.month
    if today.day < d.day:
        m -= 1
    return max(0, m)


def stale(items: Iterable[tuple[str, str | None, str | None, str | None, date]], today: date,
          take: int) -> tuple[int, list[dict[str, Any]]]:
    """该更新的价格：同一个物料（名称 + 规格）只看它最新的那个价；最新的也旧了才算。最旧的在前。
    items 的每一项是（名称, 规格, 分组, 供应商, 日期）。"""
    latest: dict[tuple[str, str], tuple[str, str | None, str | None, str | None, date]] = {}
    for it in items:
        key = (it[0].strip(), (it[1] or "").strip())
        if key not in latest or it[4] > latest[key][4]:
            latest[key] = it
    old = sorted((it for it in latest.values() if is_stale(it[4], today)), key=lambda it: (it[4], it[0]))
    top = [{"name": n, "spec": s, "group": g, "supplier": sup, "date": d.isoformat(), "months": months_old(d, today)}
           for n, s, g, sup, d in old[:take]]
    return len(old), top


def _payload(payload: Any) -> dict[str, Any] | None:
    """存下来的 payload：新库里是字典，老数据、老测试里是 JSON 文字。坏的、不是对象的当没有。"""
    if isinstance(payload, str):
        if not payload:
            return None
        try:
            payload = json.loads(payload)
        except ValueError:
            return None
    return payload if isinstance(payload, dict) else None


def _step_tools(payload: Any) -> list[str]:
    p = _payload(payload)
    steps = p.get("steps") if p else None
    if not isinstance(steps, list):
        return []
    return [s["tool"] for s in steps if isinstance(s, dict) and isinstance(s.get("tool"), str)]


def count_tool(payload: Any, tool: str | tuple[str, ...]) -> int:
    """一条回答里调了几次某个工具（数 payload 里 steps 的 tool；坏的、没有的当 0）。"""
    names = (tool,) if isinstance(tool, str) else tool
    return sum(1 for t in _step_tools(payload) if t in names)


def is_lookup(tool: str | None) -> bool:
    return tool is not None and (tool.startswith("search_") or tool.endswith("_search") or tool in _LOOKUP_NAMES)


def lookups(payload: Any) -> int:
    """一条回答里查了几次资料。"""
    return sum(1 for t in _step_tools(payload) if is_lookup(t))


def hours(local_times: Iterable[datetime], start: int = 8, end: int = 20) -> list[tuple[int, int]]:
    """今天每个钟点的调用次数（按北京时间的钟点）：start 点到 end 点，每小时一格；
    早于 start 的算进第一格、晚于 end 的算进最后一格。"""
    counts = [0] * (end - start + 1)
    for t in local_times:
        counts[max(start, min(end, t.hour)) - start] += 1
    return [(start + i, n) for i, n in enumerate(counts)]


def seconds_of(payload: Any) -> float | None:
    """一条回答用了多少秒（payload 里的 seconds；没有或坏的返回 None）。"""
    p = _payload(payload)
    v = p.get("seconds") if p else None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
        return None
    return float(v)


# 公司在国内，「今天」「本月」按北京时间算（容器里一般是 UTC）
CN = timezone(timedelta(hours=8))


def cn_now(now: datetime | None = None) -> datetime:
    return _utc(now or datetime.now(timezone.utc)).astimezone(CN)
