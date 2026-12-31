"""后台首页的纯逻辑（老系统 AdminHomeLogicTests、WeekRecapTests 里「数查了几次资料」翻过来的）。"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.modules.admin_home import logic
from app.modules.admin_home.logic import Call

NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone(timedelta(hours=8)))
FROM, PREV_FROM = NOW - timedelta(days=30), NOW - timedelta(days=60)
A, B, C, GONE = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
SALES, SERVICE = uuid.uuid4(), uuid.uuid4()


def call(u, days_ago, m="检索问答"):
    return Call(u, NOW - timedelta(days=days_ago), m)


def test_departments_members_active_calls_prev():
    users = [(A, SALES), (B, SALES), (C, None)]
    names = {SALES: "售前部", SERVICE: "售后部"}
    calls = [call(A, 1), call(A, 2), call(B, 40), call(C, 3), call(GONE, 1)]
    rows = logic.departments(users, names, calls, FROM, PREV_FROM)
    sales = next(r for r in rows if r["name"] == "售前部")
    assert (sales["members"], sales["active"], sales["calls"], sales["prevCalls"]) == (2, 1, 2, 1)
    none = next(r for r in rows if r["name"] == logic.NO_DEPT)
    assert (none["members"], none["active"], none["calls"], none["prevCalls"]) == (1, 1, 1, 0)
    assert all(r["name"] != "售后部" for r in rows)        # 没人的部门不出现
    assert rows[0]["name"] == "售前部"                      # 按本期调用排


def test_people_most_active_first_unused_last():
    people = logic.people([(A, "李工"), (B, "王工"), (C, "郑工")], [call(A, 1), call(B, 1), call(B, 2), call(A, 90)], FROM)
    assert [p["name"] for p in people] == ["王工", "李工", "郑工"]
    assert people[1]["calls"] == 1                           # 90 天前那次不算本期
    assert people[1]["lastAt"] == NOW - timedelta(days=1)
    assert people[2]["lastAt"] is None


def test_modules_only_current_period():
    m = logic.modules([call(A, 1, "出文档"), call(A, 2, "出文档"), call(B, 3), call(B, 50, "翻译")], FROM)
    assert m == [("出文档", 2), ("检索问答", 1)]


@pytest.mark.parametrize("d, today, months", [
    ("2026-05-25", "2026-11-25", 6), ("2026-05-26", "2026-11-25", 5),
    ("2026-11-01", "2026-11-25", 0), ("2025-12-31", "2026-11-25", 10),
])
def test_months_old(d, today, months):
    assert logic.months_old(date.fromisoformat(d), date.fromisoformat(today)) == months


def test_stale_prices_look_at_latest_price_of_each_item():
    today = date(2026, 11, 25)
    items = [
        ("316L 板", "3mm", "板材", "甲", date(2026, 2, 1)),
        ("316L 板", "3mm", "板材", "乙", date(2026, 10, 1)),     # 有新价，这个物料不算旧
        ("C276 管", None, "管材", "甲", date(2026, 2, 1)),
        ("钛材 TA2", None, "板材", "丙", date(2025, 12, 1)),
    ]
    n, top = logic.stale(items, today, 1)
    assert n == 2
    assert [t["name"] for t in top] == ["钛材 TA2"]              # 最旧的在前，只取 1 条
    assert top[0]["months"] == 11 and top[0]["date"] == "2025-12-01"


def test_price_date_prefers_row_date():
    assert logic.price_date_of(date(2026, 3, 1), date(2026, 11, 1)) == date(2026, 3, 1)
    assert logic.price_date_of(None, date(2026, 11, 1)) == date(2026, 11, 1)


def test_count_price_lookups():
    text = '{"steps":[{"tool":"search_prices"},{"tool":"search_docs"},{"tool":"search_prices"}]}'
    assert logic.count_tool(text, "search_prices") == 2
    assert logic.count_tool('{"steps":[{"tool":"search_docs"}]}', "search_prices") == 0
    assert logic.count_tool("search_prices 坏的 json", "search_prices") == 0
    assert logic.count_tool(None, "search_prices") == 0
    # 新库里存的是字典；新老两个工具名都认
    assert logic.count_tool({"steps": [{"tool": "price_search"}, {"tool": "search_prices"}, "坏的"]}, logic.PRICE_TOOLS) == 2


def test_hours_clamp_into_first_and_last_slot():
    def t(h):
        return datetime(2026, 12, 3, h, 30, 0, tzinfo=timezone(timedelta(hours=8)))

    hours = logic.hours([t(7), t(8), t(15), t(15), t(22)])
    assert len(hours) == 13
    assert hours[0] == (8, 2)
    assert hours[7] == (15, 2)
    assert hours[-1] == (20, 1)


def test_seconds_of():
    assert logic.seconds_of('{"kind":"assistant","seconds":18.4}') == 18.4
    assert logic.seconds_of({"kind": "assistant", "seconds": 18.4}) == 18.4
    assert logic.seconds_of('{"kind":"assistant"}') is None
    assert logic.seconds_of('坏的 "seconds"') is None
    assert logic.seconds_of({"seconds": None}) is None


def test_lookups_counts_search_tools_old_and_new():
    old = ('{"kind":"assistant","steps":[{"tool":"think"},{"tool":"search_documents"},{"tool":"search_standards"},'
           '{"tool":"run_python"},{"tool":"fetch_url"},{"tool":"query_projects"}]}')
    assert logic.lookups(old) == 4
    assert logic.lookups(None) == 0
    assert logic.lookups('{"steps": 坏了') == 0
    assert logic.lookups('{"kind":"ledger"}') == 0
    new = {"steps": [{"tool": "think"}, {"tool": "search_knowledge"}, {"tool": "web_search"}, {"tool": "open_webpage"},
                     {"tool": "read_document"}, {"tool": "calculate"}]}
    assert logic.lookups(new) == 4
