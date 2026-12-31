"""文献任务的范围、筛选、摘条件（老系统 LitTaskTests 翻过来的）：模型给的东西都要对回原文，对不上的不进结果。"""
from __future__ import annotations

from app.modules.lit_tasks import plan
from app.modules.lit_tasks.plan import Item, Spec


def test_spec_is_clamped_to_a_size_that_can_finish():
    s = Spec(topic="  PA66 连续缩聚条件 ", keywords=["nylon 66", "NYLON 66", " ", "尼龙66"], max_papers=500, max_full=99,
             minutes=1, papers=False, patents=False).clamp()
    assert s.topic == "PA66 连续缩聚条件"
    assert s.keywords == ["nylon 66", "尼龙66"]
    assert s.max_papers == 60
    assert s.max_full == 20
    assert s.minutes == 10
    assert s.papers is True
    assert s.fields == ["条件", "结果"]


def test_spec_round_trips_camel_case_and_defaults():
    s = Spec.from_dict({"topic": "加氢", "keywords": ["hydrogenation"], "maxPapers": 12, "fields": ["温度", "page", "温度"],
                        "patents": False}).clamp()
    assert s.to_dict() == {"topic": "加氢", "keywords": ["hydrogenation"], "papers": True, "patents": False,
                           "maxPapers": 12, "maxFull": 12, "minutes": 30, "fields": ["温度"], "purpose": ""}
    assert Spec.from_dict(None).clamp().topic == "" and Spec.from_dict({"maxPapers": "乱写"}).max_papers == 40
    assert Spec(topic="只有题目").clamp().keywords == ["只有题目"]


def test_screen_by_number():
    verdicts = plan.parse_screen('好的：[{"n":1,"relevant":true,"why":"讲连续缩聚"},{"n":2,"relevant":false}]')
    assert verdicts[1] == (True, "讲连续缩聚")
    assert verdicts[2] == (False, None)
    assert plan.parse_screen("没法判断") == {}
    assert plan.parse_screen(None) == {}


def test_extract_replaces_numbers_not_in_source_with_dash():
    source = "[第 3 页]\nThe prepolymerization was carried out at 230 °C and 1.7 MPa for 1.5 h."
    raw = '{"rows":[{"温度":"230 ℃","压力":"1.8 MPa","停留时间":"1.5 h","page":"3"}],"note":"预缩聚条件"}'
    rows, note = plan.parse_extract(raw, ["温度", "压力", "停留时间"], source)
    assert len(rows) == 1
    assert rows[0]["温度"] == "230 ℃"
    assert rows[0]["压力"] == "—"          # 原文是 1.7，模型写成 1.8：不进表
    assert rows[0]["停留时间"] == "1.5 h"
    assert rows[0]["page"] == "3"
    assert note == "预缩聚条件"


def test_extract_drops_rows_that_are_all_dashes():
    rows, _ = plan.parse_extract('{"rows":[{"温度":"—","压力":"999 MPa"}]}', ["温度", "压力"], "nothing here")
    assert rows == []
    assert plan.parse_extract("没有 JSON", ["温度"], "x") == ([], None)
    assert plan.parse_extract('{"rows": "坏的", "note": "只有说明"}', ["温度"], "x") == ([], "只有说明")


def test_prompts_carry_the_scope_and_ask_for_json():
    s = Spec(topic="PA66 连续缩聚", fields=["温度", "压力"], purpose="5 m³ 预缩聚釜选型参考").clamp()
    assert "调研：PA66 连续缩聚" in plan.screen_prompt(s) and '[{"n":1,"relevant":true' in plan.screen_prompt(s)
    e = plan.extract_prompt(s)
    assert '{"rows":[{"温度":"…","压力":"…","page":"3"}],"note"' in e and "不推算、不换算" in e
    assert "### 对5 m³ 预缩聚釜选型参考的意思" in plan.summary_prompt(s)
    assert "### 怎么用" in plan.summary_prompt(Spec(topic="x").clamp())
    assert "正式设计以有资质的设计单位为准" in plan.summary_prompt(s)


def test_inputs_and_small_helpers():
    a = Item(n=1, kind="论文", title="A study", meta="J · 2021 · 被引 12", year="2021", abstract="x" * 500, full=True,
             rows=[{"温度": "230 ℃", "压力": "—", "page": "3"}])
    b = Item(n=2, kind="专利", title="一种装置", note="讲装置结构")
    s = Spec(topic="t", fields=["温度", "压力"]).clamp()
    assert plan.screen_input([a]).startswith("[1] 论文｜A study（J · 2021 · 被引 12）\n" + "x" * 400 + "…")
    text = plan.summary_input(s, [a, b])
    assert "[1] 论文 · 2021｜A study｜读了全文\n  - 温度 230 ℃；压力 —（第 3 页）" in text
    assert "[2] 专利｜一种装置｜只读了摘要\n  - 讲装置结构" in text
    assert plan.row_brief(a.rows[0], s.fields) == "230 ℃"
    assert plan.year_of("期刊 · 2021 · 被引 12") == "2021" and plan.year_of("没有年份") == ""
    assert plan.title_key("Nylon-66: A Study！尼龙") == "nylon66astudy尼龙"
    p = plan.Progress()
    for i in range(15):
        p.add(f"第 {i} 步", "细节")
    assert len(p.logs) == 12 and p.logs[0]["text"] == "第 14 步"
    assert plan.Progress.from_dict(p.to_dict()).to_dict() == p.to_dict()
