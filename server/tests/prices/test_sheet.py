"""价格表导入的纯逻辑。从老系统 PriceSheetTests.cs 原样翻过来的，是验收的底线：改 sheet.py 之前先看这里。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal as D

import pytest

from app.modules.prices import sheet
from app.modules.prices.sheet import CellRange, SheetGrid, SheetRow


def R(no: int, *cells: str) -> SheetRow:
    return SheetRow(no, list(cells))


def test_two_row_supplier_header_is_unpivoted_one_offer_per_supplier():
    g = SheetGrid("Sheet1", [
        R(1, "物料代码", "物料名称", "规格", "OSK", "", "析钛", "", "世伟洛克"),
        R(2, "", "", "", "单价", "型号", "单价", "型号", ""),
        R(3, "08.01.12.0200", "卡套直通接头", "1/4卡套直通，材质：316L", "30", "SS-SF-F4", "26", "SS-U-K4F", "48"),
        R(4, "08.01.12.0300", "卡套直通接头", "3/8卡套直通，材质：316L", "", "", "41", "SS-U-K6F", ""),
    ], [CellRange(1, 0, 2, 0), CellRange(1, 1, 2, 1), CellRange(1, 2, 2, 2), CellRange(1, 3, 1, 4),
        CellRange(1, 5, 1, 6), CellRange(1, 7, 2, 7)])
    grid, cols, di, header = sheet.guess(g)
    assert header == 1
    assert any(m.field == "price" and m.supplier == "OSK" for m in cols)
    assert any(m.field == "model" and m.supplier == "析钛" for m in cols)
    assert any(m.field == "price" and m.supplier == "世伟洛克" for m in cols)
    items, issues = sheet.extract(grid, cols, di, "标准品")
    assert len(items) == 4   # 第 3 行三家，第 4 行只有析钛
    (xt,) = [i for i in items if i.row_no == 3 and i.supplier == "析钛"]
    assert xt.tax_low == D(26)
    assert xt.model == "SS-U-K4F"
    assert xt.material == "316L"
    assert xt.code == "08.01.12.0200"
    assert len([i for i in items if i.row_no == 4]) == 1
    assert issues == []


def test_merged_price_unit_fills_down_and_conflicts_ranges_and_derived_tax_are_reported():
    g = SheetGrid("Sheet1", [
        R(1, "序号", "产品名称", "产品规格（外径）", "单位", "含税单价（元）", "未税单价（元）", "", "备注"),
        R(3, "1", "316L棒", "Ф8", "米", "26.1", "23.1", "元/kg", ""),
        R(4, "2", "316L管", "φ158*5", "米", "36-40", "", "", "管径薄价格高"),
        R(5, "3", "铝型材", "80*80", "米", "", "693.81", "", ""),
        R(6, "4", "C276棒", "φ30", "米", "无", "", "", ""),
    ], [CellRange(3, 6, 5, 6)])
    grid, cols, di, _ = sheet.guess(g)
    assert cols[6].field == "price_unit"
    items, issues = sheet.extract(grid, cols, di, "原材料")
    assert items[1].price_unit == "元/kg"   # 合并单元格往下补
    assert (items[1].tax_low, items[1].tax_high) == (D(36), D(40))
    assert items[2].tax_derived
    assert items[2].tax_low == D("784.01")   # 693.81 × 1.13 取两位
    assert items[3].tax_low is None
    assert items[3].price_unit == "元/米"   # 没写计价单位：按数量单位
    assert any(i.kind == "unit" and i.count == 3 for i in issues)
    assert any(i.kind == "range" and i.rows == [4] for i in issues)
    assert any(i.kind == "derived" for i in issues)
    assert any(i.kind == "missing" and i.rows == [6] for i in issues)
    # 传进来的原表不能被改掉（同一份还要拿去认别的工作表）
    assert g.rows[2].cells[6] == ""


def test_price_column_without_header_is_found_by_its_numbers_and_name_falls_back_to_table():
    g = SheetGrid("Sheet1", [
        R(1, "序号", "名称", "描述", "", ""),
        R(2, "1", "热电偶", "长度300mm直径1/2", "", ""),
        R(3, "2", "热电偶(标准常用)", "长度121mm直径1mm", "", "55"),
        R(4, "3", "热电偶(标准常用)", "长度137mm直径1mm", "", "60"),
    ], [])
    grid, cols, di, _ = sheet.guess(g)
    assert cols[4].field == "price"
    items, issues = sheet.extract(grid, cols, di, "热电偶")
    assert len(items) == 3
    assert items[1].tax_low == D(55)
    assert any(i.kind == "noheader" for i in issues)
    assert any(i.kind == "missing" and i.count == 1 for i in issues)

    no_name = SheetGrid("球阀类", [R(1, "分组名称", "品牌", "接口尺寸", "型号", "单价(元)"),
                                R(2, "1/4英寸", "世奥", "1/4英寸", "SS-2BV3-F4", "190")], [])
    g2, m2, d2, _ = sheet.guess(no_name)
    i2, _ = sheet.extract(g2, m2, d2, "球阀")
    assert i2[0].name == "球阀"
    assert i2[0].supplier == "世奥"
    assert i2[0].group == "1/4英寸"


@pytest.mark.parametrize("text,low,high", [
    ("26.1", "26.1", "26.1"),
    ("¥1,120", "1120", "1120"),
    ("36-40", "36", "40"),
    ("40~36", "36", "40"),
    ("约 19 元", "19", "19"),
    ("￥1，120", "1120", "1120"),   # 全角的也认
])
def test_prices_parse(text, low, high):
    assert sheet.parse_price(text) == (D(low), D(high))


@pytest.mark.parametrize("text", ["无", "", "-", "面议", "/", "0", "-5", "NaN", "Infinity", "1_000", None])
def test_non_prices_are_empty(text):
    assert sheet.parse_price(text)[0] is None


def test_diff_counts_up_down_added_removed():
    old = [("a", "A", None, None, D(100)), ("b", "B", None, None, D(50)), ("c", "C", None, None, D(10))]
    now = [("a", "A", None, None, D(110)), ("b", "B", None, None, D(40)), ("d", "D", None, None, D(5))]
    d = sheet.diff(old, now)
    assert (d.up, d.down, d.added, d.removed) == (1, 1, 1, 1)
    assert d.top[0].pct == -20


def test_diff_with_zero_or_missing_old_price_counts_as_same():
    d = sheet.diff([("a", "A", None, None, D(0)), ("b", "B", None, None, None)],
                   [("a", "A", None, None, D(5)), ("b", "B", None, None, D(5))])
    assert (d.up, d.down, d.same) == (0, 0, 2)


def test_version_date_is_read_from_file_name():
    assert sheet.date_in_name("原材料单价表-HT20240409.xlsx") == date(2024, 4, 9)
    assert sheet.date_in_name("球阀 2026-11-18.xlsx") == date(2026, 11, 18)
    assert sheet.date_in_name("球阀.xlsx") is None
    assert sheet.date_in_name("表 20241340.xlsx") is None   # 不是日期


def test_cost_lines_convert_units_and_refuse_mismatches():
    kg = sheet.cost_line(D(86), "kg", D(410), D(410), "元/kg")
    assert (kg.status, kg.sub_low) == ("ok", D(35260))
    rng = sheet.cost_line(D(14), "公斤", D(380), D(420), "元/kg")
    assert (rng.sub_low, rng.sub_high) == (D(5320), D(5880))
    per_five = sheet.cost_line(D(10), "kg", D(300), D(300), "元/5kg")
    assert per_five.sub_low == D(600)
    mm = sheet.cost_line(D("0.5"), "米", D("0.2"), D("0.2"), "元/mm")
    assert mm.sub_low == D(100)
    assert sheet.cost_line(D(3), "米", D(26), D(26), "元/kg").status == "unit"
    assert sheet.cost_line(D(1), "套", None, None, None).status == "missing"
    assert sheet.cost_line(D(1), "支", D(70), D(70), None).status == "ok"
    assert sheet.cost_line(None, "kg", D(70), D(70), "元/kg").status == "noqty"
    assert sheet.cost_line(D(1), "kg", D(70), D(70), "元/0kg").status == "unit"


# ── 采购记录（金蝶、用友导出的采购订单序时簿）────────────────

def ledger() -> SheetGrid:
    return SheetGrid("采购订单序时簿", [
        R(1, "供应商", "日期", "单据编号", "物料名称", "规格型号", "数量", "单位", "交货日期", "单价", "税率(%)", "供应商型号",
          "物料长代码", "实际含税单价", "价税合计"),
        R(2, "温州甲贸易有限公司", "2026-01-02", "PO26010001", "步进电机", "86x116 扭矩8.5NM", "30", "个", "2026-01-06",
          "185.8407", "13.00", "", "05.002.20LHD86", "210", "6300"),
        R(3, "", "", "", "行星减速机", "减速比 1:10", "30", "个", "2026-01-06", "159.292", "13.00", "", "05.002.20LPX86", "", "5400"),
        R(4, "", "2026-01-03", "PO26010002", "标定费", "", "1", "次", "2026-01-10", "188.68", "6", "", "", "", "200"),
        R(5, "江阴乙建材有限公司", "2026-03-05", "PO26030001", "步进电机", "86x116 扭矩8.5NM", "10", "个", "", "176.99", "13",
          "", "05.002.20LHD86", "200", "2000"),
    ], [])


def test_purchase_order_columns_are_recognised():
    """采购订单的列认对：单价是未税、规格型号是规格、日期和税率都认。"""
    _, cols, _, _ = sheet.guess(ledger())

    def f(header: str) -> str:
        (m,) = [m for m in cols if m.header == header]
        return m.field

    assert f("供应商") == "supplier"
    assert f("日期") == "date"
    assert f("交货日期") == "ignore"
    assert f("单据编号") == "ignore"
    assert f("价税合计") == "ignore"
    assert f("规格型号") == "spec"
    assert f("供应商型号") == "model"
    assert f("单价") == "price_net"
    assert f("实际含税单价") == "price"
    assert f("税率(%)") == "tax_rate"


def test_ledger_rows_inherit_supplier_and_date_and_use_row_tax_rate():
    """同一张订单的后续行沿用供应商和日期；新订单没写供应商就是没写；按每行税率推算。"""
    grid, cols, di, _ = sheet.guess(ledger())
    items, issues = sheet.extract(grid, cols, di, "采购")
    (r3,) = [i for i in items if i.row_no == 3]
    assert r3.supplier == "温州甲贸易有限公司"
    assert r3.date == date(2026, 1, 2)
    assert r3.tax_low == D(180)   # 只有未税 159.292，按这一行 13% 推算
    assert r3.tax_derived
    (r4,) = [i for i in items if i.row_no == 4]
    assert r4.supplier is None    # 新订单（日期写了）供应商空着：不沿用上一张订单的
    assert r4.tax_low == D(200)   # 6% 的服务费按 6% 推算，不是 13%
    (r2,) = [i for i in items if i.row_no == 2]
    assert r2.tax_low == D(210)
    assert r2.net_low == D("185.8407")
    assert not r2.tax_derived
    (r5,) = [i for i in items if i.row_no == 5]
    assert r2.key != r5.key       # 同一物料不同供应商：分开算最近价
    assert any(i.kind == "filled" and i.count == 1 for i in issues)
    assert any(i.kind == "ledger" for i in issues)


@pytest.mark.parametrize("s,expected", [
    ("2026-01-02", date(2026, 1, 2)),
    ("2026/1/2 0:00:00", date(2026, 1, 2)),
    ("2026年1月2日", date(2026, 1, 2)),
    ("46024", date(2026, 1, 2)),
    ("46024.5", date(2026, 1, 2)),
    ("2026-13-40", None),
    ("", None),
    ("30", None),
])
def test_dates_in_cells(s, expected):
    assert sheet.date_of(s) == expected


@pytest.mark.parametrize("s,expected", [("13.00", "1.13"), ("13%", "1.13"), ("0.06", "1.06"), ("3", "1.03"), ("13％", "1.13")])
def test_tax_rates(s, expected):
    assert sheet.rate_of(s) == D(expected)


@pytest.mark.parametrize("s", ["", "免税啊", "-3", "45", None])
def test_bad_tax_rates(s):
    assert sheet.rate_of(s) is None


def test_price_list_without_date_column_does_not_inherit_supplier():
    """没有日期列的价格表照旧：不沿用上一行的供应商。"""
    g = SheetGrid("Sheet1", [
        R(1, "名称", "规格", "供应商", "单价"),
        R(2, "卡套接头", "1/4", "OSK", "30"),
        R(3, "卡套接头", "3/8", "", "41"),
    ], [])
    grid, cols, di, _ = sheet.guess(g)
    items, issues = sheet.extract(grid, cols, di, "标准品")
    (r3,) = [i for i in items if i.row_no == 3]
    assert r3.supplier is None
    assert all(i.date is None for i in items)
    assert not any(i.kind in ("ledger", "filled") for i in issues)


# ── 老测试之外补的几条 ───────────────────────────────────

def test_repeated_header_rows_and_blank_rows_are_skipped():
    g = SheetGrid("Sheet1", [
        R(1, "名称", "规格", "单价"),
        R(2, "卡套接头", "1/4", "30"),
        R(3, "", "", ""),
        R(4, "名称", "规格", "单价"),
        R(5, "卡套接头", "3/8", "41"),
    ], [])
    grid, cols, di, _ = sheet.guess(g)
    items, _ = sheet.extract(grid, cols, di, "标准品")
    assert [i.row_no for i in items] == [2, 5]


def test_key_normalises_phi_and_multiplication_signs():
    assert sheet.key_of("316L 管", "Ф158×5", None, None) == sheet.key_of("316l管", "φ158*5", "", "")
    assert sheet.material_of("c-276 棒") == "C276"
    assert sheet.material_of("玻璃") is None


def test_unit_helpers():
    assert sheet.unit_base("KG") == "kg"
    assert sheet.unit_base("（公斤）") == "kg"
    assert sheet.unit_base("GK") == "kg"
    assert sheet.price_unit_of("元/5kg") == ("kg", D(5))
    assert sheet.price_unit_of("元／米") == ("m", D(1))
    assert sheet.price_unit_of(None) == ("", D(1))


def test_empty_grid_guesses_nothing():
    assert sheet.guess(SheetGrid("空", [], [])) == (SheetGrid("空", [], []), [], 0, 0)


def test_gk_typo_and_default_rate_message():
    g = SheetGrid("Sheet1", [R(1, "名称", "单位", "未税单价"), R(2, "316L棒", "GK", "100")], [])
    grid, cols, di, _ = sheet.guess(g)
    items, issues = sheet.extract(grid, cols, di, "原材料")
    assert items[0].tax_low == D(113)
    assert any(i.kind == "typo" for i in issues)
    (derived,) = [i for i in issues if i.kind == "derived"]
    assert "1.13" in derived.message
