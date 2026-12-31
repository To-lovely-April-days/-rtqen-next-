"""测试题：增删改、批量导入、跑一遍（用假 goose 真走一遍对话）。"""
from __future__ import annotations

import time

from sqlalchemy import select

from app.core import db as core_db
from app.modules.chat.models import QaSession
from app.modules.quality import evalrun
from app.modules.quality.models import AnswerIssue, EvalRun


def _admin(chat_as):
    return chat_as(permissions=["corpus.manage", "qa.internal"])


def test_question_crud_and_import(auth_client):
    c = auth_client(permissions=["corpus.manage"])
    r = c.post("/api/quality/eval/questions", json={"question": "  夹套压力多少 ", "expectDocs": ["规程", "规程", " "],
                                                    "expectProjects": [], "expectPoints": ["10 MPa|10MPa"],
                                                    "expectAsk": False, "dept": " 售前部 "})
    assert r.status_code == 200 and r.json()["code"] == "Q001"
    qid = r.json()["id"]
    assert c.post("/api/quality/eval/questions", json={"question": " "}).json()["code"] == "EVAL_Q_EMPTY"
    (q,) = c.get("/api/quality/eval/questions").json()
    assert (q["question"], q["expectDocs"], q["dept"], q["source"], q["history"]) == (
        "夹套压力多少", ["规程"], "售前部", "manual", [])
    assert c.put(f"/api/quality/eval/questions/{qid}", json={"question": "改过的", "expectAsk": True}).status_code == 204
    assert c.get("/api/quality/eval/questions").json()[0]["expectAsk"] is True

    text = "\n".join([
        "// 说明行",
        '{"id": "Q001", "q": "和已有的题号重了", "expect_docs": ["手册"]}',
        '{"id": "A7", "q": "自带题号", "expect_points": ["a|b"], "expect_ask": true, "dept": "售后部"}',
        '{"q": ""}',
        "不是 JSON",
    ])
    r = c.post("/api/quality/eval/questions/import", json={"text": text}).json()
    assert r["added"] == 2 and r["errors"] == ["第 3 行没有 q（问题）", "第 4 行不是合法的 JSON"]
    codes = [x["code"] for x in c.get("/api/quality/eval/questions").json()]
    assert codes == ["A7", "Q001", "Q002"]

    assert c.delete(f"/api/quality/eval/questions/{qid}").status_code == 204
    assert [x["code"] for x in c.get("/api/quality/eval/questions").json()] == ["A7", "Q002"]
    assert auth_client(role="presales").get("/api/quality/eval/questions").status_code == 403


def test_question_from_issue_links_back(auth_client, make_user, db):
    from tests.quality.test_issues import _one_message

    c = auth_client(permissions=["corpus.manage"])
    mid = _one_message(make_user("li"))
    with core_db.session_scope() as s:
        issue = AnswerIssue(company_id=c.user.company_id, message_id=mid, source="NoEvidence")
        s.add(issue)
        s.flush()
        iid = issue.id
    r = c.post("/api/quality/eval/questions", json={"question": "夹套怎么算", "issueId": str(iid)}).json()
    assert c.get("/api/quality/eval/questions").json()[0]["source"] == "issue"
    assert str(db.get(AnswerIssue, iid).eval_question_id) == r["id"]


def test_start_run_rules(auth_client, set_config):
    c = auth_client(permissions=["corpus.manage"])
    assert c.post("/api/quality/eval/runs", json={}).json()["code"] == "EVAL_EMPTY"
    c.post("/api/quality/eval/questions", json={"question": "你好"})
    set_config("quality.eval_user", "nobody")
    assert c.post("/api/quality/eval/runs", json={"level": "fast"}).json()["code"] == "EVAL_USER"
    set_config("quality.eval_user", "")
    assert c.post("/api/quality/eval/runs", json={"level": "fast"}).status_code == 200      # 没起后台循环：停在 Running
    assert c.post("/api/quality/eval/runs", json={}).json()["code"] == "EVAL_RUNNING"
    (run,) = c.get("/api/quality/eval/runs").json()
    assert (run["status"], run["total"], run["runAs"]) == ("Running", 1, c.user.username)
    # 重启：没跑完的标成失败
    assert evalrun.fail_unfinished() == 1
    (run,) = c.get("/api/quality/eval/runs").json()
    assert (run["status"], run["error"]) == ("Failed", "服务重启，这次没跑完")


def _wait_done(c, run_id, seconds=20.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        d = c.get(f"/api/quality/eval/runs/{run_id}").json()
        if d["status"] != "Running":
            return d
        time.sleep(0.05)
    raise AssertionError("这一轮一直没跑完")


def test_run_asks_every_question_scores_and_cleans_up(chat_as, db, audit_rows):
    c = _admin(chat_as)                       # chat_as 开着应用的事件循环：后台循环是起着的
    for body in (
        {"question": "你好", "expectPoints": ["你好|您好|Hello"]},
        {"question": "白查一下夹套", "expectDocs": ["别的资料"], "expectPoints": ["不存在的要点"]},
        {"question": "出错的一题", "expectPoints": ["什么"]},
    ):
        assert c.post("/api/quality/eval/questions", json=body).status_code == 200
    run_id = c.post("/api/quality/eval/runs", json={"level": "deep"}).json()["id"]
    d = _wait_done(c, run_id)
    assert d["status"] == "Done" and d["finished"] == 3 and d["total"] == 3
    by = {r["code"]: r for r in d["results"]}
    assert by["Q002"]["retrievalOk"] is True and by["Q002"]["answerOk"] is False
    assert by["Q002"]["missingPoints"] == ["不存在的要点"] and by["Q002"]["foundDocs"] == ["别的资料.pdf"]
    assert by["Q003"]["error"] and by["Q003"]["answerOk"] is False
    assert all(r["trend"] == "new" for r in d["results"])
    assert (d["retrievalTotal"], d["retrievalOk"], d["answerTotal"]) == (1, 1, 3)

    # 临时对话删掉了，系统发现的问题没记，操作记录带着 eval-runner（使用统计不算它）
    db.expire_all()
    assert db.scalars(select(QaSession)).all() == []
    assert db.scalars(select(AnswerIssue)).all() == []
    done = audit_rows("qa.assistant.complete")
    assert done and all(a.terminal_id == "eval-runner" for a in done)
    assert db.get(EvalRun, __import__("uuid").UUID(run_id)).config["eval.level"] == "deep"

    # 再跑一遍：和上一次比
    run2 = c.post("/api/quality/eval/runs", json={}).json()["id"]
    d2 = _wait_done(c, run2)
    assert d2["previousRunId"] == run_id and {r["trend"] for r in d2["results"]} == {"same"}
    assert "按哪一档跑 deep → auto" in (d2["changes"] or "")
    hist = c.get("/api/quality/eval/questions").json()[0]["history"]
    assert len(hist) == 2
