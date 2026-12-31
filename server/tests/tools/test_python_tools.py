"""运行代码（run_python）：沙箱怎么调、出错先自己改、做好的文件检查过才交、不让同一段代码跑了又跑。"""
from __future__ import annotations

import io
import json
import zipfile

import httpx

from app.tools import made
from tests.tools.conftest import rtqen, text_of


def _office_file(entry: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(entry, "<x/>")
    return buf.getvalue()


XLSX = _office_file("xl/workbook.xml")
STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


def _cards(result, kind):
    return [c for c in rtqen(result)["cards"] if c["kind"] == kind]


def test_calculation_runs_in_the_sandbox_and_shows_a_calc_card(run_tool, make_user, sandbox):
    user = make_user()
    sandbox.reply(stdout="壁厚 = 5.4 mm\n", seconds=1.26)
    r = run_tool(user, "run_python", {"code": "import math\nt = 16 * 300 / (2 * 137 - 16) + 1\nprint('壁厚 =', round(t, 1), 'mm')"})
    assert not r.is_error
    sent = sandbox.runs[0]
    assert sent["code"].startswith("import math") and sent["timeout"] == 30 and sent["inputs"] == []
    card = _cards(r, "calc")[0]
    assert card["stdout"] == "壁厚 = 5.4 mm\n" and card["error"] is None and card["attempts"] is None and card["seconds"] == 1.26
    assert "输出：\n壁厚 = 5.4 mm" in text_of(r)
    assert 5.4 in rtqen(r)["computed"]                     # 系统算出来的数：回答里引用时算有出处
    step = rtqen(r)["step"]
    assert step["label"] == "运行计算" and step["result"] == "1.3 秒" and step["detail"].startswith("t = 16 * 300")


def test_same_code_is_not_run_twice_in_one_answer(run_tool, make_user, sandbox):
    user = make_user()
    sandbox.reply(stdout="2\n")
    run_tool(user, "run_python", {"code": "print(1 + 1)"})
    again = run_tool(user, "run_python", {"code": "print( 1+1 )\n"})          # 只改了空白：算一样的
    assert len(sandbox.runs) == 1
    assert "一模一样" in text_of(again) and rtqen(again)["cards"] == [] and rtqen(again)["step"]["empty"]


def test_code_drawing_a_pid_by_hand_is_sent_back(run_tool, make_user, sandbox):
    r = run_tool(make_user(), "run_python", {"code": "import ezdxf\ndoc = ezdxf.new()\n# 管道仪表图\ndoc.saveas('out/pid.dxf')"})
    assert "show_block 的 pid" in text_of(r) and sandbox.runs == []


def test_sandbox_down_is_said_plainly(run_tool, make_user, sandbox):
    sandbox.down = True
    r = run_tool(make_user(), "run_python", {"code": "print(1)"})
    assert r.is_error and "计算环境现在连不上" in text_of(r) and rtqen(r)["step"]["result"] == "计算环境不可用"


def test_error_is_fixed_by_the_system_before_going_back_to_the_assistant(run_tool, make_user, sandbox, set_config):
    set_config("model.chat.url", "http://model.internal/v1")
    set_config("model.chat.name", "qwen")
    asked: list[dict] = []

    def model(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "model.internal" and request.url.path == "/v1/chat/completions"
        asked.append(json.loads(request.content))
        fix = "<<<<<<< 原\nws.cell(2, 'A').value = 1\n=======\nws['A2'].value = 1\n>>>>>>> 新"
        return httpx.Response(200, json={"choices": [{"message": {"content": fix}}]})

    sandbox.other = model
    sandbox.reply(error="TypeError: '<' not supported between instances of 'str' and 'int'", seconds=0.2)
    sandbox.reply(stdout="ok\n", seconds=0.3)
    code = "import openpyxl\nwb = openpyxl.Workbook(); ws = wb.active\nws.cell(2, 'A').value = 1\nprint('ok')"
    r = run_tool(make_user(), "run_python", {"code": code})
    assert len(sandbox.runs) == 2 and "ws['A2'].value = 1" in sandbox.runs[1]["code"]
    assert asked[0]["model"] == "qwen" and "TypeError" in asked[0]["messages"][1]["content"]
    card = _cards(r, "calc")[0]
    assert card["error"] is None and "ws['A2']" in card["code"]
    assert len(card["attempts"]) == 1 and "TypeError" in card["attempts"][0]["error"]      # 出错的那次点开能看
    assert "系统自动改了 1 次重跑" in text_of(r) and "- ws.cell(2, 'A').value = 1" in text_of(r)
    assert rtqen(r)["step"]["result"] == "0.3 秒 · 自动改好"


def test_timeout_is_not_auto_fixed_and_error_goes_back(run_tool, make_user, sandbox, set_config):
    set_config("model.chat.url", "http://model.internal/v1")
    sandbox.other = lambda request: (_ for _ in ()).throw(AssertionError("超时不该去问模型"))
    sandbox.reply(error="运行超过 30 秒，被停掉了")
    r = run_tool(make_user(), "run_python", {"code": "while True: pass"})
    assert "出错：\n运行超过 30 秒" in text_of(r) and "整段代码重新跑一遍" in text_of(r)
    assert rtqen(r)["step"]["result"] == "出错了" and len(sandbox.runs) == 1


def _office(problems=(), info=None, recalculated=None):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "office" and request.url.path == "/check"
        assert request.headers.get("content-length")
        body = {"problems": list(problems), "info": info or {}}
        if recalculated is not None:
            import base64
            body["recalculated"] = base64.b64encode(recalculated).decode()
        return httpx.Response(200, json=body)
    return handler


def test_made_file_is_checked_then_delivered_as_a_file_card(run_tool, make_user, sandbox, attachments):
    recalculated = _office_file("xl/workbook.xml") + b"  "          # 重算过的那一版：交的是它
    sandbox.other = _office(info={"sheets": 2, "formulas": 5}, recalculated=recalculated)
    sandbox.reply(stdout="合计 12,800 元\n", files={"30L加氢釜报价单.xlsx": XLSX})
    r = run_tool(make_user(), "run_python", {"code": "import openpyxl\nwb = openpyxl.Workbook()\nwb.save('out/30L加氢釜报价单.xlsx')\nprint('合计 12,800 元')"})
    assert not r.is_error
    made_file, data, mime = attachments.made[0]
    assert made_file.name == "30L加氢釜报价单.xlsx" and data == recalculated and "spreadsheetml" in mime
    card = _cards(r, "file")[0]
    assert card == {"kind": "file", "title": "30L加氢釜报价单.xlsx", "url": made_file.url, "ok": True, "replaces": None,
                    "detail": "2 个工作表 · 5 个公式 · 已检查：能打开，公式没有错误", "draft": card["draft"]}
    assert card["draft"].startswith("f")
    assert "已做好并检查通过" in text_of(r)
    step = rtqen(r)["step"]
    assert step["label"] == "做文件" and step["result"] == "1 个文件 · 检查通过" and step["detail"] == "生成 30L加氢釜报价单.xlsx"


def test_file_that_fails_the_check_is_not_delivered(run_tool, make_user, sandbox, attachments):
    sandbox.other = _office(problems=["Sheet1!D9 是 #REF!"])
    sandbox.reply(files={"报价单.xlsx": XLSX})
    r = run_tool(make_user(), "run_python", {"code": "wb.save('out/报价单.xlsx')"})
    assert r.is_error and attachments.made == [] and _cards(r, "file") == []
    assert "检查没过，没有交给用户" in text_of(r) and "Sheet1!D9 是 #REF!" in text_of(r) and "改到检查通过为止" in text_of(r)
    assert rtqen(r)["step"]["result"] == "检查没过"


def test_broken_file_never_reaches_the_office_check(run_tool, make_user, sandbox, attachments):
    sandbox.other = lambda request: (_ for _ in ()).throw(AssertionError("文件本身是坏的，不该送去检查"))
    sandbox.reply(files={"报价单.xlsx": b"not a zip"})
    r = run_tool(make_user(), "run_python", {"code": "open('out/报价单.xlsx', 'w').write('x')"})
    assert "不是合法的 Excel 文件" in text_of(r) and attachments.made == []


def test_office_check_down_still_delivers_after_the_basic_check(run_tool, make_user, sandbox, attachments):
    sandbox.other = lambda request: httpx.Response(502)
    sandbox.reply(files={"a.xlsx": XLSX})
    r = run_tool(make_user(), "run_python", {"code": "wb.save('out/a.xlsx')"})
    assert _cards(r, "file")[0]["detail"] == "检查服务没连上，只确认了文件能打开"


def test_file_kinds_that_are_switched_off_are_not_delivered(run_tool, make_user, sandbox, attachments, set_config):
    sandbox.reply(files={"方案.pptx": _office_file("ppt/presentation.xml")})
    r = run_tool(make_user(), "run_python", {"code": "prs.save('out/方案.pptx')"})
    assert "PPT 文件现在不能做" in text_of(r) and attachments.made == []
    set_config("assistant.file.xlsx", "off")
    sandbox.reply(files={"a.csv": b"a,b\n1,2\n"})                     # csv 跟着 Excel 的开关
    r = run_tool(make_user(), "run_python", {"code": "open('out/a.csv', 'w').write('a,b')"})
    assert "CSV 文件现在不能做" in text_of(r) and attachments.made == []


def test_three_d_model_is_delivered_without_the_office_check(run_tool, make_user, sandbox, attachments):
    sandbox.other = lambda request: (_ for _ in ()).throw(AssertionError("三维模型不过 office 检查"))
    sandbox.reply(stdout="零件 4 个，没有悬空的\n", files={"2L桌面反应釜.step": STEP}, skipped=["草稿.bin（只收 xlsx、docx、pptx、pdf、csv）"])
    r = run_tool(make_user(), "run_python", {"code": "import htcad\nprint(htcad.build('2L桌面反应釜', parts))"})
    card = _cards(r, "file")[0]
    assert card["title"] == "2L桌面反应釜.step" and card["url"].startswith("/api/chat/made-files/")     # 界面靠这个地址开三维预览
    assert card["detail"] == "可以在右边转着看；下载后 SolidWorks、FreeCAD 等三维软件能打开"
    assert "没收下的文件：草稿.bin" in text_of(r)


def test_revised_file_replaces_the_earlier_card(run_tool, make_user, sandbox, attachments):
    user = make_user()
    sandbox.other = _office(info={"sheets": 1})
    sandbox.reply(files={"报价单.xlsx": XLSX})
    first = _cards(run_tool(user, "run_python", {"code": "wb.save('out/报价单.xlsx')  # 第一版"}), "file")[0]
    sandbox.reply(files={"报价单.xlsx": XLSX})
    r = run_tool(user, "run_python", {"code": "ws['A1'] = '含税'\nwb.save('out/报价单.xlsx')  # 改过的"})
    second = _cards(r, "file")[0]
    assert second["replaces"] == first["draft"] and "已经换掉上一版" in text_of(r)


def test_attachment_wanted_as_input_is_put_into_the_sandbox(run_tool, make_user, sandbox, attachments):
    attachments.add("客户询价单.xlsx", XLSX)
    attachments.add("现场照片.png", b"\x89PNG")           # 只有一个附件时，名字写错也当成是它（老规矩）；所以放两个
    user = make_user()
    sandbox.reply(stdout="3 行\n")
    run_tool(user, "run_python", {"code": "import openpyxl\nprint(openpyxl.load_workbook('in/客户询价单.xlsx').active.max_row, '行')", "inputs": ["询价单"]})
    sent = sandbox.runs[0]["inputs"]
    assert [f["name"] for f in sent] == ["客户询价单.xlsx"]
    missing = run_tool(user, "run_python", {"code": "print(open('in/x').read())", "inputs": ["没有这个", "也没有这个"]})
    assert "本对话里没有叫「没有这个」的附件" in text_of(missing) and len(sandbox.runs) == 1


def test_code_that_keeps_failing_is_stopped_after_the_backstop(run_tool, make_user, sandbox):
    user = make_user()
    base = "import htcad\nD = 160\nL = 130\nshell = htcad.shell(D, L, 5)\nhead = htcad.head(D, 'ellip')\nprint(htcad.build('釜', {'筒体': shell, '封头': head, 'n': %d}))"
    last = None
    for i in range(made.MAX_RUNS):
        sandbox.reply(error=f"ValueError: 悬空的零件 {i}")
        last = run_tool(user, "run_python", {"code": base % i})
    assert len(sandbox.runs) == made.MAX_RUNS and "不能再运行了" in text_of(last)
    stopped = run_tool(user, "run_python", {"code": base % 99})
    assert len(sandbox.runs) == made.MAX_RUNS                      # 没有再跑
    assert f"已经改着运行了 {made.MAX_RUNS} 次都没做成" in text_of(stopped) and rtqen(stopped)["step"]["empty"]


def test_customers_do_not_get_run_python(run_tool, make_user, sandbox):
    r = run_tool(make_user(role="customer", kind="Customer"), "run_python", {"code": "print(1)"})
    assert r.is_error and "没有开启" in text_of(r) and sandbox.runs == []
