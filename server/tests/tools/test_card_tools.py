"""卡片工具：组件（show_block）和表格（show_table）。卡片的样子要对上界面的 ToolArtifact。"""
from __future__ import annotations

from app.tools.registry import TURN_IDLE_SECONDS, registry
from app.tools.server import conversation_key
from tests.tools.conftest import rtqen, text_of


def _card(result):
    cards = rtqen(result)["cards"]
    assert len(cards) == 1
    return cards[0]


def test_block_card_has_the_shape_the_chat_page_renders(run_tool, make_user):
    user = make_user()
    r = run_tool(user, "show_block", {"kind": "flow", "title": "加氢流程", "note": "按客户工艺包",
                                      "data": {"nodes": [{"id": "a", "label": "进料"}, {"id": "b", "label": "反应"}],
                                               "edges": [{"from": "a", "to": "b"}]}})
    card = _card(r)
    assert set(card) == {"kind", "block", "title", "note", "data", "draft", "replaces"}
    assert card["kind"] == "block" and card["block"] == "flow" and card["title"] == "加氢流程" and card["note"] == "按客户工艺包"
    assert card["data"]["edges"] == [{"from": "a", "to": "b"}] and card["draft"] and card["replaces"] is None
    assert text_of(r) == "组件已显示给用户。回答里不用再把这部分内容写一遍。"
    assert "进料" not in text_of(r)                      # 卡片内容不给模型
    assert rtqen(r)["step"]["result"] == "已显示" and rtqen(r)["step"]["label"] == "显示组件"

    memo = _card(run_tool(user, "show_block", {"kind": "callout", "data": {"tone": "注意", "title": "备忘", "text": "先确认介质"}}))
    assert memo["block"] == "callout" and memo["title"] == "" and memo["data"]["tone"] == "注意"


def test_block_rejects_what_it_cannot_show(run_tool, make_user):
    user = make_user()
    assert "没有「hologram」这种组件" in text_of(run_tool(user, "show_block", {"kind": "hologram", "data": {}}))
    assert "参数不对" in text_of(run_tool(user, "show_block", {"kind": "flow", "data": "nodes"}))
    assert "参数不对" in text_of(run_tool(user, "show_block", {"kind": "flow"}))
    big = run_tool(user, "show_block", {"kind": "steps", "data": {"items": [{"title": "x" * 500}] * 100}})
    assert big.is_error and "太长" in text_of(big) and rtqen(big)["cards"] == []


def test_calculation_sheet_is_rechecked_and_fixed_card_replaces_the_flagged_one(run_tool, make_user):
    user = make_user()
    wrong = run_tool(user, "show_block", {"kind": "formula", "title": "液压试验压力",
                                          "data": {"formula": "PT = 1.25·P", "result": {"expr": "1.25*16", "value": "25 MPa"}}})
    first = _card(wrong)
    assert first["data"]["result"]["checked"] is False and first["data"]["result"]["computed"] == "20"
    assert "计算结果写的是 25 MPa，按式子算是 20" in text_of(wrong) and "重新显示一次" in text_of(wrong)
    assert rtqen(wrong)["step"]["result"] == "核对有问题"

    fixed = run_tool(user, "show_block", {"kind": "formula", "title": "液压试验压力（修订）",
                                          "data": {"formula": "PT = 1.25·P", "result": {"expr": "1.25*16", "value": "20 MPa"}}})
    second = _card(fixed)
    assert second["data"]["result"]["checked"] is True
    assert second["replaces"] == first["draft"]         # 界面上换掉上一张，只留一张
    assert rtqen(fixed)["step"]["result"] == "已改好，换掉上一张"
    assert 20.0 in rtqen(fixed)["computed"]

    # 名字不一样的另一张计算书不换谁
    other = _card(run_tool(user, "show_block", {"kind": "formula", "title": "壁厚",
                                                "data": {"result": {"expr": "2*3", "value": "6 mm"}}}))
    assert other["replaces"] is None


