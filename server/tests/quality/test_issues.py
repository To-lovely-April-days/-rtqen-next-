"""问题单：系统发现的（接在对话的「答完了」上）、员工反馈的（接在「有帮助 / 没帮上」上），以及后台的处理接口。"""
from __future__ import annotations

import uuid

from sqlalchemy import select

from app.core import db as core_db
from app.modules.chat.models import QaMessage, QaSession
from app.modules.quality import service
from app.modules.quality.models import AnswerIssue
from tests.chat.conftest import ask


def _issues(db):
    db.expire_all()
    return db.scalars(select(AnswerIssue).order_by(AnswerIssue.created_at)).all()


def _message_id(events) -> str:
    return next(p for k, p in events if k == "done")["messageId"]


def test_no_evidence_issue_when_searched_but_nothing_cited(chat, db):
    mid = _message_id(ask(chat, "白查一下夹套"))
    rows = _issues(db)
    assert [(str(i.message_id), i.source, i.status, i.reporter_id) for i in rows] == [(mid, "NoEvidence", "Open", None)]
    assert rows[0].company_id == chat.user.company_id


def test_plain_answer_makes_no_issue(chat, db):
    ask(chat, "你好")
    assert _issues(db) == []


def test_unverified_issue_when_number_not_in_source(chat, db):
    sid = next(p for k, p in ask(chat, "请查资料：压力多少") if k == "meta")["sessionId"]
    ask(chat, "允许这一次", sid)                    # 点了确认卡：查到 [1]，回答引用了它
    before = len(_issues(db))
    events = ask(chat, "说错数", sid)
    mid = _message_id(events)
    new = [i for i in _issues(db) if str(i.message_id) == mid]
    assert [i.source for i in new] == ["Unverified"], (before, events)


def _one_message(user, question="夹套怎么算", payload=None) -> uuid.UUID:
    with core_db.session_scope() as s:
        sess = QaSession(user_id=user.id, company_id=user.company_id, title=question)
        s.add(sess)
        s.flush()
        m = QaMessage(session_id=sess.id, question=question, answer="答", payload=payload)
        s.add(m)
        s.flush()
        return m.id


def test_feedback_opens_updates_and_withdraws_issue(auth_client, db):
    c = auth_client(permissions=["qa.internal"])
    mid = _one_message(c.user)
    url = f"/api/qa-sessions/messages/{mid}/feedback"
    assert c.post(url, json={"helpful": False, "reason": "wrong", "comment": " 应该是 1.6 MPa ", "notify": True}).status_code == 204
    (i,) = _issues(db)
    assert (i.source, i.reason, i.comment, i.notify, i.reporter_id, i.status) == (
        "Feedback", "wrong", "应该是 1.6 MPa", True, c.user.id, "Open")
    # 再点一次换个原因：还是那一条
    c.post(url, json={"helpful": False, "reason": "随便写的一句"})
    (i,) = _issues(db)
    assert (i.reason, i.comment, i.notify) == ("other", "随便写的一句", False)
    # 改回「有帮助」：没处理的那条撤掉
    c.post(url, json={"helpful": True})
    assert _issues(db) == []


def test_resolved_issue_stays_when_changed_to_helpful_and_reopens_on_new_complaint(auth_client, db):
    c = auth_client(permissions=["qa.internal"])
    admin = auth_client(permissions=["corpus.manage"])
    mid = _one_message(c.user)
    url = f"/api/qa-sessions/messages/{mid}/feedback"
    c.post(url, json={"helpful": False, "reason": "no_docs", "notify": True})
    iid = str(_issues(db)[0].id)
    assert admin.put(f"/api/quality/issues/{iid}", json={"status": "resolved", "category": "missing",
                                                         "note": "补了手册"}).status_code == 204
    # 提问人看到「处理好了」，点掉以后不再提
    got = c.get("/api/qa-sessions/feedback/resolved").json()
    assert [(g["id"], g["question"], g["note"]) for g in got] == [(iid, "夹套怎么算", "补了手册")]
    assert c.post(f"/api/qa-sessions/feedback/{iid}/seen").status_code == 204
    assert c.get("/api/qa-sessions/feedback/resolved").json() == []
    assert admin.post(f"/api/qa-sessions/feedback/{iid}/seen").status_code == 404      # 不是他反馈的

    c.post(url, json={"helpful": True})
    assert len(_issues(db)) == 1                         # 处理过的留着
    c.post(url, json={"helpful": False, "reason": "wrong"})
    (i,) = _issues(db)
    assert (i.status, i.resolved_at, i.seen_at) == ("Open", None, None)


