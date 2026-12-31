"""找原因、提改法的解析，同一件事合并，挑受影响的测试题（照老系统 EvoPlanTests）；试的结果怎么算。"""
from __future__ import annotations

import uuid

from app.modules.evolve import plan
from app.modules.evolve.overlay import RULES_HEAD, with_rule

SKILLS = {"文献调研": uuid.uuid4(), "壁厚计算": uuid.uuid4()}


def test_alias_proposal_is_parsed():
    raw = ('判断如下：{"category":"alias","diagnosis":"资料里写的是 C-276","proposal":{"type":"alias","value":"C-276",'
           '"aliases":["哈氏合金 C276","C-276"]},"expect_doc":"耐蚀材料选型表","expect_point":null}')
    p = plan.parse_propose(raw, SKILLS)
    assert (p.category, p.type, p.change["value"], p.change["aliases"]) == ("alias", "alias", "C-276", ["哈氏合金 C276"])
    assert (p.expect_doc, p.expect_point) == ("耐蚀材料选型表", None)
    assert plan.title("alias", p.change) == "「哈氏合金 C276」= C-276"


def test_skill_name_must_be_in_the_list():
    ok = plan.parse_propose('{"category":"model","proposal":{"type":"skill","skill":"「文献调研」","add":"只读了摘要的要标出来"}}', SKILLS)
    assert ok.change["skillId"] == str(SKILLS["文献调研"])
    bad = plan.parse_propose('{"category":"model","proposal":{"type":"skill","skill":"不存在的技能","add":"…"}}', SKILLS)
    assert (bad.type, bad.change, bad.category) == (None, None, "model")


def test_only_the_judgement_when_it_cannot_be_fixed():
    p = plan.parse_propose('{"category":"missing","diagnosis":"资料里没有","proposal":null}', SKILLS)
    assert (p.category, p.type) == ("missing", None)
    for bad in ("不知道", "", None, "{坏的}", "[1]"):
        assert plan.parse_propose(bad, SKILLS) is None
    odd = plan.parse_propose('{"category":"乱写","diagnosis":3,"proposal":{"type":"alias","value":1,"aliases":"x"}}', SKILLS)
    assert (odd.category, odd.diagnosis, odd.type) == (None, None, None)


def test_same_thing_has_the_same_key():
    assert plan.key("alias", {"value": "C-276", "aliases": ["哈氏合金 C276"]}) == plan.key("alias", {"value": "c 276", "aliases": ["C276"]})


def test_affected_questions():
    qs = [plan.Question(1, "Q001", "哈氏合金 C276 能耐多少度的稀硫酸"), plan.Question(2, "Q002", "C-276 的许用应力"),
          plan.Question(3, "Q003", "316L 和 304 怎么选")]
    picked = plan.affected("alias", {"value": "C-276", "aliases": ["哈氏合金 C276"]}, qs)
    assert [q.code for q in picked] == ["Q001", "Q002"]
    assert plan.affected("memory", {"text": "x"}, qs) == []
    assert len(plan.affected("rule", {"text": "先查价格库"}, qs)) == 3
    many = [plan.Question(i, f"Q{i}", "题") for i in range(20)]
    assert [q.id for q in plan.affected("rule", {}, many)] == [0, 2, 4, 6, 8, 10, 12, 14]


def test_incomplete_changes_are_dropped():
    assert plan.clean("alias", {"value": "C-276"}) is None
    assert plan.clean("memory", {"text": "报价含税"}) is None
    assert plan.clean("rule", {"text": "问多少钱先查价格库"}) is not None
    # 规则一行一条：换行、开头的横线去掉
    assert plan.clean("rule", {"text": "- 先查价格库\n再联网"})["text"] == "先查价格库 再联网"
    # 词表的别名一栏按「、/」拆开：自己带这些符号的别名存不进去
    assert plan.clean("alias", {"value": "HG/T 20592", "aliases": ["HG/T", "法兰标准"]})["aliases"] == ["法兰标准"]


def test_passed_and_report():
    judged = {"expect_points": ["10 MPa"]}
    assert plan.passed(judged, {"retrieval_ok": None, "answer_ok": True, "used": 0})
    assert not plan.passed(judged, {"retrieval_ok": None, "answer_ok": False, "used": 3})
    assert plan.passed({}, {"retrieval_ok": None, "answer_ok": None, "used": 1})        # 没写该查什么：看用没用上资料
    assert not plan.passed({}, {"used": 1, "error": "超时"})
    r = plan.TestReport([plan.TestRow("Q1", "", "test", False, True, False, True),
                         plan.TestRow("Q2", "", "test", True, False, True, True),
                         plan.TestRow("Q3", "", "issue", True, True)], 61.4)
    v = r.view()
    assert (v["better"], v["worse"], v["total"], v["seconds"], v["note"]) == (1, 1, 3, 61, None)
    assert v["retrieval"] == {"before": 50.0, "after": 100.0} and v["answer"] == {"before": None, "after": None}
    assert plan.gain(v) == 50.0 and plan.gain({"retrieval": {"before": None, "after": 1}}) is None and plan.gain(None) is None
    assert plan.TestReport().view()["note"] == "没有受影响的测试题，也没有能问的错题"


def test_with_rule_joins_the_block_or_adds_one():
    text = f"# 你是谁\n\n{RULES_HEAD}\n- 甲\n\n提问人：张三。\n"
    assert with_rule(text, "乙") == f"# 你是谁\n\n{RULES_HEAD}\n- 乙\n- 甲\n\n提问人：张三。\n"
    assert with_rule("# 你是谁\n", "乙") == f"# 你是谁\n\n{RULES_HEAD}\n- 乙\n"
