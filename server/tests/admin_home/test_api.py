"""后台首页的接口：各部门、今天、回答质量概况、本部门（按组织架构认主管）、价格库概况。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.core import db as core_db
from app.core.audit import write_audit
from app.core.db import utcnow
from app.modules.admin_home import service
from app.modules.chat.models import QaMessage, QaSession
from app.modules.quality.models import AnswerIssue
from tests.org.conftest import make_dept, put_in_dept  # noqa: F401  借组织那块的两个 fixture


def _asked(user, n=1, **detail):
    for _ in range(n):
        write_audit("qa.assistant.complete", user_id=user.id, username=user.username, company_id=user.company_id,
                    detail={"steps": 1, **detail})


def _message(user, question="问", payload=None, helpful=None, at=None):
    with core_db.session_scope() as s:
        sess = QaSession(user_id=user.id, company_id=user.company_id, title=question)
        s.add(sess)
        s.flush()
        m = QaMessage(session_id=sess.id, question=question, answer="答", payload=payload, helpful=helpful,
                      at=at or utcnow())
        s.add(m)
        s.flush()
        return m.id


def test_permissions(auth_client):
    plain = auth_client(role="presales")
    for path in ("departments", "quality", "today", "prices"):
        assert plain.get(f"/api/admin-home/{path}").status_code == 403, path
    assert plain.get("/api/admin-home/my-dept").json()["isHead"] is False
    stats = auth_client(permissions=["audit.read"])
    for path in ("departments", "quality", "today"):
        assert stats.get(f"/api/admin-home/{path}").status_code == 200, path
    assert stats.get("/api/admin-home/prices").status_code == 403


def test_departments_and_today(auth_client, make_user, make_dept, put_in_dept):  # noqa: F811
    c = auth_client(permissions=["audit.read"])
    sales = make_dept("售前部")
    li, wang, zheng = make_user("li"), make_user("wang"), make_user("zheng")
    put_in_dept(li, sales)
    put_in_dept(wang, sales)
    _asked(li, 2)
    _asked(zheng, 1)
    write_audit("auth.login", user_id=wang.id, username="wang", company_id=wang.company_id)
    _message(li, payload={"seconds": 10, "steps": [{"tool": "search_knowledge"}, {"tool": "web_search"}]})
    _message(zheng, payload={"seconds": 20, "steps": [{"tool": "think"}]})

    rows = {r["name"]: r for r in c.get("/api/admin-home/departments?days=30").json()["rows"]}
    assert (rows["售前部"]["members"], rows["售前部"]["active"], rows["售前部"]["calls"]) == (2, 1, 2)
    assert rows["未分配部门"]["calls"] == 1

    t = c.get("/api/admin-home/today").json()
    assert len(t["hours"]) == 13 and sum(h["n"] for h in t["hours"]) == 3
    assert t["questions"] == 2 and t["people"] == 2
    assert t["avgSeconds"] == 15.0 and t["avgLookups"] == 1.0
    assert t["busiestHour"] is not None


def test_quality_overview(auth_client, make_user):
    c = auth_client(permissions=["audit.read"])
    li = make_user("li")
    now = utcnow()
    _message(li, helpful=True)
    bad = _message(li, helpful=False)
    _message(li, helpful=False, at=now - timedelta(days=40))
    with core_db.session_scope() as s:
        s.add(AnswerIssue(company_id=li.company_id, message_id=bad, source="NoEvidence"))
    r = c.get("/api/admin-home/quality?days=30").json()
    assert r == {"days": 30, "answers": 2, "helpful": 1, "notHelpful": 1, "prevNotHelpful": 1, "noResult": 1}


def test_my_dept_for_head_only(make_user, make_dept, put_in_dept, login_as):  # noqa: F811
    head, li, outsider = make_user("head", display_name="主管"), make_user("li", display_name="李工"), make_user("out")
    dept = make_dept("售前部", head=head)
    sub = make_dept("售前一组", parent=dept)
    put_in_dept(li, sub)
    _asked(li, 2)
    _asked(head, 1)
    _asked(outsider, 5)
    _message(li, helpful=False)
    _message(outsider, helpful=False)

    r = login_as("head").get("/api/admin-home/my-dept?days=30").json()
    assert r["isHead"] is True and r["name"] == "售前部"
    assert (r["members"], r["active"], r["calls"], r["prevCalls"], r["notHelpful"]) == (2, 2, 3, 0, 1)
    assert [(p["name"], p["calls"]) for p in r["people"]] == [("李工", 2), ("主管", 1)]
    assert r["people"][0]["lastAt"] is not None
    assert r["modules"] == [{"name": "检索问答", "n": 3}]
    assert login_as("li").get("/api/admin-home/my-dept").json()["isHead"] is False


def test_prices_counts_lookups_and_uses_registered_overview(auth_client, make_user):
    c = auth_client(permissions=["price.manage"])
    li = make_user("li")
    _message(li, payload={"steps": [{"tool": "price_search"}, {"tool": "search_prices"}, {"tool": "calculate"}]})
    r = c.get("/api/admin-home/prices").json()
    assert r["lookupsThisMonth"] == 2 and r["lookupsPrevMonth"] == 0
    assert r["items"] == 0 and r["stale"] == [] and r["recent"] == []      # 价格那块没登记：这几项是空的

    service.register_price_overview(lambda db, me: {"items": 12, "suppliers": 3, "staleCount": 1})
    try:
        r = c.get("/api/admin-home/prices").json()
        assert (r["items"], r["suppliers"], r["staleCount"], r["lookupsThisMonth"]) == (12, 3, 1, 2)
    finally:
        service.register_price_overview(None)


@pytest.fixture(autouse=True)
def _files(tmp_path, monkeypatch):
    monkeypatch.setenv("FILES_ROOT", str(tmp_path / "files"))
