"""回答后的核对（照老系统 CitationCheck 的规矩）。"""
from app.modules.chat import citation


def test_cited_numbers():
    assert citation.cited("甲 [1]，乙 [2][3]，丙 [1,4]、丁[5、6]") == [1, 2, 3, 4, 5, 6]
    assert citation.cited("没有引用 [abc] [1234]") == []


def test_sentences_keep_trailing_citation_with_the_sentence():
    assert citation.sentences("压力 10 MPa。[1] 温度 200 ℃ [2]。\n第三句") == [
        "压力 10 MPa。[1]", "温度 200 ℃ [2]。", "第三句"]


def test_numbers_with_units_must_appear_in_cited_text():
    evidence = {1: "设计压力 10 MPa，容积 1,500 L。", 2: "交期 ３０ 天"}
    r = citation.verify("压力 10 MPa，容积 1500 L [1]。交期 45 天 [2]。一共 2 个项目 [1]。没引用的 99 MPa 不核。", evidence)
    assert (r.checked, r.verified) == (3, 2)
    assert [(i.value, i.refs) for i in r.issues] == [("45 天", [2])]
    assert r.missing_refs == []


def test_ranges_years_computed_and_missing_refs():
    evidence = {1: "温度 150 到 200 ℃，2024 年投用"}
    r = citation.verify("温度 150-200 ℃ [1]。2024 年投用 [1]。质保 3 年 [1]。合计 12.5 万元 [1][7]。", evidence, computed=[12.5])
    assert r.missing_refs == [7]
    # 「数字 + 年」只有像年份的（1990–2100）才核，「3 年」这种期限老系统不核，这里照旧
    assert (r.checked, r.verified) == (3, 3)
    assert r.issues == []


def test_highlights_pick_the_sentence_with_matching_numbers():
    chunk = "本规程适用于高压釜。密封面每次开釜后检查。设计压力 10 MPa，超过时停用。"
    spans = citation.highlights(chunk, ["压力不超过 10 MPa [1]。"])
    assert spans and all(chunk[s["start"]:s["start"] + s["length"]] for s in spans)
    assert any("10 MPa" in chunk[s["start"]:s["start"] + s["length"]] for s in spans)
    assert citation.highlights(chunk, []) == []
