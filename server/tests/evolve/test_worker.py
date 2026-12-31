"""后台：找原因、提改法；拿测试题试（改法只在那次问答里生效）；自动上线；每晚。"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app.modules.chat.models import QaSession
from app.modules.evolve import overlay, worker
from app.modules.evolve.models import Improvement
from app.modules.evolve.overlay import HINTS_HEAD
from app.modules.quality.models import AnswerIssue, EvalRun
from app.modules.skills.models import AssistantSkill
from app.modules.vocab.models import VocabTerm
from tests.goose.harness import read_jsonl

pytestmark = pytest.mark.file_db
ASKING = "你在帮管理员改进公司的智能助手"


def _reply(kind, change, category="alias", **more):
    return json.dumps({"category": category, "diagnosis": "说法对不上", "proposal": {"type": kind, **change}, **more},
                      ensure_ascii=False)


ALIAS = _reply("alias", {"value": "哈氏合金 C276", "aliases": ["哈氏"]}, expect_doc=None, expect_point="400")


def _one(db) -> Improvement:
    db.expire_all()
    (i,) = db.scalars(select(Improvement)).all()
    return i


@pytest.fixture()
def boss(make_user, set_config):
    """管理员；测试账号也用他。"""
    u = make_user("boss", permissions=["corpus.manage", "qa.internal"])
    set_config("quality.eval_user", "boss")
    return u


def test_propose_then_test_then_ready(data, db, model, boss, make_user):
    li = make_user("li", display_name="李工")
    first = data.issue(li, reason="no_docs", payload={"searches": [{"query": "哈氏", "found": 0}]})
    second = data.issue(li, "哈氏能焊吗")
    data.question(li.company_id, "Q001", "哈氏的密度", expect_points=["8.9"])
    data.question(li.company_id, "Q002", "304 的密度", expect_points=["7.9"])

    def reply(text):
        if ASKING in text:
            return "<think>想一下</think>" + ALIAS
        return "最高 400 ℃，密度 8.9。" if "哈氏合金 C276" in text else "没有查到。"
    model.reply = reply

    worker.request_propose(li.company_id, boss.id)
    assert data.drain() == 2                                  # 找一次、试一条
    asked = [p for p in model.prompts if ASKING in p]
    assert len(asked) == 2 and all("李工" in p for p in asked)
    assert any("搜「哈氏」一段都没搜到" in p and "资料里没找到" in p for p in asked)

    i = _one(db)
    assert (i.code, i.type, i.status, i.category, i.expect_point, i.error) == ("E-001", "alias", "Ready", "alias", "400", None)
    assert set(i.issue_ids) == {str(first), str(second)}      # 同一件事并成一条
    rows = {(r["code"], r["question"]): (r["before"], r["after"]) for r in i.test["rows"]}
    assert rows == {("Q001", "哈氏的密度"): (False, True), ("错题", "哈氏的耐温是多少"): (False, True),
                    ("错题", "哈氏能焊吗"): (False, True)}
    assert (i.test["better"], i.test["worse"]) == (3, 0)
    # 只提建议：词表没动，错题还开着，临时对话都删了
    assert db.scalar(select(VocabTerm).where(VocabTerm.value == "哈氏合金 C276")) is None
    assert {x.status for x in db.scalars(select(AnswerIssue))} == {"Open"}
    assert len(db.scalars(select(QaSession)).all()) == 2
    assert overlay.current() is None and worker.doing(li.company_id) is None
    # 不带改法的那一遍，模型没看到这条别名
    trials = [p for p in model.prompts if ASKING not in p]
    assert [HINTS_HEAD in p for p in trials] == [False, True] * 3

    n = len(model.prompts)                                    # 再找一遍：错题都进了改法，不重复问
    worker.request_propose(li.company_id, boss.id)
    assert data.drain() == 1 and len(model.prompts) == n


def test_alias_goes_live_by_itself_when_allowed(data, db, model, boss, set_config, audit_rows):
    set_config("evo.auto", "alias")
    iid = data.issue(boss)
    model.reply = lambda t: "400 ℃" if "哈氏合金 C276" in t else "没有查到。"
    data.improvement(boss.company_id, status="Proposed", issue_ids=[str(iid)], expect_point="400")
    data.drain()
    i = _one(db)
    assert (i.status, i.auto, i.decided_by_id) == ("Adopted", True, None)
    assert db.scalar(select(VocabTerm.aliases).where(VocabTerm.value == "哈氏合金 C276")) == "哈氏"
    (row,) = audit_rows("evolve.adopt")
    assert row.detail["auto"] is True


@pytest.mark.parametrize("worse", [True, False])
def test_not_live_when_worse_or_not_really_asked(data, db, model, boss, set_config, worse):
    set_config("evo.auto", "alias")
    data.question(boss.company_id, "Q001", "哈氏甲", expect_points=["400"])
    data.question(boss.company_id, "Q002", "哈氏乙", expect_points=["400"])

    def reply(t):
        tried = HINTS_HEAD in t
        if "哈氏甲" in t:
            return "400" if tried else "没有"
        return "400" if not tried else ("没有" if worse else RuntimeError("断了"))
    model.reply = reply
    data.improvement(boss.company_id, status="Proposed")
    data.drain()
    i = _one(db)
    assert i.status == "Ready" and (i.test["better"], i.test["worse"]) == (1, 1)
    assert bool(i.test["rows"][1]["error"]) is (not worse)


def test_rule_and_skill_trials_only_touch_their_own_workdir(data, db, model, boss):
    s = AssistantSkill(company_id=boss.company_id, code="t-skill", name="试的技能", category="其他", description="d",
                       body="正文", status="Enabled")
    db.add(s)
    db.commit()
    data.question(boss.company_id, "Q001", "试的技能怎么用", expect_points=["对"])
    seen = []

    def reply(_):
        cwd = Path(model.sessions[-1]["cwd"])
        seen.append(((cwd / ".goosehints").read_text(encoding="utf-8"),
                     (cwd / ".agents/skills/t-skill/SKILL.md").read_text(encoding="utf-8")))
        return "对"
    model.reply = reply
    data.improvement(boss.company_id, "rule", {"text": "问多少钱先查价格库"}, status="Proposed")
    data.improvement(boss.company_id, "skill", {"skillId": str(s.id), "skillName": "试的技能", "add": "先问介质"}, status="Proposed")
    data.drain()
    assert ["问多少钱先查价格库" in h for h, _ in seen] == [False, True, False, False]
    assert ["先问介质" in b for _, b in seen] == [False, False, False, True]
    assert all("你是谁" in h and "正文" in b for h, b in seen)
    db.expire_all()
    assert db.get(AssistantSkill, s.id).body == "正文"


def test_memory_is_ready_without_a_test(data, db, model, boss, make_user):
    li = make_user("li", display_name="李工")
    data.issue(li)
    model.reply = lambda t: _reply("memory", {"kind": "偏好", "text": "报价按含税写"}, "model")
    worker.request_propose(li.company_id, boss.id)
    assert data.drain() == 1
    i = _one(db)
    assert (i.status, i.change["userId"], i.title) == ("Ready", str(li.id), "李工：报价按含税写")
    assert i.test["note"] == "只影响李工自己，不用拿测试题试"


def test_judgement_only_and_secrets_make_no_proposal(data, db, model, boss):
    a, b = data.issue(boss, "一"), data.issue(boss, "二")
    model.reply = lambda t: (_reply("memory", {"text": "手机 13800138000"}, "model") if "问题：一" in t else
                             '{"category":"missing","diagnosis":"没有","proposal":null}')
    worker.request_propose(boss.company_id, None)             # 没有人点（每晚）：找有权限的管理员
    data.drain()
    assert db.scalars(select(Improvement)).all() == []
    assert [db.get(AnswerIssue, x).category for x in (a, b)] == ["model", "missing"]


def test_unjudged_issues_come_first(data, model, boss):
    data.issue(boss, "没看过的")
    for n in range(12):
        data.issue(boss, f"看过的{n}", category="missing")
    model.reply = lambda t: "不知道"
    worker.request_propose(boss.company_id, boss.id)
    data.drain()
    assert len(model.prompts) == 10 and "没看过的" in model.prompts[0]


def test_model_down_stops_early_and_failed_test_says_why(data, db, model, boss, set_config):
    for n in range(5):
        data.issue(boss, f"题{n}")
    model.unavailable = "goose 起不来"
    worker.request_propose(boss.company_id, boss.id)
    assert data.drain() == 1 and db.scalars(select(Improvement)).all() == []
    iid = data.issue(boss)
    data.improvement(boss.company_id, status="Proposed", issue_ids=[str(iid)])
    data.drain()
    i = _one(db)
    assert i.status == "Failed" and i.error.startswith("每一题都没问成")
    set_config("quality.eval_user", "没有这个人")
    i.status = "Proposed"
    db.commit()
    data.drain()
    i = _one(db)
    assert (i.status, i.error) == ("Failed", worker.MSG_NO_USER)


def test_rejected_while_testing_stays_rejected(data, db, model, boss):
    data.question(boss.company_id, "Q001", "哈氏", expect_points=["x"])
    item = data.improvement(boss.company_id, status="Proposed")

    def reply(_):
        from app.core.db import session_scope
        with session_scope() as s:
            s.get(Improvement, uuid.UUID(item)).status = "Rejected"
        return "x"
    model.reply = reply
    data.drain()
    assert _one(db).status == "Rejected"


def test_restart_marks_half_tested(data, db, boss):
    data.improvement(boss.company_id, status="Testing")
    assert worker.fail_unfinished() == 1
    i = _one(db)
    assert (i.status, i.error) == ("Failed", "服务重启，没试完，可以再试一次")


def test_nightly(data, db, boss, set_config):
    data.question(boss.company_id, "Q001", "题")
    three = datetime(2026, 12, 30, 19, 5, tzinfo=timezone.utc)                 # 北京时间 31 日 03:05
    asyncio.run(worker.nightly_tick(three.replace(hour=18)))
    assert worker._take_propose() is None
    set_config("evo.nightly", "off")
    asyncio.run(worker.nightly_tick(three))
    assert worker._take_propose() is None
    worker.reset()
    set_config("evo.nightly", "on")
    asyncio.run(worker.nightly_tick(three))
    assert worker._take_propose() == (boss.company_id, None)
    (run,) = db.scalars(select(EvalRun)).all()
    assert (run.run_as, run.total, run.changes, run.status) == ("boss", 1, "每晚自动跑", "Running")
    assert run.config["evo.nightly"] == "on" and run.config["count.questions"] == "1"
    asyncio.run(worker.nightly_tick(three.replace(minute=20)))                # 同一晚只跑一次
    assert worker._take_propose() is None


@pytest.mark.goose
def test_trial_reaches_the_model_through_real_goose(live, fake_services, data, db, boss):  # noqa: F811
    """真 goose：试公司规则、试别名的那一遍，改法真的到了模型手里；不带改法的那一遍没有。后台循环是应用自己起的。"""
    import time

    data.question(boss.company_id, "Q001", "你好，哈氏", expect_points=["假模型"])
    data.improvement(boss.company_id, "rule", {"text": "暗号甲乙丙"}, status="Proposed")
    data.improvement(boss.company_id, change={"value": "哈氏合金 C276", "aliases": ["哈氏"]}, status="Proposed")
    worker.worker.kick()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        db.expire_all()
        rows = db.scalars(select(Improvement).order_by(Improvement.code)).all()
        if all(i.status in ("Ready", "Failed") for i in rows):
            break
        time.sleep(0.1)
    assert [(i.status, i.error) for i in rows] == [("Ready", None)] * 2
    assert all(i.test["rows"][0]["before"] and i.test["rows"][0]["after"] for i in rows)
    sent = [json.dumps(r["body"], ensure_ascii=False) for r in read_jsonl(fake_services.log_dir / "requests.jsonl")]
    turns = [t for t in sent if "steward__" in t]                             # 真正的问答（起标题那几次不带工具）
    assert ["暗号甲乙丙" in t for t in turns] == [False, True, False, False]
    assert ["哈氏合金 C276" in t for t in turns] == [False, False, False, True]