def test_stops_asking_for_fixes_when_a_redraw_does_not_help(run_tool, make_user):
    user = make_user()
    data = {"reactants": [{"coef": 1, "formula": "CH4"}, {"coef": 1, "formula": "O2"}],
            "products": [{"coef": 1, "formula": "CO2"}, {"coef": 2, "formula": "H2O"}]}
    r1 = run_tool(user, "show_block", {"kind": "reaction", "title": "甲烷燃烧", "data": data})
    assert "重新显示一次" in text_of(r1) and _card(r1)["data"]["balance"]["ok"] is False
    data2 = {**data, "above": "点燃"}       # 改了，但没改对
    r2 = run_tool(user, "show_block", {"kind": "reaction", "title": "甲烷燃烧", "data": data2})
    assert "不要再重画了" in text_of(r2) and _card(r2)["replaces"] == _card(r1)["draft"]


def test_quotes_are_checked_against_the_cited_passage(run_tool, make_user, kb):
    ds = kb.ensure_dataset("std", "标准规范")
    kb.add_text(ds, "GB150.txt", "4.6.2.2 液压试验\n内压容器液压试验压力的最低值，按下式确定：PT = 1.25 P")
    user = make_user(permissions=["qa.internal"])
    n = rtqen(run_tool(user, "search_knowledge", {"query": "液压试验压力"}))["sources"][0]["n"]
    r = run_tool(user, "show_block", {"kind": "quote", "data": {"items": [
        {"text": "内压容器液压试验压力的最低值按下式确定", "ref": n},
        {"text": "液压试验压力取设计压力的 1.5 倍", "ref": f"[{n}]"},
        {"text": "没有出处的话"}]}})
    items = _card(r)["data"]["items"]
    assert [i["verified"] for i in items] == [True, False, None]
    assert f"在 [{n}] 里没找到原文" in text_of(r)


def test_identical_block_is_not_shown_twice_in_one_turn(run_tool, make_user):
    user = make_user()
    args = {"kind": "checklist", "title": "开釜前检查", "data": {"items": [{"text": "泄压"}, {"text": "降温"}]}}
    assert rtqen(run_tool(user, "show_block", args))["cards"]
    again = run_tool(user, "show_block", args)
    assert rtqen(again)["cards"] == [] and "一模一样" in text_of(again) and rtqen(again)["step"]["empty"]

    # 用户又说话了（新的一轮）：可以再显示
    key = conversation_key(user.id, "s1")
    registry.begin_turn(key)
    assert rtqen(run_tool(user, "show_block", args))["cards"]
    # 没人通知新的一轮，但隔了很久：也算新的一轮
    registry.peek(key).touched -= TURN_IDLE_SECONDS + 1
    assert rtqen(run_tool(user, "show_block", args))["cards"]


def test_molecule_and_thermal_cards_carry_system_computed_values(run_tool, make_user):
    user = make_user()
    mol = _card(run_tool(user, "show_block", {"kind": "molecule", "data": {"smiles": "CCO", "name": "乙醇"}}))
    assert mol["data"]["formula"] == "C2H6O" and mol["data"]["weight"] == 46.07
    bad = run_tool(user, "show_block", {"kind": "molecule", "data": {"smiles": "C1CC"}})
    assert "SMILES「C1CC」有问题" in text_of(bad) and "error" in _card(bad)["data"]
    th = _card(run_tool(user, "show_block", {"kind": "thermal", "data": {
        "dH": -250, "conc": 2, "density": 0.79, "cp": 2.5, "Tp": 120, "TD24": 210, "MTT": 250, "accumulation": 0.2}}))
    assert th["data"]["computed"]["batch"]["class"] == 5 and th["data"]["computed"]["semi"]["class"] == 2


