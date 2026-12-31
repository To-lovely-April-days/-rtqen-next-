"""使用统计的接口：权限、只看本公司、跑测试题的不算、没答上来的问题清单。"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta

from app.core import db as core_db
from app.core.audit import write_audit
from app.core.db import utcnow
from app.modules.chat.models import QaMessage, QaSession


def _audit(user, action, detail=None, terminal_id=None, company_id=None):
    write_audit(action, user_id=user.id, username=user.username, company_id=company_id or user.company_id,
                detail=detail, terminal_id=terminal_id)


def test_daily_needs_audit_permission(auth_client):
    assert auth_client(role="presales").get("/api/stats/daily").status_code == 403
    assert auth_client(permissions=["audit.read"]).get("/api/stats/daily").status_code == 200


def test_daily_counts_new_chat_records_and_skips_eval_and_other_companies(auth_client, make_user):
    c = auth_client(permissions=["audit.read"])
    zhang = make_user("zhang", display_name="张工")
    _audit(zhang, "qa.assistant.complete", {"steps": 1, "evidence": 2, "cited": 1, "unverified": 0, "answered": True})
    _audit(zhang, "qa.assistant.complete", {"steps": 1, "evidence": 2, "cited": 0, "unverified": 0, "answered": False})
    _audit(zhang, "retrieve.query", {"query": "夹套"})
    _audit(zhang, "auth.login")
    _audit(zhang, "qa.assistant.complete", {"steps": 0}, terminal_id="eval-runner")      # 跑测试题的不算
    _audit(zhang, "qa.assistant.complete", {"steps": 0}, company_id=uuid.uuid4())        # 别的公司的不算

    r = c.get("/api/stats/daily?days=7&tz=480&year=true").json()
    assert r["totals"]["calls"] == 3
    assert r["totals"]["activeUsers"] == 1
    assert r["totals"]["hitRate"] == 50.0 and r["totals"]["noResult"] == 1
    assert r["totals"]["docs"] == 0 and r["totals"]["docsByTemplate"] == {}
    assert len(r["days"]) == 7 and r["days"][-1]["total"] == 3
    assert r["days"][-1]["modules"] == {"检索问答": 3}
    assert r["moduleRows"] == [{"name": "检索问答", "n": 3, "prev": 0}]
    person = r["people"][0]
    assert person["name"] == "张工" and person["n"] == 3 and person["modules"] == {"检索问答": 3}
    assert len(r["year"]["days"]) == 365 and r["year"]["total"] == 3 and r["year"]["activeDays"] == 1
    assert c.get("/api/stats/daily?days=7").json()["year"] is None

    weeks = c.get("/api/stats/usage?weeks=2").json()
    assert weeks[-1]["modules"]["检索问答"] == 3 and weeks[-1]["hitRate"] == 50.0


def test_no_result_groups_same_question(auth_client, make_user):
    c = auth_client(permissions=["audit.read"])
    zhang = make_user("zhang")
    now = utcnow()
    with core_db.session_scope() as s:
        sess = QaSession(user_id=zhang.id, company_id=zhang.company_id, title="t")
        other = QaSession(user_id=zhang.id, company_id=uuid.uuid4(), title="别的公司")
        s.add_all([sess, other])
        s.flush()
        hints = json.dumps(["夹套 换热"], ensure_ascii=False)
        s.add_all([
            QaMessage(session_id=sess.id, question="夹套怎么算", no_result_hints=hints, at=now - timedelta(hours=3)),
            QaMessage(session_id=sess.id, question="夹套怎么算", no_result_hints=hints, at=now - timedelta(hours=1)),
            QaMessage(session_id=sess.id, question="别的", no_result_hints=hints, at=now - timedelta(hours=2)),
            QaMessage(session_id=sess.id, question="答上了的", answer="好", at=now),
            QaMessage(session_id=sess.id, question="太早的", no_result_hints=hints, at=now - timedelta(days=30)),
            QaMessage(session_id=other.id, question="别的公司的", no_result_hints=hints, at=now),
        ])
    rows = c.get("/api/stats/no-result?days=7").json()
    assert [(r["question"], r["count"]) for r in rows] == [("夹套怎么算", 2), ("别的", 1)]
    assert rows[0]["hints"] == hints and rows[0]["lastAt"].startswith(str((now - timedelta(hours=1)).date()))
    assert auth_client(role="presales").get("/api/stats/no-result").status_code == 403
