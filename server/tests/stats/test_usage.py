"""使用统计的口径（老系统 UsageDailyTests 翻过来的，加上新系统动作名的口径）。"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone

from app.modules.stats import usage
from app.modules.stats.usage import Event, Person, build

CN = timedelta(hours=8)
TODAY = date(2026, 11, 17)
A, B = uuid.uuid4(), uuid.uuid4()


def E(day: str, hour_cn: int, action: str, user=None, detail=None, as_text: bool = True) -> Event:
    at = datetime.fromisoformat(day).replace(hour=hour_cn, tzinfo=timezone(CN)).astimezone(timezone.utc)
    if detail is not None and as_text:
        detail = json.dumps(detail)            # 老库的明细是 JSON 文字（中文转义过）
    return Event(at, action, user, detail)


def run(xs, days=7, year=False):
    return build(xs, TODAY, days, CN, {A: Person(A, "张工", "工程师")}, 5, xs if year else None)


def test_counts_questions_by_start_and_hit_rate_by_knowledge_complete():
    r = run([
        E("2026-11-17", 9, "qa.multi_agent.start", A, {"intent": "knowledge"}),
        E("2026-11-17", 9, "qa.multi_agent.complete", A, {"intent": "knowledge", "answered": True}),
        E("2026-11-17", 10, "qa.multi_agent.start", A, {"intent": "knowledge"}),
        E("2026-11-17", 10, "qa.multi_agent.complete", A, {"intent": "knowledge", "answered": False}),
        E("2026-11-16", 10, "qa.multi_agent.start", B, {"intent": "ledger"}),
        E("2026-11-16", 10, "qa.multi_agent.complete", B, {"intent": "ledger", "answered": True}),
        E("2026-11-16", 11, "auth.login", B),
    ])
    assert r["totals"]["calls"] == 3
    assert r["totals"]["hitRate"] == 50.0
    assert r["totals"]["noResult"] == 1
    assert r["totals"]["activeUsers"] == 2
    rows = {m["name"]: m["n"] for m in r["moduleRows"]}
    assert rows == {"检索问答": 2, "项目查询": 1}
    assert next(p for p in r["people"] if p["userId"] == str(B))["name"] == "已删除账号"
    assert next(p for p in r["people"] if p["userId"] == str(A))["role"] == "工程师"


def test_splits_days_in_caller_timezone_and_compares_previous_period():
    # 北京时间 0 点在 UTC 还是前一天——要按北京时间算到 11-17
    r = run([
        E("2026-11-17", 0, "translate.text", A),
        E("2026-11-10", 23, "translate.text", A),     # 本期第一天（11-11）之前 → 上期
    ])
    assert len(r["days"]) == 7
    assert r["from"] == "2026-11-11" and r["to"] == "2026-11-17"
    assert r["days"][-1]["total"] == 1
    assert r["totals"]["calls"] == 1
    assert r["totals"]["prevCalls"] == 1


def test_template_names_survive_escaped_json_and_year_has_streak():
    r = run([
        E("2026-11-15", 9, "gen.render", A, {"Name": "技术协议"}),
        E("2026-11-16", 9, "gen.render", A, {"Name": "技术协议"}),
        E("2026-11-17", 9, "gen.chat", A),
    ], year=True)
    assert r["totals"]["docs"] == 2
    assert r["totals"]["docsByTemplate"]["技术协议"] == 2
    assert len(r["year"]["days"]) == 365
    assert r["year"]["longestStreak"] == 3
    assert r["year"]["activeDays"] == 3
    assert r["year"]["busiestWeekday"] in (0, 1, 2)     # 11-15 周日、11-16 周一、11-17 周二 各一次


def test_new_chat_counts_one_call_per_completed_answer():
    """新系统只在答完时记 qa.assistant.complete（明细是字典，没有 rounds）：按它数；查过资料的才进命中率。"""
    r = run([
        E("2026-11-17", 9, "qa.assistant.complete", A, {"steps": 2, "evidence": 3, "cited": 1, "unverified": 0,
                                                        "answered": True}, as_text=False),
        E("2026-11-17", 10, "qa.assistant.complete", A, {"steps": 1, "evidence": 2, "cited": 0, "unverified": 0,
                                                         "answered": False}, as_text=False),
        E("2026-11-17", 11, "qa.assistant.complete", B, {"steps": 0, "evidence": 0, "cited": 0, "unverified": 0},
          as_text=False),                                  # 寒暄：算一次调用，不进命中率
        E("2026-11-17", 11, "qa.assistant.ask", B, {"question": "让不让用", "options": 2}, as_text=False),
        E("2026-11-17", 12, "tool.web_search", B, {"query": "x"}, as_text=False),
        E("2026-11-17", 12, "retrieve.query", B, {"query": "x"}, as_text=False),
        E("2026-11-17", 13, "doc.upload", B, None),
    ])
    assert r["totals"]["calls"] == 4                     # 三次答完 + 一次直接查资料
    assert r["totals"]["hitRate"] == 50.0 and r["totals"]["noResult"] == 1
    assert r["moduleRows"] == [{"name": "检索问答", "n": 4, "prev": 0}]


def test_imported_old_assistant_records_are_not_counted_twice():
    """老库导来的：start 算一次；老的 complete（带 rounds）只用来算命中率。"""
    xs = [
        E("2026-11-17", 9, "qa.assistant.start", A, {"level": "standard"}),
        E("2026-11-17", 9, "qa.assistant.complete", A, {"rounds": 3, "steps": 2, "cited": 1, "answered": True}),
    ]
    r = run(xs)
    assert r["totals"]["calls"] == 1
    assert r["totals"]["hitRate"] == 100.0
    assert usage.module_of(xs[1]) is None


def test_week_starts_on_beijing_monday():
    """北京周一早上七点（UTC 还是周日）算这一周的。"""
    from datetime import date, datetime, timezone

    assert usage.start_of_week(datetime(2026, 12, 27, 23, 0, tzinfo=timezone.utc)) == date(2026, 12, 28)
    assert usage.start_of_week(datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc)) == date(2026, 12, 21)


def test_weekly_groups_by_monday_and_reports_rates():
    xs = [
        E("2026-11-16", 10, "qa.assistant.complete", A, {"answered": True}, as_text=False),     # 周一
        E("2026-11-17", 10, "qa.assistant.complete", B, {"answered": False}, as_text=False),
        E("2026-11-17", 11, "translate.text", B),
        E("2026-11-10", 10, "case.create", A),
        E("2026-11-10", 11, "auth.login", A),
    ]
    weeks = usage.weekly(xs)
    assert [w["weekStart"] for w in weeks] == ["2026-11-09", "2026-11-16"]
    last = weeks[-1]
    assert last["modules"]["检索问答"] == 2 and last["modules"]["翻译"] == 1 and last["totalCalls"] == 3
    assert last["activeUsers"] == 2
    assert last["hitRate"] == 50.0 and last["noResultRate"] == 50.0
    assert weeks[0]["hitRate"] is None and weeks[0]["modules"]["故障案例"] == 1


def test_files_the_assistant_makes_count_as_documents():
    """新系统不按模板出文档了，是助手在对话里做文件（qa.file.made，明细里有种类）：算「出文档」，按种类分。
    出图另记的 qa.image.made 不重复数（每张图已经有一条 qa.file.made）。"""
    r = run([
        E("2026-11-17", 9, "qa.file.made", A, {"kind": "docx", "name": "技术协议.docx", "size": 1}, as_text=False),
        E("2026-11-17", 10, "qa.file.made", A, {"kind": "xlsx", "name": "对比.xlsx", "size": 1}, as_text=False),
        E("2026-11-17", 11, "qa.file.made", A, {"kind": "csv", "name": "对比.csv", "size": 1}, as_text=False),
        E("2026-11-16", 9, "qa.file.made", B, {"kind": "png", "name": "图.png", "size": 1}, as_text=False),
        E("2026-11-16", 9, "qa.image.made", B, {"title": "图", "count": 1, "edit": False}, as_text=False),
        E("2026-11-16", 10, "qa.file.made", B, {"name": "不知道.bin"}, as_text=False),
        E("2026-11-15", 9, "gen.render", A, {"Name": "技术协议"}),             # 老库导来的还按模板名
        E("2026-11-09", 9, "qa.file.made", A, {"kind": "pptx"}, as_text=False),   # 上期
    ])
    t = r["totals"]
    assert (t["docs"], t["prevDocs"], t["calls"], t["prevCalls"]) == (6, 1, 6, 1)
    assert t["docsByTemplate"] == {"Excel": 2, "Word": 1, "图片": 1, "其他": 1, "技术协议": 1}
    assert r["moduleRows"] == [{"name": "出文档", "n": 6, "prev": 1}]
    assert next(p for p in r["people"] if p["userId"] == str(A))["modules"] == {"出文档": 4}
    assert usage.weekly([E("2026-11-17", 9, "qa.file.made", A, {"kind": "docx"}, as_text=False)])[0]["modules"]["方案生成"] == 1
