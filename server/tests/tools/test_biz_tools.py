"""查价格、材料成本估算、查项目、看取值。价格库、项目台账用假的（照约定的入口）；最后两个用例对着真的那两块跑一遍。"""
from __future__ import annotations

import pytest

from app.core.errors import ApiError
from app.tools import biz_tools
from tests.tools.conftest import rtqen, text_of

PLATE = {"id": 11, "tableName": "2026 原材料价格表", "rowNo": 14, "name": "C276 板", "spec": "δ12", "supplier": "华东特钢", "model": None,
         "priceUnit": "元/kg", "taxLow": 285, "taxHigh": 310.5, "netLow": 252.21, "netHigh": 274.78, "taxDerived": False,
         "leadTime": "30 天", "note": None, "versionDate": "2026-03-01", "stale": False}
VALVE = {"id": 12, "tableName": "采购记录 2026", "rowNo": 3, "name": "卡套直通", "spec": "1/4", "supplier": "世伟洛克", "priceUnit": "元/个",
         "taxLow": 86, "taxHigh": 86, "netLow": None, "netHigh": None, "taxDerived": True, "versionDate": "2026-06-01", "stale": True,
         "priceDate": "2026-05-20", "purchases": 3, "firstDate": "2025-11-02", "minTax": 80, "maxTax": 92.5, "changePct": 7.5}


class FakePrices:
    def __init__(self) -> None:
        self.rows = {11: PLATE, 12: VALVE}
        self.searches: list[tuple] = []
        self.estimates: list[list[dict]] = []

    def search(self, db, user, query, limit=20, *, supplier=None):
        if not user.has("price.view"):
            raise ApiError.forbidden("PRICE_FORBIDDEN", "没有看采购价的权限")
        self.searches.append((query, limit, supplier))
        return [r for r in self.rows.values() if "没有" not in query]

    def estimate(self, db, user, items):
        """按价格库重新取价、重新算；调用方给的价格数字一概不看。"""
        self.estimates.append(items)
        groups: dict[str, dict] = {}
        problems, priced = [], 0
        for i, it in enumerate(items, start=1):
            row = self.rows.get(it.get("price_id"))
            g = groups.setdefault(it["group"], {"name": it["group"], "subLow": 0, "subHigh": 0, "lines": []})
            if row is None:
                status, why, lo, hi = "missing", "价格库里没有这一项的价格", None, None
            elif row["priceUnit"].split("/")[1] != {"公斤": "kg"}.get(it["qty_unit"], it["qty_unit"]):
                status, why, lo, hi = "unit", f"用量单位「{it['qty_unit']}」和计价单位「{row['priceUnit']}」对不上", None, None
            else:
                status, why, lo, hi = "ok", None, it["qty"] * row["taxLow"], it["qty"] * row["taxHigh"]
                priced += 1
            if status != "ok":
                problems.append(f"{it['name']}：{why}")
            g["lines"].append({"i": i, "name": it["name"], "spec": it["spec"], "qty": it["qty"], "qtyUnit": it["qty_unit"], "status": status,
                               "why": why, "ref": it["ref"] if row else None, "priceLow": row and row["taxLow"], "priceHigh": row and row["taxHigh"],
                               "priceUnit": row and row["priceUnit"], "supplier": row and row["supplier"], "subLow": lo, "subHigh": hi,
                               "note": it["note"]})
        # 故意把合计写错：工具要按各行的小计自己再加一遍
        return {"groups": list(groups.values()), "total": {"taxLow": 1, "taxHigh": 2, "netLow": 21690.06, "netHigh": 23631.08},
                "priced": priced, "count": len(items), "oldest": "2026-03-01", "stale": True, "problems": problems}


@pytest.fixture()
def prices():
    fake = FakePrices()
    biz_tools.install(prices=fake)
    return fake


