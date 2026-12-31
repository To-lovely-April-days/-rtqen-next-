"""故障案例的纯逻辑。照老系统 Batch3Tests.cs 里 CaseRendererTests、SensitiveScannerTests 翻的。"""
from __future__ import annotations

from app.modules.cases import rules

CUSTOMERS = ["华东理工", "南方药业"]


def test_render_has_every_field():
    text = rules.render("FC-2025-0001", "CJF-5L", "E-17", "搅拌电机过载停机", "磁力耦合卡滞", "1. 泄压\n2. 清洗",
                        "轴承一套", "已解决", {"现场温度": "-10℃"})
    assert "【故障案例 FC-2025-0001】" in text
    assert "设备型号：CJF-5L" in text
    assert "报警代码：E-17" in text
    assert "故障现象：搅拌电机过载停机" in text
    assert "处理结果：已解决" in text
    assert "现场温度：-10℃" in text


def test_render_is_pure_and_skips_empty_optional_fields():
    def r() -> str:
        return rules.render("FC-1", "M", None, "P", "C", "S", None, "R")

    assert r() == r()
    assert "报警代码" not in r()      # 可选的栏没填就不写标签
    assert "所用备件" not in r()
    assert r() == "【故障案例 FC-1】设备型号：M\n故障现象：P\n原因判断：C\n处理步骤：S\n处理结果：R"


def test_render_extra_sorted_and_blank_values_skipped():
    text = rules.render("FC-1", "M", " ", " P ", "C", "S", "备件", "R", {"b栏": "2", "a栏": "1", "c栏": "  "})
    assert text.endswith("处理结果：R\na栏：1\nb栏：2")
    assert "故障现象：P\n" in text


def test_scan_finds_all_four_kinds_without_duplicates():
    hits = rules.scan({
        "现象": "华东理工现场，联系张工 13812345678，邮箱 z@ht.com，参考 P-2025-0186",
        "步骤": "拨 021-55556666 报备；华东理工确认",
    }, CUSTOMERS, r"P-\d{4}-\d+")
    assert any(h.kind == "客户名称" and h.field == "现象" for h in hits)
    assert any(h.kind == "客户名称" and h.field == "步骤" for h in hits)
    assert any(h.kind == "电话" and h.match == "13812345678" for h in hits)
    assert any(h.kind == "电话" and h.match == "021-55556666" for h in hits)
    assert any(h.kind == "邮箱" for h in hits)
    assert any(h.kind == "项目编号" and h.match == "P-2025-0186" for h in hits)
    assert len(hits) == len(set(hits))


def test_scan_same_hit_counted_once_per_field():
    hits = rules.scan({"现象": "华东理工、华东理工，13812345678 和 13812345678"}, CUSTOMERS, None)
    assert [(h.kind, h.match) for h in hits] == [("客户名称", "华东理工"), ("电话", "13812345678")]


def test_scan_clean_text_has_no_hits():
    hits = rules.scan({"现象": "搅拌电机过载停机，复位后再次跳停，力矩 38 N·m 复装"}, CUSTOMERS, r"P-\d{4}-\d+")
    assert hits == []


def test_scan_bad_project_pattern_does_not_stop_the_rest():
    hits = rules.scan({"x": "电话 13800001111"}, CUSTOMERS, "((")
    assert len(hits) == 1
    assert hits[0].kind == "电话"


def test_scan_skips_blank_fields_and_one_char_names():
    assert rules.scan({"a": None, "b": "  "}, CUSTOMERS, None) == []
    assert rules.scan({"a": "王工来过"}, ["王"], None) == []
    # 长号码里的一段不当成手机号
    assert rules.scan({"a": "序列号 913812345678901"}, [], None) == []