def test_admin_lists_filters_and_reads_detail(auth_client, make_user, db, audit_rows):
    admin = auth_client(permissions=["corpus.manage"])
    li = make_user("li", display_name="李工", department="售前部")
    payload = {"kind": "assistant", "steps": [{"tool": "open_webpage", "label": "打开网页", "result": "超时",
                                               "status": "error"}],
               "evidence": {"used": [], "other": [{"n": 1, "title": "x"}]}}
    m1, m2 = _one_message(li, "问一", payload), _one_message(li, "问二")
    with core_db.session_scope() as s:
        s.add(AnswerIssue(company_id=li.company_id, message_id=m1, source="NoEvidence"))
        s.add(AnswerIssue(company_id=li.company_id, message_id=m2, source="Feedback", reason="wrong", reporter_id=li.id))
        s.add(AnswerIssue(company_id=uuid.uuid4(), message_id=m2, source="Unverified"))      # 别的公司的

    assert auth_client(role="presales").get("/api/quality/issues").status_code == 403
    rows = admin.get("/api/quality/issues").json()
    assert {(r["question"], r["source"], r["person"], r["dept"]) for r in rows} == {
        ("问一", "NoEvidence", "李工", "售前部"), ("问二", "Feedback", "李工", "售前部")}
    assert [r["source"] for r in admin.get("/api/quality/issues?source=feedback").json()] == ["Feedback"]
    assert [r["source"] for r in admin.get("/api/quality/issues?source=system").json()] == ["NoEvidence"]
    assert [r["question"] for r in admin.get("/api/quality/issues?reason=wrong").json()] == ["问二"]
    assert admin.get("/api/quality/issues?status=done").json() == []

    iid = next(r["id"] for r in rows if r["question"] == "问一")
    d = admin.get(f"/api/quality/issues/{iid}").json()
    assert d["question"] == "问一" and d["answer"] == "答" and d["payload"]["kind"] == "assistant"
    assert d["threshold"] == 0.62 and d["status"] == "Open" and d["notify"] is False
    assert any("打开网页" in f and "出错" in f for f in d["facts"])
    assert any("1 段资料" in f for f in d["facts"])
    assert admin.get(f"/api/quality/issues/{uuid.uuid4()}").status_code == 404

    assert admin.put(f"/api/quality/issues/{iid}", json={"category": "乱写", "status": "dismissed", "note": " "}).status_code == 204
    d = admin.get(f"/api/quality/issues/{iid}").json()
    assert (d["status"], d["category"], d["resolveNote"]) == ("Dismissed", None, None) and d["resolvedAt"]
    assert audit_rows("quality.issue.update")[0].target_id == iid
    admin.put(f"/api/quality/issues/{iid}", json={"status": "open"})
    assert admin.get(f"/api/quality/issues/{iid}").json()["resolvedAt"] is None

    s = admin.get("/api/quality/summary?days=7").json()
    assert (s["answers"], s["users"], s["noEvidence"], s["unverified"], s["open"]) == (2, 1, 1, 0, 2)
    assert s["oldestOpen"] is not None and s["days"] == 7


def test_add_alias_writes_the_vocab(auth_client, db):
    """当场加别名（老系统 QualityController.AddAlias）：标准说法没有就新建，有了就把叫法并进别名、不重复加。"""
    from sqlalchemy import select

    from app.modules.vocab.models import VocabTerm

    admin = auth_client(permissions=["corpus.manage", "meta.manage"])
    assert auth_client(permissions=["corpus.manage"]).post(
        "/api/quality/aliases", json={"alias": "哈氏釜", "value": "哈氏合金反应釜", "kind": "device_type"}).status_code == 403
    r = admin.post("/api/quality/aliases", json={"alias": "一样", "value": "一样", "kind": "x"})
    assert (r.status_code, r.json()["code"]) == (422, "ALIAS_EMPTY")

    def term(key, value):
        db.expire_all()
        return db.scalar(select(VocabTerm).where(VocabTerm.vocab_key == key, VocabTerm.value == value))

    body = {"alias": "哈氏釜", "value": "哈氏合金反应釜", "kind": "device_type"}
    assert admin.post("/api/quality/aliases", json=body).status_code == 204          # 没有这个取值：新建，带别名
    assert term("device_type", "哈氏合金反应釜").aliases == "哈氏釜"
    assert admin.post("/api/quality/aliases", json={**body, "alias": "HC 釜"}).status_code == 204     # 有了：并进去
    assert admin.post("/api/quality/aliases", json=body).status_code == 204          # 已经有的不重复加
    t = term("device_type", "哈氏合金反应釜")
    assert t.aliases == "哈氏釜、HC 釜" and t.is_active
    # 不认识的种类归到常用说法
    assert admin.post("/api/quality/aliases", json={"alias": "三合一", "value": "过滤洗涤干燥机", "kind": "别的"}).status_code == 204
    assert term("common_term", "过滤洗涤干燥机").aliases == "三合一"
    # 快照里数得到别名（跑测试题时和上一次比）
    from app.core.deps import build_current_user
    snap = service.snapshot(db, build_current_user(db, admin.user.id, check_session=False), 0)
    assert (snap["count.aliases"], snap["count.terms"]) == ("3", "0")
