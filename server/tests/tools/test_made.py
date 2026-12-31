"""做文件、跑代码的规矩（从老系统 MadeFileTests / RedoTests / CodeFixTests 翻过来的）。"""
from __future__ import annotations

import io
import zipfile

import pytest

from app.tools import made


def _zip(entry: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(entry, "<x/>")
    return buf.getvalue()


@pytest.mark.parametrize("name,kind", [("报价单.xlsx", "xlsx"), ("out/修订.DOCX", "docx"), ("a.csv", "csv"), ("a.txt", None)])
def test_kind_from_name(name, kind):
    assert made.kind_of(name) == kind


def test_basic_check_catches_wrong_files():
    assert made.basic_problems(_zip("xl/workbook.xml"), "xlsx") == []
    assert made.basic_problems(_zip("word/document.xml"), "xlsx")
    assert made.basic_problems(b"hello", "docx")
    assert made.basic_problems(b"%PDF-1.4 ...", "pdf") == []
    assert made.basic_problems(b"PK", "pdf")
    assert made.basic_problems(b"", "csv")


def test_detail_reads_like_the_card():
    assert made.detail("xlsx", {"sheets": 3, "formulas": 42, "errors": 0}, True) == "3 个工作表 · 42 个公式 · 已检查：能打开，公式没有错误"
    assert made.detail("docx", {"revisions": 7, "comments": 4, "pages": 2}, True) == "修订 7 处 · 批注 4 条 · 2 页 · 已检查：能打开"
    assert made.detail("pdf", None, False) == "检查服务没连上，只确认了文件能打开"


def test_hand_drawn_pid_code_is_sent_back_to_the_card():
    # 出过问题的那种：ezdxf 自己画 P&ID
    pid = "import ezdxf\ndoc = ezdxf.new()\nmsp = doc.modelspace()\nmsp.add_text('HT-PID-NG-001')\ndoc.saveas('out/管道仪表图.dxf')"
    assert "show_block 的 pid" in made.hand_drawn_diagram(pid)
    assert made.hand_drawn_diagram("import ezdxf\n# 工艺流程图\ndoc = ezdxf.new()") is not None
    # 设备外形图照常跑：走 htcad 的、不是流程图的都放过
    assert made.hand_drawn_diagram("import htcad\nr = htcad.vessel('30L加氢釜', D=300, L=420)  # 不是 PID") is None
    assert made.hand_drawn_diagram("import ezdxf\ndoc = ezdxf.new()\nmsp.add_text('法兰')") is None
    assert made.hand_drawn_diagram("import matplotlib.pyplot as plt\n# 流程图里的温度曲线") is None
    assert made.hand_drawn_diagram("import ezdxf\nrapid = 1") is None


def test_failed_check_keeps_fixing_until_the_backstop():
    # 检查没过：让它改到通过为止，不倒数还剩几次；到了兜底的次数才不让再做
    assert "改到检查通过为止" in made.for_model_after_fail("a.xlsx", ["D9 #REF!"], 1)
    assert "还能再试" not in made.for_model_after_fail("a.xlsx", ["D9 #REF!"], 1)
    assert "不要再做这个文件" not in made.for_model_after_fail("a.xlsx", ["D9 #REF!"], 3)
    last = made.for_model_after_fail("a.xlsx", ["D9 #REF!"], made.MAX_ATTEMPTS)
    assert "不要再做这个文件" in last and "D9 #REF!" in last


def test_file_skills_follow_switches():
    assert made.skill_kind("excel-files") == "xlsx"
    assert made.skill_kind("pdf-files") == "pdf"
    assert made.skill_kind("material-selection") is None
    assert made.switch_of("csv") == "xlsx"


def test_cad_files_are_recognised_and_checked():
    assert made.kind_of("30L加氢釜外形图.dxf") == "dxf"
    assert made.kind_of("model.STP") == "step"
    assert made.is_cad("step") and not made.is_cad("xlsx")
    assert made.basic_problems(b"  0\nSECTION\n  2\nHEADER\n  0\nENDSEC\n  0\nEOF\n", "dxf") == []
    assert made.basic_problems(b"  0\nSECTION\n", "dxf")
    assert made.basic_problems(b"ISO-10303-21;\nHEADER;\nENDSEC;", "step") == []
    assert made.basic_problems(b"hello", "step")
    assert "CAD" in made.detail("dxf", None, False)


def test_layout_issues_are_fixed_first_but_not_on_the_last_try():
    assert made.layout_issues({"layout": ["B3 字比格子宽", "", 5]}) == ["B3 字比格子宽"]
    assert made.layout_issues(None) == [] and made.layout_issues({"sheets": 1}) == []
    assert made.fix_layout_first(0) and made.fix_layout_first(made.MAX_ATTEMPTS - 2)
    assert not made.fix_layout_first(made.MAX_ATTEMPTS - 1)


# ── 不原地打转 ───────────────────────────────────────

MODEL = """
import cadquery as cq, htcad
from htcad import place
D, L = 160, 130
parts = {
    '筒体': htcad.shell(D, L, 5),
    '下封头': htcad.head(D, 'ellip', up=False, t=5),
    '平盖': place(htcad.head(D + 60, 'flat', t=16), z=L),
    '搅拌电机': place(htcad.motor(60), z=L + 16),
}
print(htcad.build('2L桌面反应釜', parts))
"""


def test_same_code_with_a_few_lines_changed_is_the_same_job():
    revised = MODEL.replace("htcad.motor(60)", "htcad.motor(70)").replace("parts))", "parts, force=True))")
    assert made.same_job(made.code_lines(MODEL), made.code_lines(revised))


def test_different_code_is_not_the_same_job():
    calc = """
import math
Q = 3.5
d = 0.05
v = Q / 3600 / (math.pi * d ** 2 / 4)
print('流速', round(v, 2), 'm/s')
Re = 1000 * v * d / 0.001
print('Re', round(Re))
"""
    assert not made.same_job(made.code_lines(MODEL), made.code_lines(calc))
    # 太短的不比：两行的小计算改个数不算重跑
    assert not made.same_job(made.code_lines("x = 12345\nprint(x * 2 + 100)"), made.code_lines("x = 12346\nprint(x * 2 + 100)"))


def test_whitespace_only_changes_are_identical_code():
    assert made.squash("a = 1\n\nprint( a )\n") == made.squash("a=1\nprint(a)")
    assert made.squash("a = 1") != made.squash("a = 2")


def test_knows_which_code_is_meant_to_make_a_file():
    assert made.writes_file(MODEL)
    assert made.writes_file("wb.save('out/报价单.xlsx')")
    assert not made.writes_file("print(1 + 1)")


def test_same_named_file_made_twice_keeps_only_the_later_one():
    # 用户：「让做一个 ppt 但是它做了两遍，不同的页数的」——第二份要换掉第一份，回答里只留一张文件卡
    seen: dict[str, dict] = {}

    def make(name: str, draft: str) -> str | None:
        replaces, version = made.new_version(seen, name)
        seen[name.lower()] = {"count": version, "draft": draft}
        return replaces

    assert make("加氢釜方案.pptx", "f1") is None
    assert make("加氢釜方案.pptx", "f2") == "f1"          # 界面按这个编号把第一份的卡收掉
    assert seen["加氢釜方案.pptx"]["count"] == 2
    assert make("加氢釜方案.PPTX", "f3") == "f2"          # 再改一版：换掉的是第二份，不是第一份
    assert seen["加氢釜方案.pptx"]["count"] == 3
    # 名字不一样的是两份文件，谁也不换掉谁
    assert make("方案（客户版）.pptx", "f4") is None and make("方案（内部版）.pptx", "f5") is None


# ── 跑出错先自己改 ───────────────────────────────────

CODE = """import openpyxl
wb = openpyxl.Workbook(); ws = wb.active
for c in 'ABC': ws.cell(2, c).value = 1
wb.save('out/a.xlsx')"""


def test_fix_is_applied_to_the_original_code():
    reply = "改一处：\n<<<<<<< 原\nfor c in 'ABC': ws.cell(2, c).value = 1\n=======\nfor c in 'ABC': ws[f'{c}2'].value = 1\n>>>>>>> 新\n"
    fixed = made.apply_fix(CODE, reply)
    assert fixed is not None
    assert "ws[f'{c}2']" in fixed and "wb.save('out/a.xlsx')" in fixed and "ws.cell(2, c)" not in fixed


def test_several_fixes_are_all_applied():
    reply = ("<<<<<<< 原\nimport openpyxl\n=======\nimport openpyxl, os\n>>>>>>> 新\n"
             "<<<<<<< 原\nwb.save('out/a.xlsx')\n=======\nos.makedirs('out', exist_ok=True)\nwb.save('out/a.xlsx')\n>>>>>>> 新")
    fixed = made.apply_fix(CODE, reply)
    assert fixed.startswith("import openpyxl, os") and "os.makedirs" in fixed


def test_whole_new_code_is_accepted_too():
    assert made.apply_fix(CODE, "```python\nprint(1)\n```") == "print(1)"


@pytest.mark.parametrize("reply", ["改不了", "", "<<<<<<< 原\nws.cell(9, 9)\n=======\nws['A1']\n>>>>>>> 新"])   # 最后一个：原样那几行代码里没有
def test_fix_that_does_not_fit_changes_nothing(reply):
    assert made.apply_fix(CODE, reply) is None


def test_fix_that_changes_nothing_is_no_fix():
    assert made.apply_fix(CODE, "```python\n" + CODE + "\n```") is None


@pytest.mark.parametrize("error,worth", [("TypeError: '<' not supported", True), ("运行超过 30 秒，被停掉了", False), (None, False), ("", False)])
def test_which_errors_are_worth_fixing(error, worth):
    assert made.worth_fixing(error) is worth


def test_assistant_is_told_which_lines_changed():
    assert made.fix_diff("a = 1\nb = a + '1'\nprint(b)", "a = 1\nb = a + 1\nprint(b)") == "- b = a + '1'\n+ b = a + 1"
