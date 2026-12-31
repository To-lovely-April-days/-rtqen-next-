"""做 PPT：每页内容的检查、挑模板、给模型的话（从老系统 PptPagesTests / PptDesignTests 翻过来的），和 make_ppt 整个流程。"""
from __future__ import annotations

import io
import json
import zipfile

import httpx

from app.tools import ppt
from tests.tools.conftest import rtqen, text_of


def test_good_pages_are_cleaned_up():
    pages, errors = ppt.validate([
        {"type": "cover", "title": "30L 加氢反应釜方案", "subtitle": "上海霍桐实验仪器有限公司", "extra": "不要"},
        {"type": "two", "title": "方案要点", "items": [{"title": "磁力密封", "text": "零泄漏"}, "316L 釜体"]},
        {"type": "KPI", "title": "主要参数", "numbers": [{"value": "10 MPa", "label": "设计压力"}, {"label": "没写数值的不要"}]},
        {"type": "table", "title": "配置对比", "rows": [["项目", "A", "B"], ["材质", "316L", "C276"]]},
        {"type": "end"},
    ])
    assert errors == [] and pages is not None and len(pages) == 5
    assert "extra" not in pages[0]
    assert pages[1]["type"] == "items" and pages[1]["items"][1]["title"] == "316L 釜体"      # two → items
    assert pages[2]["type"] == "num" and len(pages[2]["numbers"]) == 1                       # KPI → num
    assert len(pages[3]["rows"]) == 2


def test_bad_pages_say_what_to_fix():
    pages, errors = ppt.validate([
        {"type": "chart", "title": "销量"},
        {"type": "list", "title": "", "bullets": ["1", "2", "3", "4", "5", "6", "7", "8"]},
        {"type": "table", "title": "对比", "rows": [["只有表头"]]},
        {"type": "items", "title": "几栏"},
    ])
    assert pages is None
    assert any("第 1 页" in e and "不认识" in e for e in errors)
    assert any("第 2 页" in e and "title" in e for e in errors)
    assert any("第 2 页" in e and "拆成两页" in e for e in errors)
    assert any("第 3 页" in e and "至少两行" in e for e in errors)
    assert any("第 4 页" in e and "没有 items" in e for e in errors)
    assert len(ppt.validate({})[1]) == 1


def test_too_many_pages_refused():
    pages, errors = ppt.validate([{"type": "list", "title": f"第{i}页", "bullets": ["a"]} for i in range(31)])
    assert pages is None and any("最多 30 页" in e for e in errors)


def test_template_pick_order():
    a = ppt.Template("00000000-0000-0000-0000-00000000000a", "极简白", "简约", "file")
    b = ppt.Template("00000000-0000-0000-0000-00000000000b", "浅蓝企业", "商务", "file")
    c = ppt.Template("00000000-0000-0000-0000-00000000000c", "深蓝网络", "科技,深色", "file")
    everything = [a, b, c]
    assert ppt.pick_template(everything, "深蓝网络", None) is c
    assert ppt.pick_template(everything, "「深蓝」", None) is c          # 名字的一部分
    assert ppt.pick_template(everything, "深色", None) is c             # 风格标签
    assert ppt.pick_template(everything, a.id, None) is a
    assert ppt.pick_template(everything, None, a.id) is a               # 用户在输入框选的
    assert ppt.pick_template(everything, "没有这套", None) is b         # 都对不上：第一套商务
    assert ppt.pick_template([], None, None) is None


def test_built_in_templates_put_free_design_first(db):
    names = [t.name for t in ppt.templates(db)]
    assert names == ["自由设计", "RTQEN 靛蓝", "深海蓝", "石墨橙"]
    assert ppt.pick_template(ppt.templates(db), None, None).kind == "design"          # 没指定就用自由设计
    assert ppt.pick_template(ppt.templates(db), "深海蓝", None).theme == "navy"


