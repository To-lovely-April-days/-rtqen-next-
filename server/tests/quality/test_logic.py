"""回答质量的纯逻辑（老系统 QualityLogicTests 翻过来的）。"""
from __future__ import annotations

from app.modules.quality import logic
from app.modules.quality.logic import Card, describe_changes, grade, issue_facts

CARDS = [Card("高压釜维护手册", "高压釜维护手册.pdf", None, True), Card("项目台账", None, "HT-2024-018", False)]


def test_grades_retrieval_and_points():
    s = grade(["维护手册"], ["HT-2024-018"], ["金属缠绕垫|缠绕垫", "每次开釜|开釜后更换"], False,
              "密封用的是缠绕垫，每次开釜后更换。", CARDS, asked=False)
    assert s.retrieval_ok is True
    assert s.answer_ok is True
    assert s.missing_points == []
    assert s.found_docs == ["高压釜维护手册", "项目台账"]


def test_reports_missing_point_and_missing_doc():
    s = grade(["选型表"], [], ["金属缠绕垫|缠绕垫", "开釜"], False, "用缠绕垫。", CARDS, asked=False)
    assert s.retrieval_ok is False
    assert s.answer_ok is False
    assert s.missing_points == ["开釜"]


def test_normalizes_punctuation_and_width():
    # 全角、空格、标点不影响比对
    s = grade([], [], ["1.6 MPa"], False, "设计压力 １．６ＭＰａ。", [], asked=False)
    assert s.answer_ok is True
    assert s.retrieval_ok is None


def test_ask_expectation_counts_toward_answer():
    assert grade([], [], [], True, "直接答了", [], asked=False).answer_ok is False
    assert grade([], [], [], True, "", [], asked=True).answer_ok is True
    assert grade([], [], [], False, "随便", [], asked=False).answer_ok is None


def test_facts_explain_threshold_and_empty_steps():
    payload = """
    {"kind":"assistant",
     "searches":[{"query":"华理 哈氏釜 密封","top":0.58,"found":0},{"query":"别的","top":0.2,"found":0}],
     "steps":[{"tool":"search_documents","label":"搜索资料","result":"没有相关资料","status":"done"},
              {"tool":"query_projects","label":"查项目","detail":"客户=华理","result":"0 个项目","status":"done"},
              {"tool":"fetch_url","label":"打开网页","result":"超时","status":"error"}],
     "evidence":{"used":[],"other":[{"title":"x"},{"title":"y"}]},
     "verify":{"issues":[{"value":"1.6 MPa"}]}}
    """
    facts = issue_facts(payload, 0.62)
    assert any("0.58" in f and "只低一点" in f for f in facts)
    assert any("0.20" in f and "叫法不一样" in f for f in facts)
    assert any("查项目" in f and "0 个项目" in f for f in facts)
    assert not any(f.startswith("「搜索资料」") for f in facts)      # 搜资料的情况已经在上面按分数说了
    assert any("打开网页" in f and "出错" in f for f in facts)
    assert any("2 段资料" in f and "没引用" in f for f in facts)
    assert any("1.6 MPa" in f for f in facts)


def test_facts_tolerates_bad_payload_and_new_shape():
    assert issue_facts(None, 0.6) == []
    assert issue_facts("not json", 0.6) == []
    assert issue_facts("[]", 0.6) == []
    # 新库里是字典；搜索词只是文字（没有分数）时不乱说
    facts = issue_facts({"interrupted": True, "searches": ["夹套"], "evidence": {"used": [], "other": [{}]},
                         "steps": [{"tool": "search_knowledge", "label": "查资料", "result": "没有找到", "status": "done"}]}, 0.6)
    assert facts == ["这条回答中途断了，没有答完。", "搜到了 1 段资料，但回答一段都没引用。"]


def test_describes_config_changes():
    prev = {"retrieval.score_threshold": "0.62", "count.aliases": "30", "count.docs": "100"}
    cur = {"retrieval.score_threshold": "0.55", "count.aliases": "42", "count.docs": "100", "parser.backend": "vlm"}
    lines = describe_changes(prev, cur)
    assert "「没找到」门槛 0.62 → 0.55" in lines
    assert "别名 +12" in lines
    assert "解析方式 （默认） → vlm" in lines
    assert not any(line.startswith("资料") for line in lines)
    assert describe_changes(None, cur) == []


def test_level():
    assert logic.parse_level("Deep") == "deep"
    assert logic.parse_level(None) == "auto" and logic.parse_level("乱写") == "auto"
