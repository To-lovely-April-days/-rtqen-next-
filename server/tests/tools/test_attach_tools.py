"""看附件、两份文件逐条对照、整份翻译。附件那一块用假的（照约定的四个函数）。"""
from __future__ import annotations

import io
import json
import zipfile

import docx
import httpx

from app.tools import doccompare, files, translation
from tests.tools.conftest import FakeAttachment, rtqen, text_of

SPEC = """【第 1 页】
项目概况：50L 加氢反应釜一台，用于苯加氢中试。

【第 2 页】
3.1 设计压力不低于 10 MPa，设计温度 250℃。
3.2 釜体材质采用哈氏合金 C276。

【第 3 页】
5.1 防爆等级 Ex d IIB T4，电机防护等级 IP55。
"""


def test_pieces_follow_page_marks_and_ranking_prefers_matching_text():
    att = FakeAttachment("a1", "技术要求.docx", "", 10)
    pieces = files.pieces_of(att, SPEC)
    assert [p.page for p in pieces] == [1, 2, 3]
    assert "【第" not in "".join(p.text for p in pieces)
    picked = files.pick_pieces(pieces, "防爆等级是多少", 2)
    assert picked[0].page == 3
    # 问得很笼统谁都打不出分：取文件开头
    assert files.pick_pieces(pieces, "这份文件讲了什么", 1)[0].page == 1
    assert [p.page for p in files.pieces_of(att, "第一页\f第二页")] == [1, 2]
    assert [p.page for p in files.pieces_of(att, "不分页的一段")] == [None]


def test_read_attachments_returns_numbered_pieces(run_tool, make_user, attachments, set_config):
    attachments.add("技术要求.docx", text=SPEC)
    attachments.add("现场照片.png", b"\x89PNG", mime="image/png")
    attachments.add("扫描件.pdf", text=None)                                   # 还没读出文字的：不拦着别的附件
    r = run_tool(make_user(), "read_attachments", {"query": "釜体用什么材质"})
    assert not r.is_error, text_of(r)
    assert "[1] 附件《技术要求.docx》 第2页" in text_of(r) and "哈氏合金 C276" in text_of(r)
    src = rtqen(r)["sources"][0]
    assert src["kind"] == "attachment" and src["title"] == "技术要求.docx（本对话上传）" and src["pageNo"] == 2 and src["classification"] == "Internal"
    assert "没读出文字的附件：《扫描件.pdf》「扫描件.pdf」还没读出文字" in text_of(r)
    assert "图片附件（现在看不了图里的内容，在回答里照实说）：《现场照片.png》" in text_of(r)       # 看图没开：不让模型去找没有的工具
    set_config("vision.enabled", "true")
    r = run_tool(make_user(), "read_attachments", {"query": "釜体用什么材质"})
    assert "图片附件（要看图里的内容用 view_image）：《现场照片.png》" in text_of(r)


def test_read_attachments_without_any_file(run_tool, make_user, attachments):
    r = run_tool(make_user(), "read_attachments", {"query": "材质"})
    assert "这条对话里没有上传文件" in text_of(r) and rtqen(r)["step"]["empty"]


def test_pairs_requirement_clauses_with_the_closest_passage():
    a = doccompare.split_clauses([("3.1 设计压力不低于 2.5 MPa。\n3.4 釜体材质采用哈氏合金 C276。\n5.1 防爆等级 Ex d IIB T4。", "第 2 页")])
    b = doccompare.split_clauses([("釜体材质为 316L 不锈钢。", "第 7 页"), ("设计压力 3.0 MPa，设计温度 320℃。", "第 6 页")], 400)
    pairs = doccompare.match(a, b)
    assert len(pairs) == 3
    assert "设计压力 3.0" in pairs[0].b.text and "316L" in pairs[1].b.text and pairs[2].b is None
    assert "2.5 MPa" in a[0].text                                             # 句中的小数点不当成条款号切开


def test_compare_documents_pairs_two_attachments(run_tool, make_user, attachments):
    attachments.add("客户技术要求.docx", text="3.1 设计压力不低于 2.5 MPa。\n3.4 釜体材质采用哈氏合金 C276。\n5.1 防爆等级 Ex d IIB T4。")
    attachments.add("我方技术方案.docx", text="【第 6 页】\n设计压力 3.0 MPa，设计温度 320℃。\n\n【第 7 页】\n釜体材质为 316L 不锈钢。")
    r = run_tool(make_user(), "compare_documents", {"a": "客户技术要求", "b": "我方技术方案"})
    assert not r.is_error, text_of(r)
    text = text_of(r)
    assert text.startswith("「客户技术要求.docx（本对话上传）」共 3 条，这次是第 1–3 条。")
    assert "A1 [1] 3.1 设计压力不低于 2.5 MPa。" in text and "↔ [2]（第 6 页） 设计压力 3.0 MPa" in text
    assert "↔ [4]（第 7 页） 釜体材质为 316L 不锈钢。" in text
    assert "A3 [5] 5.1 防爆等级 Ex d IIB T4。\n   ↔ 对照文件里没找到对应内容" in text
    assert rtqen(r)["step"]["result"] == "3 条" and len(rtqen(r)["sources"]) == 5
    missing = run_tool(make_user(), "compare_documents", {"a": "客户技术要求", "b": "D9"})
    assert "找不到「D9」" in text_of(missing)