def test_file_names_are_safe():
    assert ppt.safe_file_name("30L加氢釜方案.pptx", "方案") == "30L加氢釜方案.pptx"
    assert ppt.safe_file_name("a/b", "方案") == "ab.pptx"
    assert ppt.safe_file_name("  ../  ", "方案") == "方案.pptx"
    assert ppt.safe_file_name("x'y", "方案") == "xy.pptx"
    assert len(ppt.safe_file_name("长" * 100, "方案")) == 65


def test_template_report_for_model():
    text, checks = ppt.template_report({
        "slides": 9, "cleared": 12, "photos": True,
        "overflow": ["第 3 页正文：字太多，缩到 12 号还放不下"],
        "shrunk": ["第 2 页标题：从 40 号缩到 34 号"],
        "fallback": ["第 6 页：模板里没有「table」这种页，用了「list」页"]}, "深蓝网络", credit=True)
    assert "9 页" in checks and "1 处放不下" in checks and "模板原文都换掉了" in checks
    assert "拆开或删减" in text and "深蓝网络" in text and "署名" in text and "致谢页" in text
    ok, ok_checks = ppt.template_report({"slides": 5, "cleared": 0}, "极简白", credit=False)
    assert "没有字超出框" in ok_checks and "署名" not in ok


def test_palette_is_picked_by_name_and_defaults_to_navy():
    assert ppt.pick_palette(None).code == "navy"
    assert ppt.pick_palette("随便写的").code == "navy"
    assert ppt.pick_palette("靛蓝").code == "indigo"
    assert ppt.pick_palette("RTQEN 靛蓝").code == "indigo"
    assert ppt.pick_palette("石墨橙").code == "graphite"
    assert ppt.pick_palette("深海蓝").code == "navy"
    # 整份退回自带主题时要找得到对应的那一套
    assert all(p.theme in ("indigo", "navy", "graphite") for p in ppt.PALETTES)


def test_plan_is_used_only_when_it_has_one_line_per_page():
    assert ppt.parse_plan('好的：\n["左边大标题", "数字卡片"]\n', 2) == ["左边大标题", "数字卡片"]
    assert ppt.parse_plan('[{"layout":"时间线"}]', 1) == ["时间线"]
    assert ppt.parse_plan('["只有一条"]', 2) is None                  # 条数对不上
    assert ppt.parse_plan('["", "空的不算"]', 2) is None
    assert ppt.parse_plan("没有给出 JSON", 2) is None
    assert ppt.parse_plan("[不是合法的 JSON", 1) is None


def test_content_page_prompt_keeps_title_and_footer_for_the_system():
    page = {"type": "num", "title": "主要参数", "numbers": [{"value": "10 MPa", "label": "设计压力"}]}
    text = ppt.page_prompt(ppt.PALETTES[0], page, 3, 8, "数字卡片横排")
    assert "第 3 页，共 8 页" in text and "标题「主要参数」" in text and "你不要画" in text
    assert "y 从 150 到 640" in text and "10 MPa" in text and "版式：数字卡片横排" in text
    assert "#0F4C81" in text                                          # 配色写给模型了
    assert '"type"' not in text.split("这一页的内容")[1]                # type 不是要出现在页面上的字


def test_cover_is_drawn_whole_and_photo_pages_ask_for_a_slot():
    cover = {"type": "cover", "title": "30 L 加氢釜方案", "subtitle": "某公司"}
    text = ppt.page_prompt(ppt.PALETTES[1], cover, 1, 8, "左边大标题")
    assert "整页由你画" in text and "y 从 150 到 640" not in text
    img = {"type": "img", "title": "现场", "bullets": ["运行两年"], "image": "in/img1.png"}
    with_photo = ppt.page_prompt(ppt.PALETTES[0], img, 2, 8, "左边照片")
    assert 'id="photo"' in with_photo and "in/img1.png" not in with_photo            # 文件路径不给模型


