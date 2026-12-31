"""导出：只留正文（FeedbackFixTests.cs）、Word 的样子（ToolKitTests.cs）、三个接口。"""
import io
from urllib.parse import unquote

import httpx
import pytest
from docx import Document
from docx.oxml.ns import qn

from app.modules.export import docx, text
from app.tools import services

ANSWER = ("文件已重新生成（上方可下载），内容和上一版一致：\n\n- 公式自动重算\n\n---\n\n"
          "如果你还想调整格式，告诉我就行。")


@pytest.fixture()
def office():
    def use(handler):
        services.http_transport = httpx.MockTransport(handler)
    yield use
    services.http_transport = None


def test_clean_drops_follow_ups_and_ui_references():
    clean = text.clean(ANSWER)
    assert clean == "文件已重新生成，内容和上一版一致：\n\n- 公式自动重算"
    only = "如果压力超过 10 MPa，要按 GB/T 150 做分析设计。"
    assert text.clean(only) == only
    assert not text.is_follow_up("| 项目 | 如需调整 |") and not text.is_follow_up("## 如有疑问的处理")
    assert text.is_follow_up("需要我再按客户的工况调整吗？")


def test_file_title_prefers_the_answers_own_heading():
    assert text.heading("# 50L 反应釜选型\n\n正文") == "50L 反应釜选型" and text.heading("正文第一段") is None
    assert text.file_title("问的话", "## A/B: 对比 ##\n正文") == "AB 对比"
    assert text.file_title("  ", "正文") == "助手回答" and len(text.file_title("长" * 100, "")) == 60


def test_markdown_to_word():
    data = docx.build("# 结论\n**推荐** 50L 加氢釜[1]\n\n| 项目 | 压力 |\n|---|---|\n| A | 3 MPa |\n| 少一格 |\n\n- 第一点\n2. 第二点\n> 行业通用知识\x0b",
                      ["[1] 尼龙66合成装置 技术协议 第 6 页"], "选型对比")
    doc = Document(io.BytesIO(data))
    lines = [p.text for p in doc.paragraphs]
    assert lines == ["选型对比", "结论", "推荐 50L 加氢釜[1]", "• 第一点", "2. 第二点", "行业通用知识", "参考资料", "[1] 尼龙66合成装置 技术协议 第 6 页"]
    assert [r.bold for r in doc.paragraphs[2].runs] == [True, None]
    assert doc.paragraphs[2].runs[0]._r.rPr.rFonts.get(qn("w:eastAsia")) == "微软雅黑"
    table, = doc.tables
    assert [[c.text for c in r.cells] for r in table.rows] == [["项目", "压力"], ["A", "3 MPa"], ["少一格", ""]]
    order = [c.tag.split("}")[1] for c in table._tbl.tblPr]
    assert order.index("tblW") < order.index("tblBorders") < order.index("tblLook")
    assert len(Document(io.BytesIO(docx.build(""))).paragraphs) == 0


def _name(r):
    return unquote(r.headers["content-disposition"].split("''")[1])


def test_docx_endpoint(auth_client, client, audit_rows):
    body = {"title": "帮我选个釜", "markdown": "# 选型结论\n\n用 50L。\n\n要我再出一份报价吗？", "sources": ["[1] 样本"]}
    assert client.post("/api/export/docx", json=body).status_code == 401
    r = auth_client(permissions=[]).post("/api/export/docx", json=body)
    assert r.status_code == 200 and _name(r) == "选型结论.docx"
    assert [p.text for p in Document(io.BytesIO(r.content)).paragraphs] == ["选型结论", "用 50L。", "参考资料", "[1] 样本"]
    assert audit_rows("export.docx")[0].detail["title"] == "选型结论"


def test_pdf_endpoint(auth_client, office, audit_rows):
    sent = []

    def convert(req):
        sent.append((str(req.url), req.headers.get("content-length"), req.content))
        return httpx.Response(200, content=b"%PDF-1.7")
    office(convert)
    c = auth_client()
    r = c.post("/api/export/pdf", json={"title": "问题", "markdown": "正文"})
    assert r.content == b"%PDF-1.7" and r.headers["content-type"] == "application/pdf" and _name(r) == "问题.pdf"
    url, length, content = sent[0]
    assert url == "http://office:3000/convert" and int(length) == len(content) and b'filename="export.docx"' in content
    assert len(audit_rows("export.pdf")) == 1
    office(lambda req: httpx.Response(500))
    r = c.post("/api/export/pdf", json={"title": "问题", "markdown": "正文"})
    assert r.status_code == 503 and r.json()["code"] == "PDF_UNAVAILABLE"


def test_preview_pdf(auth_client, office):
    names = []

    def convert(req):
        names.append(req.content.split(b'filename="')[1].split(b'"')[0].decode())
        return httpx.Response(200, content=b"%PDF")
    office(convert)
    c = auth_client()
    for name in ("老方案.DOC", "a.ppt", "怪名字.xyz"):
        assert c.post("/api/export/preview-pdf", files={"file": (name, b"abc")}).content == b"%PDF"
    assert names == ["preview.doc", "preview.ppt", "preview.doc"]
    assert c.post("/api/export/preview-pdf").json()["code"] == "NO_FILE"

    def down(req):
        raise httpx.ConnectError("没起来")
    office(down)
    r = c.post("/api/export/preview-pdf", files={"file": ("a.doc", b"abc")})
    assert r.status_code == 503 and r.json()["code"] == "PREVIEW_UNAVAILABLE"