def test_money_is_written_like_the_old_system():
    assert biz_tools.money(None) == "—"
    assert biz_tools.money(285, 310.5) == "285–311"                              # 100 以上不带小数
    assert biz_tools.money(86, 86) == "86" and biz_tools.money(12.5) == "12.5" and biz_tools.money(12800) == "12,800"
    assert biz_tools.money(0.356, 0.4) == "0.36–0.4"


def test_search_prices_numbers_the_hits_for_the_estimate(run_tool, make_user, prices, audit_rows):
    user = make_user(permissions=["price.view", "qa.internal"])
    r = run_tool(user, "search_prices", {"query": "C276 板", "supplier": "华东特钢"})
    assert not r.is_error, text_of(r)
    assert prices.searches == [("C276 板", 12, "华东特钢")]
    lines = text_of(r).strip().split("\n")
    assert lines[0].startswith("[1] 名称：C276 板；规格：δ12；供应商：华东特钢；含税 285–311 元，未税 252–275 元（计价单位 元/kg）；货期：30 天")
    assert lines[0].endswith("来源：2026 原材料价格表 第 14 行 · 版本 2026-03-01")
    assert "含税 86 元（含税价是按未税推算的）" in lines[1]
    assert "最近一次采购：2026-05-20；2025-11-02 以来共采购 3 次，含税 80–92.5 元，比上一次涨 7.5%" in lines[1]
    assert lines[1].endswith("来源：采购记录「采购记录 2026」第 3 行 · 可能过时")
    src = rtqen(r)["sources"]
    assert [s["kind"] for s in src] == ["price", "price"] and src[0]["priceId"] == 11 and src[0]["classification"] == "Confidential"
    assert audit_rows("qa.tool")[-1].detail["tool"] == "search_prices"
    none = run_tool(user, "search_prices", {"query": "没有的东西"})
    assert "价格库里没有查到「没有的东西」" in text_of(none) and "需要找采购询价" in text_of(none)


def test_people_without_the_permission_never_see_prices(run_tool, make_user, prices, audit_rows):
    user = make_user(permissions=["qa.internal"])
    for name, args in (("search_prices", {"query": "C276 板"}), ("cost_estimate", {"title": "估算", "groups": []})):
        r = run_tool(user, name, args)
        assert r.is_error and "没有开启" in text_of(r)                          # 清单里就没有这个工具
    assert prices.searches == [] and prices.estimates == []
    assert audit_rows("tool.denied")[-1].target_id == "cost_estimate"


def test_cost_estimate_is_priced_and_totalled_by_the_system(run_tool, make_user, prices):
    user = make_user(permissions=["price.view"])
    run_tool(user, "search_prices", {"query": "C276 板"})                       # [1] 板，[2] 卡套
    run_tool(user, "calculate", {"expression": "1+1"})
    r = run_tool(user, "cost_estimate", {"title": "材料成本估算 · 50L 加氢釜", "subtitle": "C276 · 16 MPa", "groups": [
        {"name": "主体材料", "lines": [
            {"name": "C276 板（筒体）", "spec": "δ12", "qty": 86, "qty_unit": "kg", "price_ref": 1, "note": "按展开面积估",
             "price": 1, "subtotal": 86},                                        # 模型自己写的价格：不看
            {"name": "C276 锻件", "qty": 20, "qty_unit": "kg", "price_ref": 9}]},   # 9 不是这次查到的价格
        {"name": "阀门与管件", "lines": [
            {"name": "卡套直通", "qty": 12, "qty_unit": "个", "price_ref": 2},
            {"name": "卡套直通（按米）", "qty": 3, "qty_unit": "米", "price_ref": 2}]}]})
    assert not r.is_error, text_of(r)
    sent = prices.estimates[0]
    assert [it["price_id"] for it in sent] == [11, None, 12, 12] and all("price" not in it and "subtotal" not in it for it in sent)
    card = rtqen(r)["cards"][0]
    assert card["kind"] == "estimate" and card["title"] == "材料成本估算 · 50L 加氢釜" and card["subtitle"] == "C276 · 16 MPa"
    assert card["priced"] == 2 and card["count"] == 4 and card["stale"] is True and card["oldest"] == "2026-03-01"
    assert card["total"]["taxLow"] == 86 * 285 + 12 * 86 and card["total"]["taxHigh"] == 86 * 310.5 + 12 * 86      # 不是价格库那边给的 1 和 2
    assert card["groups"][0]["subLow"] == 86 * 285 and card["groups"][1]["subLow"] == 12 * 86
    lines = card["groups"][0]["lines"]
    assert lines[0]["status"] == "ok" and lines[0]["ref"] == 1 and lines[0]["priceLow"] == 285 and lines[0]["subLow"] == 24510
    assert lines[1]["status"] == "missing" and lines[1]["why"] == "编号 [9] 不是这次查到的价格"
    text = text_of(r)
    assert "估算表已显示给用户：材料合计含税 25,542–27,735 元" in text and "4 项里算了 2 项" in text
    assert "没算进去的：C276 锻件：编号 [9] 不是这次查到的价格；卡套直通（按米）：用量单位「米」和计价单位「元/个」对不上" in text
    assert "有可能过时的（最早 2026-03）" in text and "只含材料成本，不含人工、加工和利润" in text
    assert rtqen(r)["step"]["result"] == "2/4 项有价格"
    assert "估算表是空的" in text_of(run_tool(user, "cost_estimate", {"title": "空", "groups": [{"name": "a", "lines": []}]}))