def test_fix_prompt_carries_the_last_drawing_and_the_problems():
    text = ppt.fix_prompt("画这一页", "<svg>上次的</svg>", ["文字超出画布", "出现了给定文字里没有的数字：2023"])
    assert text.startswith("画这一页") and "<svg>上次的</svg>" in text and "- 文字超出画布" in text and "2023" in text
    assert "你上次画的是" not in ppt.fix_prompt("画这一页", None, ["这一页没有画出来"])


def test_problems_are_read_per_page_and_deck_level_ones_are_dropped():
    found = ppt.problems_of({"built": False, "problems": {"0": ["缺页"], "3": ["超宽", "重叠"], "5": []}})
    assert list(found) == [3] and len(found[3]) == 2
    assert ppt.problems_of({"built": True}) == {}


def test_design_report_says_which_pages_fell_back_to_the_fixed_layout():
    for_model, checks = ppt.design_report(8, [5], 2, "深海蓝")
    assert "第 5 页" in for_model and "8 页" in checks and "1 页用了固定版式" in checks and "2 页照检查结果改过" in checks
    clean, clean_checks = ppt.design_report(8, [], 0, "靛蓝")
    assert "固定版式" not in clean and len(clean_checks) == 3


def test_rules_and_example_are_the_old_wording():
    assert ppt.rules().startswith("你是幻灯片设计师") and "【内容规则，系统会逐字核对】" in ppt.rules()
    assert ppt.example().startswith('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720">') and ppt.example().endswith("</svg>")


# ── make_ppt 整个流程 ────────────────────────────────

def _pptx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ppt/presentation.xml", "<p/>")
    return buf.getvalue()


PAGES = [
    {"type": "cover", "title": "30L 加氢釜方案", "subtitle": "上海霍桐"},
    {"type": "num", "title": "主要参数", "numbers": [{"value": "10 MPa", "label": "设计压力"}, {"value": "250 ℃", "label": "设计温度"}]},
    {"type": "end", "title": "谢谢"},
]


class Deck:
    """假的沙箱 + office + 模型，按代码里用到的程序回话。"""

    def __init__(self, *, slides_ready: bool = True, bad_first: dict | None = None, design_fails: bool = False) -> None:
        self.codes: list[str] = []
        self.specs: list[dict] = []
        self.model_calls: list[dict] = []
        self.slides_ready = slides_ready
        self.bad_first = bad_first          # 第一次检查报的问题 {"2": [...]}
        self.design_fails = design_fails
        self.checked = 0

    def _run(self, body: dict) -> dict:
        import base64

        code = body["code"]
        self.codes.append(code)
        spec = next((json.loads(base64.b64decode(f["data"])) for f in body["inputs"] if f["name"] == "__spec.json"), None)
        out = {"stdout": "", "error": None, "images": [], "files": [], "skipped": [], "seconds": 0.2}
        deck = {"name": "deck.pptx", "size": 1, "data": base64.b64encode(_pptx()).decode()}
        if "htslides.ready()" in code:
            out["stdout" if self.slides_ready else "error"] = "ok" if self.slides_ready else "ModuleNotFoundError: htslides"
        elif "htslides.preview" in code:
            out["stdout"] = json.dumps({"svg": f"<svg>第{code.split('preview(spec, ')[1].split(',')[0]}页</svg>", "fallback": "false"})
        elif "htslides.run" in code:
            self.specs.append(spec)
            self.checked += 1
            final = "final=True" in code
            if self.design_fails:
                out["error"] = "RuntimeError: PPT Master 出错"
            elif self.bad_first and self.checked == 1 and not final:
                out["stdout"] = json.dumps({"built": False, "problems": self.bad_first}, ensure_ascii=False)
            else:
                out["stdout"] = json.dumps({"built": True, "fallback": []})
                out["files"] = [deck]
        elif "htdeck.build" in code:
            out["stdout"] = json.dumps({"slides": 3})
            out["files"] = [{**deck, "name": "x.pptx"}]
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "sandbox" and path == "/run":
            return httpx.Response(200, json=self._run(json.loads(request.content)))
        if host == "office" and path == "/check":
            return httpx.Response(200, json={"problems": [], "info": {"slides": 3}})
        if host == "office" and path == "/render":
            import base64
            return httpx.Response(200, json={"pages": [base64.b64encode(f"jpg{i}".encode()).decode() for i in (1, 2, 3)], "total": 3})
        if host == "model.internal":
            body = json.loads(request.content)
            self.model_calls.append(body)
            system = body["messages"][0]["content"]
            if system == ppt.PLAN_SYSTEM:
                return httpx.Response(200, json={"choices": [{"message": {"content": '["左边大标题", "数字卡片横排", "标题居中"]'}}]})
            return httpx.Response(200, json={"choices": [{"message": {"content": "<svg>模型画的</svg>"}}]})
        return httpx.Response(404)


