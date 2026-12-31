"""接口：总览、改动记录、一条改法、采用 / 不采用 / 改一下再测 / 撤回、全部按建议处理、设置、训练数据。"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from app.core import runtime_config
from app.modules.accounts.models import SysConfig
from app.modules.evolve import service, worker
from app.modules.evolve.models import Improvement
from app.modules.memory.models import UserMemory
from app.modules.quality.models import AnswerIssue, EvalQuestion, EvalResult, EvalRun
from app.modules.skills.models import AssistantSkill, AssistantSkillVersion
from app.modules.vocab.models import VocabTerm


@pytest.fixture()
def admin(auth_client):
    return auth_client(permissions=["corpus.manage"], display_name="王管理")


def _do(c, item_id, what, **body):
    return c.post(f"/api/evolve/items/{item_id}/{what}", json=body or None)


def _test(better=0, worse=0, **more):
    return {"rows": [], "better": better, "worse": worse, **more}


def _term(db, value):
    db.expire_all()
    return db.scalar(select(VocabTerm).where(VocabTerm.vocab_key == "common_term", VocabTerm.value == value))


def test_needs_corpus_manage(auth_client):
    c = auth_client(permissions=["qa.internal"])
    x = uuid.uuid4()
    for method, path in (("get", "overview"), ("get", "history"), ("get", f"items/{x}"), ("post", "propose"),
                         ("post", f"items/{x}/test"), ("post", f"items/{x}/adopt"), ("post", f"items/{x}/reject"),
                         ("post", f"items/{x}/revert"), ("post", "accept-suggested"), ("get", "intent-data"),
                         ("get", "intent-data/export")):
        assert getattr(c, method)(f"/api/evolve/{path}").status_code == 403, path
    assert c.put("/api/evolve/settings", json={}).status_code == 403


def test_empty_overview(admin):
    o = admin.get("/api/evolve/overview?days=30").json()
    assert o["loop"] == {"collected": 0, "feedback": 0, "system": 0, "causes": 0, "proposed": 0, "passed": 0, "pending": 0,
                         "adopted": 0, "byType": {"alias": 0, "skill": 0, "rule": 0, "memory": 0}}
    assert (o["pending"], o["marks"], o["week"], o["doing"]) == ([], [], [], None)
    assert o["eval"] == {"questions": 0, "runs": [], "ask": None}
    assert o["settings"] == {"auto": "suggest", "nightly": "on", "evalUser": None}
    assert admin.get("/api/evolve/history").json() == []


def test_overview_counts_the_loop(admin, data, db):
    me = admin.user
    data.issue(me, category="alias")
    data.issue(me, source="NoEvidence")
    data.improvement(me.company_id, test=_test(2))
    data.improvement(me.company_id, "rule", {"text": "x"}, status="Failed", error="没试成")
    data.improvement(uuid.uuid4())                                            # 别的公司的
    data.question(me.company_id, "Q001", "该先问的", expect_ask=True)
    q = db.scalar(select(EvalQuestion))
    run = EvalRun(company_id=me.company_id, status="Done", run_as="tester", started_by_id=me.id, retrieval_total=3,
                  retrieval_ok=2, answer_total=0, answer_ok=0)
    db.add(run)
    db.flush()
    db.add(EvalResult(run_id=run.id, question_id=q.id, ask_ok=True))
    db.commit()
    o = admin.get("/api/evolve/overview").json()
    loop = o["loop"]
    assert (loop["collected"], loop["feedback"], loop["system"], loop["causes"]) == (2, 1, 1, 1)
    assert (loop["proposed"], loop["passed"], loop["pending"], loop["byType"]["rule"]) == (2, 1, 2, 1)
    assert {(p["code"], p["better"], p["error"]) for p in o["pending"]} == {("E-001", 2, None), ("E-002", 0, "没试成")}
    assert o["eval"]["runs"][0]["retrieval"] == 66.7 and o["eval"]["runs"][0]["answer"] is None and o["eval"]["ask"] == 100.0
    assert {(w["category"], w["n"]) for w in o["week"]} == {("alias", 1), (None, 1)}
    assert o["settings"]["evalUser"] == "tester"


def test_alias_adopt_and_revert(admin, data, db, audit_rows, make_user):
    li = make_user("li", display_name="李工")
    iid = data.issue(li, reason="no_docs", comment="在选型表里", notify=True)
    db.add(VocabTerm(vocab_key="common_term", value="哈氏合金 C276", aliases="HC276", is_active=False))
    db.commit()
    item = data.improvement(li.company_id, issue_ids=[str(iid)], expect_doc="选型表", category="alias",
                            evidence=["搜「哈氏」一段都没搜到。"], test=_test(1, retrieval={"before": 50.0, "after": 52.1}))
    d = admin.get(f"/api/evolve/items/{item}").json()
    assert d["current"] == {"value": "哈氏合金 C276", "aliases": "HC276", "isActive": False}
    assert d["change"]["aliases"] == ["哈氏"] and d["change"]["skillId"] is None and d["evidence"] == ["搜「哈氏」一段都没搜到。"]
    (src,) = d["sources"]
    assert (src["who"], src["reason"], src["comment"], src["question"]) == ("李工", "资料里没找到", "在选型表里", "哈氏的耐温是多少")

    assert _do(admin, item, "revert").json()["code"] == "EVO_STATE"
    assert _do(admin, item, "adopt").json() == {"status": "Adopted"}
    t = _term(db, "哈氏合金 C276")
    assert (t.aliases, t.is_active) == ("HC276、哈氏", True)
    issue = db.get(AnswerIssue, iid)
    assert (issue.status, issue.category, issue.resolved_by_id) == ("Resolved", "alias", admin.user.id)
    assert issue.resolve_note.startswith("按改法 E-001 改了")
    q = db.scalar(select(EvalQuestion))
    assert (q.code, q.question, q.expect_docs, q.source, q.issue_id) == ("Q001", "哈氏的耐温是多少", ["选型表"], "issue", iid)
    assert admin.get(f"/api/evolve/items/{item}").json()["evalQuestion"] == "Q001"
    (h,) = admin.get("/api/evolve/history").json()
    assert (h["status"], h["by"], h["gain"], h["auto"]) == ("Adopted", "王管理", 2.1, False)
    assert _do(admin, item, "adopt").json()["code"] == "EVO_STATE"
    assert _do(admin, item, "reject").json()["code"] == "EVO_STATE"

    # 采用以后别人又加了一个别名：撤回只拿掉这次加的
    t.aliases += "、哈C"
    db.commit()
    assert _do(admin, item, "revert").json() == {"status": "Reverted"}
    assert _term(db, "哈氏合金 C276").aliases == "HC276、哈C"
    assert admin.get("/api/evolve/overview").json()["marks"][0]["reverted"] is True
    assert [r.action for r in audit_rows() if r.action.startswith("evolve.")] == ["evolve.adopt", "evolve.revert"]


def test_alias_revert_restores_exactly(admin, data, db):
    cid = admin.user.company_id
    db.add(VocabTerm(vocab_key="common_term", value="老的", aliases="甲", is_active=False))
    db.commit()
    new = data.improvement(cid, change={"value": "新的", "aliases": ["乙"]})
    old = data.improvement(cid, change={"value": "老的", "aliases": ["甲", "丙"]})
    for i in (new, old):
        assert _do(admin, i, "adopt").status_code == 200
    assert _term(db, "新的").aliases == "乙" and _term(db, "老的").aliases == "甲、丙"
    for i in (new, old):
        assert _do(admin, i, "revert").status_code == 200
    assert _term(db, "新的").is_active is False                              # 本来没有的：停用
    assert (_term(db, "老的").aliases, _term(db, "老的").is_active) == ("甲", False)

    db.add(VocabTerm(vocab_key="common_term", value="满的", aliases="长" * 499))
    db.commit()
    full = data.improvement(cid, change={"value": "满的", "aliases": ["丁"]})
    assert _do(admin, full, "adopt").json()["code"] == "EVO_ALIAS_FULL"
    assert _term(db, "满的").aliases == "长" * 499


def _skill(db, company_id, **cols):
    s = AssistantSkill(company_id=company_id, code="t-skill", name="试的技能", category="其他", description="什么时候用",
                       body="正文第一行", status="Enabled", **cols)
    db.add(s)
    db.commit()
    return s


def test_skill_adopt_adds_a_version_and_revert_takes_it_out(admin, data, db):
    s = _skill(db, admin.user.company_id)
    sid = s.id
    change = {"skillId": str(sid), "skillName": "试的技能", "add": "先问清楚介质"}
    item = data.improvement(admin.user.company_id, "skill", change)
    assert admin.get(f"/api/evolve/items/{item}").json()["current"] == {"name": "试的技能", "version": 1, "body": "正文第一行"}
    assert _do(admin, item, "adopt").status_code == 200
    db.expire_all()
    s = db.get(AssistantSkill, sid)
    assert s.body == "正文第一行\n\n## 补充（自我改进 E-001）\n- 先问清楚介质"
    assert (s.version, s.status, s.updated_by_id) == (2, "Enabled", admin.user.id)
    assert _do(admin, item, "revert").status_code == 200
    db.expire_all()
    s = db.get(AssistantSkill, sid)
    assert (s.body, s.version, s.updated_by_id) == ("正文第一行", 3, None)      # 系统自带的，撤回后照常跟着系统更新
    notes = db.scalars(select(AssistantSkillVersion.note).where(AssistantSkillVersion.skill_id == sid)).all()
    assert notes == ["自我改进 E-001", "撤回自我改进 E-001"]


def test_skill_edited_after_adoption_is_not_silently_reverted(admin, data, db):
    s = _skill(db, admin.user.company_id)
    item = data.improvement(admin.user.company_id, "skill", {"skillId": str(s.id), "skillName": "x", "add": "先问清楚介质"})
    _do(admin, item, "adopt")
    db.refresh(s)
    s.body = "重写了：先问清楚介质"
    db.commit()
    r = _do(admin, item, "revert")
    assert (r.status_code, r.json()["code"]) == (422, "EVO_SKILL_EDITED")
    assert admin.get(f"/api/evolve/items/{item}").json()["status"] == "Adopted"
    s.body = "删干净了"
    db.commit()
    assert _do(admin, item, "revert").json() == {"status": "Reverted"}
    db.expire_all()
    assert db.get(AssistantSkill, s.id).body == "删干净了"


def test_skill_gone_or_too_long(admin, data, db):
    cid = admin.user.company_id
    gone = data.improvement(cid, "skill", {"skillId": str(uuid.uuid4()), "skillName": "x", "add": "y"})
    assert _do(admin, gone, "adopt").json()["code"] == "EVO_SKILL"
    s = _skill(db, cid)
    s.body = "字" * 5995
    db.commit()
    long = data.improvement(cid, "skill", {"skillId": str(s.id), "skillName": "x", "add": "再加十几个字就超过上限了"})
    assert _do(admin, long, "adopt").json()["code"] == "SKILL_LONG"


def test_rule_goes_into_the_system_rules_and_back(admin, data, db, set_config):
    from app.core.deps import build_current_user
    from app.modules.skills.service import rules_text

    set_config("assistant.company_rules", "报价一律含税")
    cid = admin.user.company_id
    item = data.improvement(cid, "rule", {"text": "问多少钱先查价格库"})
    dup = data.improvement(cid, "rule", {"text": "报价一律含税"})
    assert admin.get(f"/api/evolve/items/{item}").json()["current"] == {"rules": ["报价一律含税"]}
    for i in (item, dup):
        assert _do(admin, i, "adopt").status_code == 200
    db.expire_all()
    me = build_current_user(db, admin.user.id, check_session=False)
    assert "- 报价一律含税\n- 问多少钱先查价格库" in rules_text(db, me)          # 真的进了每条对话的规矩
    for i in (item, dup):
        assert _do(admin, i, "revert").status_code == 200
    db.expire_all()
    assert runtime_config.get_str(db, "assistant.company_rules", "") == "报价一律含税"      # 本来就有的那条不动


def test_memory_adopt_and_revert(admin, data, db, make_user):
    li = make_user("li")
    change = {"userId": str(li.id), "userName": "李工", "kind": "偏好", "text": "报价按含税写"}
    item = data.improvement(li.company_id, "memory", change)
    assert _do(admin, item, "adopt").status_code == 200
    m = db.scalar(select(UserMemory))
    assert (m.user_id, m.text, m.kind) == (li.id, "报价按含税写", "偏好")
    assert _do(admin, item, "revert").status_code == 200
    db.expire_all()
    assert db.scalar(select(UserMemory)) is None
    secret = data.improvement(li.company_id, "memory", {**change, "text": "手机号 13800138000"})
    assert _do(admin, secret, "adopt").json()["code"] == "MEMORY_REJECTED"
    other = data.improvement(li.company_id, "memory", {**change, "userId": str(uuid.uuid4())})
    assert _do(admin, other, "adopt").json()["code"] == "EVO_USER"


def test_retest_edits_only_the_content(admin, data, db):
    cid, sid = admin.user.company_id, str(uuid.uuid4())
    item = data.improvement(cid, "skill", {"skillId": sid, "skillName": "甲", "add": "旧"}, status="Failed", error="没试成")
    r = _do(admin, item, "test", change={"add": " 新的一句 ", "skillId": str(uuid.uuid4()), "skillName": "乙", "aliases": []},
            expectDoc="手册", expectPoint=" ")
    assert r.json() == {"status": "Proposed"}
    d = admin.get(f"/api/evolve/items/{item}").json()
    assert (d["change"]["skillId"], d["change"]["skillName"], d["change"]["add"]) == (sid, "甲", "新的一句")
    assert (d["title"], d["expectDoc"], d["expectPoint"], d["error"]) == ("「甲」：新的一句", "手册", None, None)
    assert _do(admin, item, "test", change={"add": " "}).json()["code"] == "EVO_CHANGE"
    assert _do(admin, item, "test").json() == {"status": "Proposed"}         # 什么都不改，再试一遍
    memory = data.improvement(cid, "memory", {"userId": sid, "userName": "李工", "text": "旧", "kind": "偏好"})
    assert _do(admin, memory, "test", change={"text": "新的", "kind": "偏好"}).json() == {"status": "Ready"}
    busy = data.improvement(cid, status="Testing")
    assert _do(admin, busy, "test").json()["code"] == "EVO_STATE"
    assert _do(admin, busy, "adopt").json()["code"] == "EVO_STATE"
    assert _do(admin, busy, "reject").json() == {"status": "Rejected"}


def test_other_company_is_invisible(admin, data):
    item = data.improvement(uuid.uuid4())
    assert admin.get(f"/api/evolve/items/{item}").status_code == 404
    for what in ("test", "adopt", "reject", "revert"):
        r = _do(admin, item, what)
        assert (r.status_code, r.json()["code"]) == (422, "EVO_NOT_FOUND")


def test_accept_suggested(admin, data, db):
    cid = admin.user.company_id
    data.improvement(cid, change={"value": "一", "aliases": ["壹"]}, test=_test(2))
    data.improvement(cid, change={"value": "二", "aliases": ["贰"]}, test=_test(3, 1))
    data.improvement(cid, change={"value": "三", "aliases": ["叁"]}, test=_test())
    data.improvement(cid, "skill", {"skillId": str(uuid.uuid4()), "skillName": "没了", "add": "y"}, test=_test(1))
    data.improvement(cid, change={"value": "五", "aliases": ["伍"]}, test=_test(1))
    data.improvement(cid, change={"value": "六", "aliases": ["陆"]}, status="Proposed")
    r = admin.post("/api/evolve/accept-suggested")
    # 有没成的要按出错返回：界面只有出错才显示 message，成功一律写「按建议处理了」
    assert (r.status_code, r.json()["code"]) == (422, "EVO_PARTLY")
    assert (r.json()["adopted"], r.json()["rejected"]) == (2, 1)
    assert [(f["code"], f["message"]) for f in r.json()["failed"]] == [("E-004", "要改的技能已经不在了")]
    assert r.json()["message"] == ("采用了 2 条，不采用 1 条。1 条没采用成：E-004 改（要改的技能已经不在了）。")
    # 别的照样定了、存住了
    db.expire_all()
    rows = {i.code: i.status for i in db.scalars(select(Improvement))}
    assert rows == {"E-001": "Adopted", "E-002": "Rejected", "E-003": "Ready", "E-004": "Ready", "E-005": "Adopted",
                    "E-006": "Proposed"}


def test_accept_suggested_all_fine(admin, data):
    data.improvement(admin.user.company_id, change={"value": "一", "aliases": ["壹"]}, test=_test(2))
    r = admin.post("/api/evolve/accept-suggested")
    assert (r.status_code, r.json()) == (200, {"adopted": 1, "rejected": 0})


def test_accept_suggested_says_why_every_time(admin, data, audit_rows):
    for n in range(5):
        data.improvement(admin.user.company_id, "skill", {"skillId": str(uuid.uuid4()), "skillName": f"没了{n}", "add": "y"},
                         test=_test(1))
    for _ in range(2):                      # 再点一次，还是说得出原因
        r = admin.post("/api/evolve/accept-suggested")
        m = r.json()["message"]
        assert r.status_code == 422 and m.startswith("5 条没采用成：E-001 ")
        assert m.count("要改的技能已经不在了") == 3 and m.endswith("另外 2 条点进去采用能看到原因。")
        assert len(r.json()["failed"]) == 5
    assert len(audit_rows("evolve.accept_suggested")) == 2


def test_settings(admin, db):
    assert admin.put("/api/evolve/settings", json={"auto": "alias"}).json()["auto"] == "alias"
    r = admin.put("/api/evolve/settings", json={"auto": "全部自动", "nightly": "off"}).json()
    assert (r["auto"], r["nightly"]) == ("alias", "off")
    assert db.get(SysConfig, "evo.nightly").value == "off"


def test_propose_is_queued_once(admin, audit_rows):
    for _ in range(2):
        assert admin.post("/api/evolve/propose").json() == {"queued": True}
    assert worker._take_propose() == (admin.user.company_id, admin.user.id) and worker._take_propose() is None
    assert len(audit_rows("evolve.propose")) == 2


def test_intent_data_is_empty_and_says_why(admin):
    d = admin.get("/api/evolve/intent-data").json()
    assert (d["target"], d["usable"], d["routes"], d["tools"], d["since"]) == (1000, 0, [], [], None)
    assert d["message"] == service.INTENT_GONE
    r = admin.get("/api/evolve/intent-data/export")
    assert r.status_code == 200 and "intent-examples-" in r.headers["content-disposition"]
    assert json.loads(r.text) == {"examples": 0, "message": service.INTENT_GONE}


def test_answers_made_from_unshared_files_are_hidden(admin, data, db, make_user):
    from app.modules.evolve import worker as w

    li = make_user("li", permissions=["qa.internal"])
    payload = {"evidence": {"used": [{"kind": "attachment", "title": "私密清单.docx"}], "other": []}, "steps": []}
    secret = data.issue(li, "清单里有什么", answer="私密清单写着甲乙丙", payload=payload)
    plain = data.issue(li, "你好", answer="你好呀")
    item = data.improvement(li.company_id, issue_ids=[str(secret)], diagnosis="私密清单没读对", evidence=["私密清单 第 1 段"],
                            expect_doc="私密清单", expect_point="甲乙丙",
                            test={"rows": [{"code": "Q1", "answer": "甲乙丙", "docIds": []}], "better": 0, "worse": 0})
    r = admin.get(f"/api/evolve/items/{item}")
    assert r.status_code == 200 and "私密清单" not in r.text and "甲乙丙" not in r.text
    ok = data.improvement(li.company_id, issue_ids=[str(plain)], diagnosis="说得不清楚")
    d = admin.get(f"/api/evolve/items/{ok}").json()
    assert d["diagnosis"] == "说得不清楚" and d["sources"][0]["answer"] == "你好呀"
    # 找改法时也不拿它去问
    third = data.issue(li, "清单呢", answer="私密清单", payload=payload)
    fourth = data.issue(li, "在吗", answer="在")
    assert third != fourth and [c.issue_id for c in w._cases(li.company_id)[0]] == [fourth]
