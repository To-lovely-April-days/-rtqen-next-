"""附件这块测试共用的：存文件的目录指到临时目录；几种小文件现做。"""
from __future__ import annotations

import io

import pytest

from app.core.config import settings


@pytest.fixture(autouse=True)
def files_root(tmp_path, monkeypatch):
    root = tmp_path / "files"
    root.mkdir()
    monkeypatch.setattr(settings, "files_root", str(root))
    return root


def docx_bytes() -> bytes:
    import docx

    d = docx.Document()
    d.add_heading("一、设计条件", level=1)
    d.add_paragraph("设计压力 10 MPa，设计温度 250 ℃。")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "项目", "数值"
    t.cell(1, 0).text, t.cell(1, 1).text = "容积", "50 L"
    d.add_heading("二、材质", level=1)
    d.add_paragraph("釜体 316L。")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def xlsx_bytes() -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "报价"
    ws.append(["品名", "数量", "单价"])
    ws.append(["磁力搅拌器", 2, 1500.5])
    ws2 = wb.create_sheet("备注")
    ws2.append(["含税"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pptx_bytes() -> bytes:
    from pptx import Presentation

    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "方案汇报"
    s.placeholders[1].text = "50 L 高压反应釜"
    s.notes_slide.notes_text_frame.text = "讲的时候强调交期"
    s2 = prs.slides.add_slide(prs.slide_layouts[1])
    s2.shapes.title.text = "第二页"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def pdf_bytes(text: str | None = "Design pressure 10 MPa, design temperature 250 C.") -> bytes:
    """现做一页 PDF；``text=None`` 做一页没有文字层的（当扫描件）。"""
    content = b"" if text is None else b"BT /F1 12 Tf 72 720 Td (" + text.encode("latin-1") + b") Tj ET"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += str(i).encode() + b" 0 obj\n" + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 " + str(len(objs) + 1).encode() + b"\n0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += b"trailer\n<< /Size " + str(len(objs) + 1).encode() + b" /Root 1 0 R >>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n"
    return out


PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x9a\x9d\xa7\x00\x00\x00\x00IEND\xaeB`\x82")
