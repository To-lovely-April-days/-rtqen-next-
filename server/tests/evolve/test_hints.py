"""问题里的叫法对到公司的标准说法（照老系统 QuestionHintsTests），和怎么附给模型。"""
from __future__ import annotations

from app.core.deps import build_current_user
from app.modules.evolve import hints, overlay
from app.modules.evolve.hints import TermEntry
from app.modules.vocab.models import VocabTerm

TERMS = [
    TermEntry("客户", "华东理工大学", ("华东理工", "ECUST")),
    TermEntry("客户", "华南理工大学"),
    TermEntry("客户", "北京化工大学"),
    TermEntry("常用说法", "哈氏合金 C276", ("哈氏", "HC276", "C-276")),
    TermEntry("常用说法", "聚丙烯", ("PP",)),
    TermEntry("设备", "反应釜", ("高压釜", "釜")),
]
CUSTOMERS = [t for t in TERMS if t.kind == "客户"]


def _hits(q):
    return [(said, t.value) for said, t in hints.alias_hits(q, TERMS)]


def test_aliases_map_to_standard_terms():
    got = _hits("那台哈氏的高压釜密封多久换")
    assert ("哈氏", "哈氏合金 C276") in got and ("高压釜", "反应釜") in got
    assert all(v != "反应釜" for _, v in _hits("反应釜的密封"))
    assert all(v != "聚丙烯" for _, v in _hits("PPL 棒多少钱"))          # 英文别名要整词
    assert ("PP", "聚丙烯") in _hits("PP 棒多少钱")


def test_customer_abbreviations():
    (hit,) = [x for x in hints.abbreviations("华理那台釜什么时候发货", CUSTOMERS) if x[0] == "华理"]
    assert len(hit[1]) == 2
    assert ("北化", ["北京化工大学"]) in hints.abbreviations("北化的项目", CUSTOMERS)
    assert hints.abbreviations("华东理工大学和华南理工大学的项目", CUSTOMERS) == []


def test_pressure_units():
    (u,) = hints.unit_hints("16 公斤的釜能做 200 度的氢化吗")
    assert "1.57 MPa" in u and "16 kgf/cm²" in u
    assert hints.unit_hints("设计压力 1.6 MPa") == []


def test_build_and_expand():
    text = hints.build("北化那台哈氏釜，16公斤够不够", TERMS)
    assert "「哈氏」= 哈氏合金 C276" in text and "北京化工大学" in text and "kgf/cm²" in text
    assert hints.build("你好", TERMS) == ""
    q = hints.expand("北化 哈氏釜 密封", TERMS)
    assert "哈氏合金 C276" in q and "北京化工大学" in q


def test_prompt_context_reads_the_vocab_and_hides_customers_from_outsiders(db, make_user):
    db.add(VocabTerm(vocab_key="common_term", value="哈氏合金 C276", aliases="哈氏"))
    db.add(VocabTerm(vocab_key="common_term", value="停用的", aliases="哈氏", is_active=False))
    db.add(VocabTerm(vocab_key="customer_name", value="北京化工大学"))
    db.commit()
    inside = build_current_user(db, make_user(permissions=["qa.internal"]).id, check_session=False)
    outside = build_current_user(db, make_user(permissions=["qa.self"], kind="Customer").id, check_session=False)
    body = {"question": "北化那台哈氏釜"}
    text = overlay.prompt_context(db, inside, None, body)
    assert text.startswith(overlay.HINTS_HEAD) and "哈氏合金 C276" in text and "北京化工大学" in text and "停用的" not in text
    text = overlay.prompt_context(db, outside, None, body)
    assert "哈氏合金 C276" in text and "北京化工大学" not in text
    assert overlay.prompt_context(db, inside, None, {"question": "你好"}) is None