def test_a_number_that_is_not_a_price_cannot_be_used_as_a_price_reference(run_tool, make_user, prices, kb):
    user = make_user(permissions=["price.view", "qa.internal"])
    ds = kb.ensure_dataset("public", "公开库")
    kb.add_text(ds, "报价单.docx", "C276 板 报价 1 元/kg", {})
    run_tool(user, "search_knowledge", {"query": "C276 板 报价"})                 # [1] 是一段资料，不是价格库里的价格
    run_tool(user, "cost_estimate", {"title": "估算", "groups": [{"name": "主体", "lines": [{"name": "C276 板", "qty": 10, "qty_unit": "kg", "price_ref": 1}]}]})
    assert prices.estimates[0][0]["price_id"] is None


# ── 项目台账 ─────────────────────────────────────────

ROW = {"projectNo": "HT-2024-018", "customerName": "华东某研究院", "year": 2024, "deviceType": "加氢釜", "deviceModel": "HT-50",
       "specParams": "50L / 10MPa / C276", "contractAmount": 1280000, "deliveryStatus": "Delivered", "ownerName": "张工"}


class FakeProjects:
    def __init__(self, amount_visible: bool = True) -> None:
        self.asked: list[dict] = []
        self.amount_visible = amount_visible

    def query_result(self, db, user, **filters):
        self.asked.append(filters)
        rows = [] if filters.get("customer") == "没有的客户" else [dict(ROW, contractAmount=ROW["contractAmount"] if self.amount_visible else None)]
        return {"rows": rows, "amountVisible": self.amount_visible, "amountFilterIgnored": not self.amount_visible and "amount_min" in filters,
                "truncated": False}

    def catalog(self, db, user, customer_contains=""):
        return {"deviceTypes": ["加氢釜", "聚合釜"], "customers": ["华东某研究院", "华东石化"] if customer_contains else [],
                "docCategories": ["技术协议", "方案", "报价"]}


