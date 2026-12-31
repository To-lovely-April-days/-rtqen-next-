"""按文件名猜资料类型、客户、年份，重名时另存的名字（照搬老系统 DriveTests.cs 里的纯逻辑用例）。"""
from __future__ import annotations

import pytest

from app.modules.drive import guess

KNOWN = ["技术协议", "方案", "报价", "合同", "图纸", "手册", "资料", "标准规范"]


@pytest.mark.parametrize(("file", "cat"), [
    ("滨化250ml反应釜-技术协议.docx", "技术协议"),
    ("高陵蓝晓 100L高压釜技术方案.docx", "方案"),
    ("重庆斯泰克瑞登梅尔-报价单.xlsx", "报价"),
    ("LDPE 装置 PID.pdf", "图纸"),
    ("外形.dxf", "图纸"),
    ("培训照片说明.docx", "资料"),
])
def test_category_by_file_name(file, cat):
    assert guess.category(file, KNOWN) == cat


def test_category_not_in_vocab_is_not_guessed():
    assert guess.category("某某报价单.xlsx", ["资料", "技术协议"]) == "资料"


def test_category_falls_back_to_first_known_or_plain():
    assert guess.category("随便.txt", ["手册", "合同"]) == "手册"
    assert guess.category("随便.txt", []) == "资料"
    assert guess.category("装置 pid 图.pdf", KNOWN) == "图纸"      # 不分大小写


def test_customer_by_vocab_and_alias_longest_wins():
    terms = [("万华化学集团股份有限公司", "万华、万华化学"), ("中科科乐", None), ("中科", None)]
    assert guess.pick("万华化学-2L反应釜技术协议.docx", terms) == "万华化学集团股份有限公司"
    assert guess.pick("中科科乐-LDPE连续聚合装置.docx", terms) == "中科科乐"
    assert guess.pick("江苏新农化工-技术方案.docx", terms) is None


def test_pick_ignores_single_character_terms_and_splits_aliases():
    assert guess.pick("釜.docx", [("釜", None)]) is None
    assert guess.pick("BASF 报价.xlsx", [("巴斯夫", "basf; 巴斯夫中国")]) == "巴斯夫"


@pytest.mark.parametrize(("file", "year"), [
    ("2026.05.06 尼龙66合成装置.docx", 2026),
    ("反应釜 技术协议.docx", 2025),
    ("型号 2099 版.docx", 2025),
    ("编号120251234.docx", 2025),       # 长数字里截出来的不算
])
def test_year(file, year):
    assert guess.year(file, 2025) == year


def test_copy_name():
    assert guess.copy_name("协议.docx", ["协议.docx"]) == "协议 (2).docx"
    assert guess.copy_name("协议.docx", ["协议.docx", "协议 (2).docx"]) == "协议 (3).docx"
    assert guess.copy_name("协议.DOCX", ["协议.docx", "协议 (2).docx"]) == "协议 (3).DOCX"   # 不分大小写
    assert guess.copy_name("没扩展名", ["没扩展名"]) == "没扩展名 (2)"