def test_big_drawing_redrawn_replaces_the_previous_one(run_tool, make_user):
    user = make_user()

    def pfd(flow):
        return {"kind": "pfd", "title": "加氢工段", "data": {
            "units": [{"id": "R-101", "type": "reactor"}, {"id": "E-101", "type": "cooler"}],
            "streams": [{"id": "1", "to": "R-101", "flow": 100, "unit": "kg/h"},
                        {"id": "2", "from": "R-101", "to": "E-101", "flow": flow, "unit": "kg/h"},
                        {"id": "3", "from": "E-101", "flow": flow, "unit": "kg/h"}]}}

    first = run_tool(user, "show_block", pfd(90))
    assert "R-101 物料不平" in text_of(first)
    second = run_tool(user, "show_block", pfd(100))
    assert _card(second)["replaces"] == _card(first)["draft"]
    assert _card(second)["data"]["balance"]["items"][0]["ok"] is True
    # 另一套装置（位号对不上）是另一张图，不换
    other = _card(run_tool(user, "show_block", {"kind": "pfd", "title": "加氢工段", "data": {
        "units": [{"id": "T-201", "type": "tank"}, {"id": "P-201", "type": "pump"}], "streams": []}}))
    assert other["replaces"] is None


def test_table_card_shape_limits_and_replacement(run_tool, make_user):
    user = make_user()
    r = run_tool(user, "show_table", {
        "kind": "nonsense", "title": "历史项目 " + "长" * 80,
        "columns": [{"label": "项目", "type": "project"}, {"label": "金额"}] + [{"label": f"c{i}"} for i in range(20)],
        "rows": [["HT-1", 12.5, "多出来的"] + ["x"] * 30] * 100, "highlight": 99, "note": "来源：台账"})
    card = _card(r)
    assert set(card) == {"kind", "style", "title", "columns", "rows", "highlight", "note", "draft", "replaces"}
    assert card["kind"] == "table" and card["style"] == "plain" and card["highlight"] is None and card["note"] == "来源：台账"
    assert len(card["title"]) == 61 and len(card["columns"]) == 12 and len(card["rows"]) == 80
    assert card["columns"][0] == {"label": "项目", "type": "project"} and card["columns"][1] == {"label": "金额", "type": "text"}
    assert card["rows"][0][:2] == ["HT-1", "12.5"] and len(card["rows"][0]) == 12
    assert "已显示给用户（80 行）" in text_of(r) and rtqen(r)["step"]["result"] == "80 行"

    assert "至少要有一列、一行" in text_of(run_tool(user, "show_table", {"kind": "plain", "title": "空", "columns": [{"label": "a"}], "rows": []}))

    base = {"kind": "compare", "title": "方案对比", "columns": [{"label": "项"}, {"label": "A"}, {"label": "B"}]}
    v1 = _card(run_tool(user, "show_table", {**base, "rows": [["压力", "2.5", "3.0"], ["材质", "316L", "C276"]]}))
    same = run_tool(user, "show_table", {**base, "rows": [["压力", "2.5", "3.0"], ["材质", "316L", "C276"]]})
    assert rtqen(same)["cards"] == [] and "一模一样" in text_of(same)
    v2 = _card(run_tool(user, "show_table", {**base, "rows": [["压力", "2.5", "3.0"], ["材质", "316L", "C276"], ["价格", "1", "2"]]}))
    assert v2["replaces"] == v1["draft"]
    # 同名的表出一次、改一次，第三次不再出（老系统的规矩）
    v3 = run_tool(user, "show_table", {**base, "rows": [["压力", "2.5", "3.0"], ["材质", "316L", "C276"], ["价格", "1", "3"]]})
    assert rtqen(v3)["cards"] == [] and "不再重出" in text_of(v3)
    # 同名但内容是另一部分的表：两张都留
    part2 = _card(run_tool(user, "show_table", {**base, "rows": [["电机", "a", "b"], ["减速机", "c", "d"]]}))
    assert part2["replaces"] is None