def test_query_projects_needs_a_condition_and_numbers_the_rows(run_tool, make_user):
    projects = FakeProjects()
    biz_tools.install(projects=projects)
    user = make_user(permissions=["project.search"])
    empty = run_tool(user, "query_projects", {})
    assert "没有给条件，不查整张台账" in text_of(empty) and projects.asked == []
    r = run_tool(user, "query_projects", {"customer": "华东", "device_type": "加氢釜", "year_from": 2023, "limit": 50})
    assert projects.asked == [{"customer": "华东", "device_type": "加氢釜", "year_from": 2023, "limit": 20}]       # 一次最多 20 个
    assert text_of(r).startswith("共 1 个项目。\n[1] 项目编号 HT-2024-018；客户 华东某研究院；年份 2024；设备类型 加氢釜；型号 HT-50；"
                                 "规模参数 50L / 10MPa / C276；交付状态 已交付；合同金额 1280000（台账原值）；负责人 张工")
    src = rtqen(r)["sources"][0]
    assert src["kind"] == "ledger" and src["projectNo"] == "HT-2024-018" and src["classification"] == "Confidential"
    none = run_tool(user, "query_projects", {"customer": "没有的客户"})
    assert "台账里没有符合这些条件的项目" in text_of(none)


def test_amounts_are_only_for_those_allowed(run_tool, make_user):
    biz_tools.install(projects=FakeProjects(amount_visible=False))
    r = run_tool(make_user(permissions=["project.search"]), "query_projects", {"device_type": "加氢釜", "amount_min": 1000000})
    assert "当前用户无权查看合同金额。金额条件因无权限已忽略。" in text_of(r) and "合同金额 1280000" not in text_of(r)
    assert rtqen(r)["sources"][0]["classification"] == "Internal"
    hidden = run_tool(make_user(permissions=["qa.internal"]), "query_projects", {"device_type": "加氢釜"})
    assert hidden.is_error and "没有开启" in text_of(hidden)                     # 没有查台账权限的人没有这个工具


def test_list_catalog_never_gives_the_whole_customer_list(run_tool, make_user):
    biz_tools.install(projects=FakeProjects())
    user = make_user(permissions=["project.search", "qa.internal"])
    assert text_of(run_tool(user, "list_catalog", {"field": "device_type"})) == "加氢釜、聚合釜"
    assert text_of(run_tool(user, "list_catalog", {"field": "doc_category"})) == "技术协议、方案、报价"
    refused = run_tool(user, "list_catalog", {"field": "customer", "contains": "华"})
    assert "客户名单不整份列出" in text_of(refused)
    assert text_of(run_tool(user, "list_catalog", {"field": "customer", "contains": "华东"})) == "华东某研究院、华东石化"
    # 只能查资料、不能查台账的人：只看得到文档类别
    reader = make_user(permissions=["qa.internal"])
    assert text_of(run_tool(reader, "list_catalog", {"field": "device_type"})) == "没有可列的取值（或无权限）。"


# ── 对着真的那两块跑一遍（它们按约定给的入口对不对得上）──

def test_real_price_library_answers_through_the_agreed_entry(run_tool, make_user):
    pytest.importorskip("app.modules.prices.api")
    user = make_user(permissions=["price.view"])
    r = run_tool(user, "search_prices", {"query": "C276 板"})
    assert not r.is_error and "价格库里没有查到「C276 板」" in text_of(r), text_of(r)
    est = run_tool(user, "cost_estimate", {"title": "估算", "groups": [{"name": "主体", "lines": [{"name": "C276 板", "qty": 10, "qty_unit": "kg"}]}]})
    assert not est.is_error, text_of(est)
    card = rtqen(est)["cards"][0]
    assert card["priced"] == 0 and card["count"] == 1 and card["total"]["taxLow"] == 0
    assert card["groups"][0]["lines"][0]["status"] == "missing"


def test_real_project_ledger_answers_through_the_agreed_entry(run_tool, make_user):
    pytest.importorskip("app.modules.projects.api")
    user = make_user(permissions=["project.search"])
    r = run_tool(user, "query_projects", {"customer": "华东", "year_from": 2020, "delivery_status": "Delivered"})
    assert not r.is_error and "台账里没有符合这些条件的项目" in text_of(r), text_of(r)
    cat = run_tool(user, "list_catalog", {"field": "device_type"})
    assert not cat.is_error and "没有可列的取值" in text_of(cat)