def test_compare_documents_reads_a_library_document_within_permission(run_tool, make_user, attachments, kb):
    ds = kb.ensure_dataset("public", "公开库")
    kb.add_text(ds, "30L加氢釜技术方案.docx", "设计压力 3.0 MPa，设计温度 320℃。\n\n釜体材质为 316L 不锈钢。", {})
    attachments.add("客户技术要求.docx", text="3.1 设计压力不低于 2.5 MPa。\n3.4 釜体材质采用哈氏合金 C276。")
    user = make_user(permissions=["qa.internal"])
    found = run_tool(user, "search_knowledge", {"query": "设计压力"})
    assert "D1" in text_of(found)
    r = run_tool(user, "compare_documents", {"a": "客户技术要求.docx", "b": "D1"})
    assert not r.is_error, text_of(r)
    assert "「30L加氢釜技术方案.docx」里最对应的那段" in text_of(r) and "设计压力 3.0 MPa" in text_of(r)
    # 别的对话里没有这个代号；没有查资料权限的人也读不到
    other = run_tool(make_user(permissions=["qa.internal"]), "compare_documents", {"a": "客户技术要求.docx", "b": "D1"}, session="s-other")
    assert "找不到「D1」" in text_of(other)


# ── 整份翻译 ─────────────────────────────────────────

def test_paragraphs_are_batched_and_long_ones_split_at_sentences():
    assert translation.split_paragraphs("一\r\n\n 二 \n") == ["一", "二"]
    batches = translation.batch(["a" * 150, "b" * 150, "c" * 100], 300)
    assert [len(b) for b in batches] == [2, 1]
    long = "这是第一句话。" * 40                                              # 280 字
    parts = translation.batch([long], 200)
    assert all(len(p) <= 200 for b in parts for p in b) and "".join(p for b in parts for p in b) == long
    assert parts[0][0].endswith("。")                                          # 在句号处断，不拦腰截


def test_prompt_carries_the_sentinel_rule_and_the_terms():
    terms = [translation.Term("磁力密封", "magnetic seal"), translation.Term("加氢釜", "hydrogenation reactor")]
    hit = translation.match_terms("本加氢釜采用磁力密封。", "zh2en", terms)
    assert [t.zh for t in hit] == ["磁力密封", "加氢釜"]
    assert translation.match_terms("The Magnetic Seal is used.", "en2zh", terms)[0].en == "magnetic seal"      # 英文不分大小写
    prompt = translation.system_prompt("zh2en", hit)
    assert "逐段翻译为英文" in prompt and f"用单独一行 {translation.SENTINEL} 分隔" in prompt and "输出段数必须与输入段数完全一致" in prompt
    assert "[术语对照]\n磁力密封 => magnetic seal\n加氢釜 => hydrogenation reactor" in prompt
    assert "术语对照" not in translation.system_prompt("en2zh", [])


def test_batch_with_the_wrong_number_of_segments_is_not_force_aligned():
    good = translation.translate_batch(lambda s, u: f"one\n{translation.SENTINEL}\ntwo", ["一", "二"], "zh2en", [])
    assert good == ["one", "two"]
    bad = translation.translate_batch(lambda s, u: "one and two together", ["一", "二"], "zh2en", [])
    assert bad == ["one and two together"]                                    # 段数对不上：整批当一段，回填时这一批保留原文


def _docx() -> bytes:
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "上海霍桐实验仪器有限公司"
    p = d.add_paragraph()
    p.add_run("设计压力").bold = True
    p.add_run(" 10 MPa，")
    p.add_run("设计温度 250℃。")
    d.add_paragraph("")                                                       # 空段不翻
    t = d.add_table(rows=1, cols=2)
    t.cell(0, 0).text = "釜体材质"
    t.cell(0, 1).text = "哈氏合金 C276"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _fake_translator(calls: list[dict]):
    words = {"设计压力 10 MPa，设计温度 250℃。": "Design pressure 10 MPa, design temperature 250 °C.", "釜体材质": "Vessel material",
             "哈氏合金 C276": "Hastelloy C276", "上海霍桐实验仪器有限公司": "Shanghai Huotong Laboratory Instruments Co., Ltd."}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        parts = [p.strip() for p in body["messages"][1]["content"].split(translation.SENTINEL)]
        out = f"\n{translation.SENTINEL}\n".join(words[p] for p in parts)
        return httpx.Response(200, json={"choices": [{"message": {"content": out}}]})

    return handler


