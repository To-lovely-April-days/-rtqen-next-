"""使用统计按天汇总（统计页的数据源）：每天各功能的调用、本期与上期的汇总、按人员、一年活跃热力图。
照搬老系统 Logic/UsageDaily.cs，纯逻辑，方便单独测。数据源是操作记录——每次调用都已经记了，这里只换个切面读。

口径：
- 一次提问算一次。新系统的对话只在 **答完** 时记一条 ``qa.assistant.complete``（没有老的 ``qa.assistant.start``），
  所以新记录按「答完一次算一次」数；喊停的、出错的那几问不记，也就不算。
  从老库导过来的记录还是老口径：``qa.assistant.start`` / ``qa.multi_agent.start`` / ``qa.ask`` 算一次，
  老的 ``qa.assistant.complete``（明细里带 rounds）只用来算命中率，不重复数。
- 出文档：老系统按模板出（``gen.chat`` / ``gen.render`` / ``clause.assemble``），新系统不按模板出了，
  是助手在对话里做文件，每做成一份记一条 ``qa.file.made``（明细里有 kind：docx / xlsx / pptx / png……）。
  新记录按「做成一份算一次」数，「生成文档 N 份」里按文件种类分（Word、Excel、PPT……），老记录还按模板名分。
  ``qa.image.made`` 不另数：出的每张图已经各记了一条 ``qa.file.made``（kind=png）。
  做文件的那一问本身还会按「检索问答」数一次（答完那条），和老系统里出文档单独算一次调用是一个意思。
- 命中率只看查过资料的提问：回答了 /（回答了 + 如实说没找到）；
- 「没答上来」= 查了资料却如实说没找到的次数——这是资料缺口，不是故障；
- 日期按调用方时区切（中国是 +8），不然晚上八点后的调用会算到第二天。
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.core.beijing import to_beijing

# 动作 → 功能（界面文案不出现技术名称）。顺序有意义：先匹配的先算。
_MAP: tuple[tuple[str, str], ...] = (
    ("qa.ask", "检索问答"), ("retrieve.query", "检索问答"),
    ("project.search", "项目查询"), ("project.get", "项目查询"),
    ("gen.chat", "出文档"), ("gen.render", "出文档"), ("clause.assemble", "出文档"),
    ("qa.file.made", "出文档"),
    ("translate.", "翻译"), ("case.", "故障案例"), ("ticket.", "报修工单"),
)

MODULES: tuple[str, ...] = ("检索问答", "项目查询", "出文档", "故障案例", "翻译", "报修工单")

DELETED_USER = "已删除账号"


@dataclass(frozen=True)
class Event:
    """一条操作记录。``detail`` 是库里那份 JSON（字典），老测试里给的是 JSON 文字，两种都认。"""
    at: datetime
    action: str
    user_id: uuid.UUID | None = None
    detail: Any = None


@dataclass(frozen=True)
class Person:
    user_id: uuid.UUID
    name: str
    role: str


def detail_of(e: Event) -> dict[str, Any]:
    d = e.detail
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            return {}
    return d if isinstance(d, dict) else {}


def module_of(e: Event) -> str | None:
    """这条记录算哪个功能；不算调用的（登录、管理操作、问答收尾记录等）返回 None。"""
    if e.action == "qa.assistant.start":
        return "检索问答"
    if e.action == "qa.assistant.complete":
        # 新系统：答完一次记一条，就按它数。老库导来的带 rounds，那一问已经在 start 上数过了
        return None if "rounds" in detail_of(e) else "检索问答"
    if e.action == "qa.multi_agent.start":
        return "项目查询" if detail_of(e).get("intent") == "ledger" else "检索问答"
    for prefix, module in _MAP:
        if e.action.startswith(prefix):
            return module
    return None


def answered_of(e: Event) -> bool | None:
    """知识问答的结果：True=答上了，False=如实说没找到，None=不是知识问答的结果记录。"""
    d = detail_of(e)
    if not d:
        return None
    # 只有查过资料的提问才带 answered（寒暄、纯通用知识不计入命中率）
    is_result = e.action in ("qa.ask", "qa.assistant.complete") or (
        e.action == "qa.multi_agent.complete" and d.get("intent") == "knowledge")
    if not is_result:
        return None
    v = d.get("answered")
    return v if isinstance(v, bool) else None


def template_of(detail: Any) -> str | None:
    """出文档记录里的模板名（键是 Name 或 name）。"""
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            return None
    if not isinstance(detail, dict):
        return None
    for k, v in detail.items():
        if isinstance(k, str) and k.lower() == "name" and isinstance(v, str):
            return v
    return None


# 助手做的文件：种类 → 统计页上的叫法（「生成文档」那一格按这个分）
_KIND_LABELS = {"docx": "Word", "doc": "Word", "xlsx": "Excel", "csv": "Excel", "pptx": "PPT", "pdf": "PDF",
                "png": "图片", "jpg": "图片", "jpeg": "图片", "svg": "图片", "md": "文本", "txt": "文本", "html": "网页",
                "dwxmz": "流程图", "dxf": "图纸", "step": "三维模型"}


def doc_label_of(e: Event) -> str | None:
    """这条记录算出了一份什么文档；不是出文档的返回 None。
    老的按模板出（gen.render）给模板名；新的助手做文件（qa.file.made）给文件种类。都认不出来的归「其他」。"""
    if e.action == "gen.render":
        return template_of(e.detail) or "其他"
    if e.action == "qa.file.made":
        kind = detail_of(e).get("kind")
        kind = kind.strip().lower() if isinstance(kind, str) else ""
        return _KIND_LABELS.get(kind) or (kind.upper() if kind else "其他")
    return None


def _utc(t: datetime) -> datetime:
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def build(events: list[Event], today: date, days: int, offset: timedelta, people: dict[uuid.UUID, Person],
          total_users: int, year_events: list[Event] | None = None) -> dict[str, Any]:
    """汇总。today 为调用方时区的今天；本期 = 含今天在内的最近 days 天，上期 = 再往前同样天数。
    year_events 为空就不算热力图（只在需要时多读一年的记录）。返回的就是给界面的那份（camelCase）。"""
    start = today - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    tz = timezone(offset)

    def local(t: datetime) -> date:
        return _utc(t).astimezone(tz).date()

    tagged = [(e, local(e.at), module_of(e)) for e in events]
    cur = [(e, d, m) for e, d, m in tagged if start <= d <= today]
    prev = [(e, d, m) for e, d, m in tagged if prev_start <= d < start]

    by_day: dict[date, dict[str, int]] = {}
    for _, d, m in cur:
        if m is not None:
            mods = by_day.setdefault(d, {})
            mods[m] = mods.get(m, 0) + 1
    day_rows = []
    d = start
    while d <= today:
        mods = by_day.get(d, {})
        day_rows.append({"date": d.isoformat(), "total": sum(mods.values()), "modules": mods})
        d += timedelta(days=1)

    def calls(xs) -> int:
        return sum(1 for _, _, m in xs if m is not None)

    def users(xs) -> int:
        return len({e.user_id for e, _, m in xs if m is not None and e.user_id is not None})

    def hit(xs) -> tuple[float | None, int]:
        results = [a for a in (answered_of(e) for e, _, _ in xs) if a is not None]
        yes = sum(1 for a in results if a)
        return (round(100.0 * yes / len(results), 1) if results else None), len(results) - yes

    def renders(xs) -> list[str]:
        return [x for x in (doc_label_of(e) for e, _, _ in xs) if x is not None]

    hit_rate, no_res = hit(cur)
    prev_hit, prev_no_res = hit(prev)
    cur_renders = renders(cur)
    by_template: dict[str, int] = {}
    for name in cur_renders:
        by_template[name] = by_template.get(name, 0) + 1
    by_template = dict(sorted(by_template.items(), key=lambda kv: -kv[1]))

    totals = {
        "calls": calls(cur), "prevCalls": calls(prev), "activeUsers": users(cur), "prevActiveUsers": users(prev),
        "totalUsers": total_users, "hitRate": hit_rate, "prevHitRate": prev_hit, "noResult": no_res,
        "prevNoResult": prev_no_res, "docs": len(cur_renders), "prevDocs": len(renders(prev)),
        "docsByTemplate": by_template,
    }

    def count_modules(xs) -> dict[str, int]:
        out: dict[str, int] = {}
        for _, _, m in xs:
            if m is not None:
                out[m] = out.get(m, 0) + 1
        return out

    cur_mods, prev_mods = count_modules(cur), count_modules(prev)
    module_rows = sorted(
        ({"name": m, "n": cur_mods.get(m, 0), "prev": prev_mods.get(m, 0)} for m in MODULES
         if cur_mods.get(m, 0) > 0 or prev_mods.get(m, 0) > 0),
        key=lambda r: -r["n"])

    per_user: dict[uuid.UUID, list[tuple[Event, str]]] = {}
    for e, _, m in cur:
        if e.user_id is not None and m is not None:
            per_user.setdefault(e.user_id, []).append((e, m))
    person_rows = []
    for uid, xs in per_user.items():
        p = people.get(uid)
        mods: dict[str, int] = {}
        for _, m in xs:
            mods[m] = mods.get(m, 0) + 1
        person_rows.append({"userId": str(uid), "name": p.name if p else DELETED_USER, "role": p.role if p else "",
                            "n": len(xs), "modules": mods, "lastAt": max(_utc(e.at) for e, _ in xs).isoformat()})
    person_rows.sort(key=lambda r: -r["n"])
    person_rows = person_rows[:20]

    year = None
    if year_events is not None:
        y_from = today - timedelta(days=364)
        counts: dict[date, int] = {}
        for e in year_events:
            if module_of(e) is None:
                continue
            d = local(e.at)
            if y_from <= d <= today:
                counts[d] = counts.get(d, 0) + 1
        days_list = []
        streak = longest = 0
        d = y_from
        while d <= today:
            n = counts.get(d, 0)
            days_list.append({"date": d.isoformat(), "n": n})
            streak = streak + 1 if n > 0 else 0
            longest = max(longest, streak)
            d += timedelta(days=1)
        busiest = None
        if counts:
            by_weekday: dict[int, int] = {}
            for d, n in counts.items():
                wd = (d.weekday() + 1) % 7            # 和界面一致：周日 0 … 周六 6
                by_weekday[wd] = by_weekday.get(wd, 0) + n
            busiest = max(by_weekday.items(), key=lambda kv: kv[1])[0]
        year = {"days": days_list, "total": sum(counts.values()), "activeDays": len(counts),
                "longestStreak": longest, "busiestWeekday": busiest}

    return {"from": start.isoformat(), "to": today.isoformat(), "days": day_rows, "totals": totals,
            "moduleRows": module_rows, "people": person_rows, "year": year}


# ── 按周（老的 /api/stats/usage）──────────────────────────────

# 按周那张老表的分法（和按天的略有不同：出文档叫「方案生成」「报价合同」），照老接口保留
_WEEK_MAP: tuple[tuple[str, str], ...] = (
    ("qa.ask", "检索问答"), ("qa.multi_agent.start", "检索问答"), ("qa.assistant.start", "检索问答"),
    ("retrieve.query", "检索问答"),
    ("project.search", "项目查询"), ("project.get", "项目查询"),
    ("gen.", "方案生成"), ("qa.file.made", "方案生成"), ("clause.assemble", "报价合同"),
    ("translate.", "翻译"), ("case.", "故障案例"), ("ticket.", "报修工单"),
)
WEEK_MODULES: tuple[str, ...] = ("检索问答", "项目查询", "方案生成", "报价合同", "翻译", "故障案例", "报修工单")


def start_of_week(t: datetime) -> date:
    """这一周的周一（按北京的日期算）。"""
    d = to_beijing(t).date()
    return d - timedelta(days=d.weekday())


def week_module_of(e: Event) -> str | None:
    if e.action == "qa.assistant.complete":
        return None if "rounds" in detail_of(e) else "检索问答"
    for prefix, module in _WEEK_MAP:
        if e.action.startswith(prefix):
            return module
    return None


def weekly(events: list[Event]) -> list[dict[str, Any]]:
    """按周：各功能调用次数、活跃人数、命中率、无结果比例。"""
    groups: dict[date, list[Event]] = {}
    for e in events:
        groups.setdefault(start_of_week(e.at), []).append(e)
    out = []
    for week in sorted(groups):
        xs = groups[week]
        mods = {m: 0 for m in WEEK_MODULES}
        for e in xs:
            m = week_module_of(e)
            if m is not None:
                mods[m] += 1
        results = [a for a in (answered_of(e) for e in xs) if a is not None]
        yes = sum(1 for a in results if a)
        no = len(results) - yes
        out.append({
            "weekStart": week.isoformat(), "modules": mods, "totalCalls": sum(mods.values()),
            "activeUsers": len({e.user_id for e in xs if e.user_id is not None}),
            # 命中率 = 查了资料且给出回答的占比；无结果 = 如实返回未找到的占比（不是故障率）
            "hitRate": round(100.0 * yes / len(results), 1) if results else None,
            "noResultRate": round(100.0 * no / len(results), 1) if results else None,
        })
    return out