def _ready(set_config) -> None:
    set_config("assistant.file.pptx", "on")
    set_config("model.chat.url", "http://model.internal/v1")


def test_free_design_draws_checks_and_delivers(run_tool, make_user, services_http, attachments, set_config):
    _ready(set_config)
    deck = Deck()
    services_http(deck)
    steps: list[str] = []
    r = run_tool(make_user(), "make_ppt", {"file_name": "30L加氢釜方案", "pages": PAGES},
                 progress=lambda done, total, message: steps.append(message))
    assert not r.is_error, text_of(r)
    # 每页一次画图，外加一次定版式；规则和配色都给了模型
    draws = [c for c in deck.model_calls if c["messages"][0]["content"] == ppt.rules()]
    assert len(draws) == 3 and all(c["max_tokens"] == ppt.PAGE_MAX_TOKENS for c in draws)
    assert any("版式：数字卡片横排" in c["messages"][1]["content"] for c in draws)
    assert deck.specs[-1]["design"]["primary"] == "#0F4C81" and deck.specs[-1]["deck"] == "30L加氢釜方案"
    assert [p["svg"] for p in deck.specs[-1]["pages"]] == ["<svg>模型画的</svg>"] * 3
    # 文件卡：每页的预览图、检查项
    made_file = attachments.made[0][0]
    assert made_file.name == "30L加氢釜方案.pptx" and len(attachments.pages) == 3
    card = rtqen(r)["cards"][0]
    assert card["kind"] == "file" and card["title"] == "30L加氢釜方案.pptx" and card["ok"] is True and card["replaces"] is None
    assert card["detail"] == "3 页 · 逐页设计 · 配色「深海蓝」"
    assert card["pages"] == [f"{made_file.url}/pages/{n}" for n in (1, 2, 3)]
    assert card["template"]["name"] == "自由设计" and card["checks"][:2] == ["3 页", "没有字超出框"]
    assert "已做好并检查通过：3 页，逐页设计，配色「深海蓝」" in text_of(r)
    assert rtqen(r)["step"]["result"] == "3 页 · 检查通过"
    # 做的过程：进度一句一句报；给界面的每页画面（这里不在聊天里，所以攒在结果里一起发）
    assert any("开始画，共 3 页" in s for s in steps) and any("画好 3/3 页" in s for s in steps)
    lives = [e["payload"] for e in rtqen(r)["events"] if e["kind"] == "ppt_live"]
    assert lives[0]["state"] == "start" and lives[0]["total"] == 3 and lives[0]["titles"] == ["30L 加氢釜方案", "主要参数", "谢谢"]
    assert {(e["page"], e["state"]) for e in lives if e["state"] == "drawn"} == {(1, "drawn"), (2, "drawn"), (3, "drawn")}
    assert all(e["svg"].startswith("<svg>") for e in lives if e["state"] == "drawn")
    assert lives[-1] == {"id": lives[0]["id"], "file": "30L加氢釜方案.pptx", "total": 3, "page": 0, "state": "exported", "svg": None, "titles": None}