def test_docx_is_translated_in_place_keeping_layout():
    calls: list[list[str]] = []

    def translate(batch):
        calls.append(batch)
        return [f"EN<{s}>" for s in batch]

    r = translation.translate_docx(_docx(), translate, 3000)
    assert r.paragraphs == 4 and r.translated == 4 and r.unfillable == []
    out = docx.Document(io.BytesIO(r.output))
    first = out.paragraphs[0]
    assert first.text == "EN<设计压力 10 MPa，设计温度 250℃。>"
    assert first.runs[0].bold is True and [run.text for run in first.runs[1:]] == ["", ""]      # 译文放进第一个 run，格式跟它
    assert out.tables[0].cell(0, 1).text == "EN<哈氏合金 C276>"
    assert out.sections[0].header.paragraphs[0].text == "EN<上海霍桐实验仪器有限公司>"
    assert "设计压力" in r.sample


def test_docx_batches_that_come_back_wrong_keep_the_original_text():
    r = translation.translate_docx(_docx(), lambda batch: ["只回了一段"], 3000)
    assert r.translated == 0 and r.unfillable == ["段落 × 4：译出段数与原文不对应，保留原文"]
    assert docx.Document(io.BytesIO(r.output)).tables[0].cell(0, 0).text == "釜体材质"
    try:
        translation.translate_docx(b"not a docx", lambda b: b, 3000)
        raise AssertionError("坏文件应该报错")
    except translation.BadDocx:
        pass


def test_translate_file_delivers_the_translated_docx(run_tool, make_user, attachments, services_http, set_config, audit_rows):
    set_config("model.chat.url", "http://model.internal/v1")
    calls: list[dict] = []
    services_http(_fake_translator(calls))
    attachments.add("30L加氢釜技术协议.docx", _docx())
    steps: list[str] = []
    r = run_tool(make_user(), "translate_file", {"file": "技术协议", "direction": "zh2en"}, progress=lambda d, t, m: steps.append(m))
    assert not r.is_error, text_of(r)
    assert "逐段翻译为英文" in calls[0]["messages"][0]["content"]
    made_file, data, mime = attachments.made[0]
    assert made_file.name == "30L加氢釜技术协议.en.docx" and "wordprocessingml" in mime
    out = docx.Document(io.BytesIO(data))
    assert out.paragraphs[0].text == "Design pressure 10 MPa, design temperature 250 °C." and out.tables[0].cell(0, 1).text == "Hastelloy C276"
    card = rtqen(r)["cards"][0]
    assert card == {"kind": "file", "title": "30L加氢釜技术协议.en.docx", "url": made_file.url, "detail": "保留原版式 · 4 段，译出 4 段"}
    assert text_of(r).startswith("已译好《30L加氢釜技术协议.en.docx》（保留原版式 · 4 段，译出 4 段），用户可以在卡片上下载。")
    assert any("正在翻译" in s for s in steps)
    assert audit_rows("translate.file")[-1].detail["translated"] == 4


def test_translate_file_only_takes_docx_and_reports_a_dead_model(run_tool, make_user, attachments, services_http, set_config):
    attachments.add("报价单.xlsx", b"PK")
    attachments.add("技术协议.docx", _docx())
    user = make_user()
    assert "只支持 Word（.docx）" in text_of(run_tool(user, "translate_file", {"file": "报价单.xlsx", "direction": "en2zh"}))
    set_config("model.chat.url", "http://model.internal/v1")
    services_http(lambda request: httpx.Response(503))
    r = run_tool(user, "translate_file", {"file": "技术协议.docx", "direction": "zh2en"})
    assert r.is_error and "翻译模型服务暂时不可用" in text_of(r) and attachments.made == []


def test_unfillable_parts_are_listed(run_tool, make_user, attachments, services_http, set_config):
    # 文件里带域代码和批注：照实列出没翻的
    src = zipfile.ZipFile(io.BytesIO(_docx()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for item in src.infolist():
            body = src.read(item.filename)
            if item.filename == "word/document.xml":
                body = body.replace(b"</w:body>", b'<w:p><w:fldSimple w:instr="PAGE"/></w:p></w:body>')
            z.writestr(item, body)
        z.writestr("word/comments.xml", "<w:comments xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'/>")
    r = translation.translate_docx(buf.getvalue(), lambda b: [f"EN<{s}>" for s in b], 3000)
    assert r.unfillable == ["域代码（页码/交叉引用等）× 1：保留原样未翻译", "批注：未翻译（批注是审阅痕迹，不属正文）"]
    assert translation.detect_contract("甲方：某某公司；乙方：上海霍桐。违约责任如下") is not None
    assert translation.detect_contract("设计压力 10 MPa") is None