def test_pages_with_problems_are_redrawn_from_the_check_report(run_tool, make_user, services_http, attachments, set_config):
    _ready(set_config)
    deck = Deck(bad_first={"2": ["第 2 页：文字超出画布"]})
    services_http(deck)
    r = run_tool(make_user(), "make_ppt", {"pages": PAGES})
    assert not r.is_error, text_of(r)
    fixes = [c for c in deck.model_calls if "检查程序报了这些必须改的问题" in c["messages"][1]["content"]]
    assert len(fixes) == 1 and "文字超出画布" in fixes[0]["messages"][1]["content"]
    assert "1 页照检查结果改过" in rtqen(r)["cards"][0]["checks"]
    assert attachments.made[0][0].name == "30L 加氢釜方案.pptx"          # 没给文件名：用第一页的标题


def test_free_design_falls_back_to_the_built_in_theme(run_tool, make_user, services_http, attachments, set_config):
    _ready(set_config)
    deck = Deck(design_fails=True)
    services_http(deck)
    r = run_tool(make_user(), "make_ppt", {"file_name": "方案", "colors": "靛蓝", "pages": PAGES})
    assert not r.is_error, text_of(r)
    assert any("htdeck.build" in c for c in deck.codes)
    card = rtqen(r)["cards"][0]
    assert card["detail"] == "3 页 · 模板「RTQEN 靛蓝」"
    assert "「自由设计」没做成" in text_of(r) and "改用了固定版式的自带主题「RTQEN 靛蓝」" in text_of(r)
    assert any(e["payload"]["state"] == "theme" for e in rtqen(r)["events"])


def test_redo_with_another_palette_reuses_the_earlier_pages(run_tool, make_user, services_http, attachments, set_config):
    _ready(set_config)
    user = make_user()
    services_http(Deck())
    first = rtqen(run_tool(user, "make_ppt", {"file_name": "方案", "template": "深海蓝", "pages": PAGES}))["cards"][0]
    assert first["detail"] == "3 页 · 模板「深海蓝」"
    deck = Deck()
    services_http(deck)
    r = run_tool(user, "make_ppt", {"redo": "方案", "template": "石墨橙"})
    assert not r.is_error, text_of(r)
    again = rtqen(r)["cards"][0]
    assert again["title"] == "方案.pptx" and again["detail"] == "3 页 · 模板「石墨橙」"
    assert again["replaces"] == first["draft"] and "第 2 版" in text_of(r)          # 同名的换掉上一份
    assert "找不到上一份 PPT" in text_of(run_tool(make_user(), "make_ppt", {"redo": "没做过的"}))


def test_ppt_needs_the_switch_and_valid_pages(run_tool, make_user, services_http, attachments, set_config):
    services_http(Deck())
    off = run_tool(make_user(), "make_ppt", {"pages": PAGES})
    assert off.is_error and "现在不能做 PPT 文件" in text_of(off)                    # 后台默认没开 PPT
    _ready(set_config)
    bad = run_tool(make_user(), "make_ppt", {"pages": [{"type": "list", "title": "要点"}]})
    assert bad.is_error and "每页内容有问题" in text_of(bad) and "没有 bullets" in text_of(bad)
    assert attachments.made == []


def test_sandbox_without_the_design_program_does_not_waste_the_model(run_tool, make_user, services_http, attachments, set_config):
    _ready(set_config)
    deck = Deck(slides_ready=False)
    services_http(deck)
    r = run_tool(make_user(), "make_ppt", {"file_name": "方案", "pages": PAGES})
    assert deck.model_calls == []                                                    # 没让模型白画
    assert not r.is_error and rtqen(r)["cards"][0]["detail"] == "3 页 · 模板「深海蓝」"
    assert "沙箱里还没有自由设计的程序" in text_of(r)
