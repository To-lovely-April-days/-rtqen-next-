"""从附件里读字（纯逻辑）。"""
from __future__ import annotations

import pytest

from app.modules.attachments import extract
from tests.attachments.conftest import PNG, docx_bytes, pdf_bytes, pptx_bytes, xlsx_bytes


def test_word_keeps_headings_as_sections_and_reads_tables():
    got = extract.extract("协议.docx", docx_bytes())
    text = "\n".join(c["text"] for c in got.chunks)
    assert "设计压力 10 MPa" in text and "容积 | 50 L" in text and "釜体 316L" in text
    assert [c["section"] for c in got.chunks] == ["一、设计条件", "二、材质"]
    assert got.char_count == sum(len(c["text"]) for c in got.chunks)


def test_excel_reads_every_sheet_with_its_name():
    got = extract.extract("报价.xlsx", xlsx_bytes())
    assert [c["section"] for c in got.chunks] == ["工作表「报价」", "工作表「备注」"]
    assert "磁力搅拌器 | 2 | 1500.5" in got.chunks[0]["text"]          # 整数不写成 2.0


def test_ppt_reads_page_by_page_with_notes():
    got = extract.extract("汇报.pptx", pptx_bytes())
    assert [c["page"] for c in got.chunks] == [1, 2]
    assert "50 L 高压反应釜" in got.chunks[0]["text"] and "（备注）讲的时候强调交期" in got.chunks[0]["text"]


def test_pdf_with_a_text_layer_is_read_per_page():
    got = extract.extract("spec.pdf", pdf_bytes())
    assert got.chunks[0]["page"] == 1 and "Design pressure 10 MPa" in got.chunks[0]["text"]


def test_scanned_pdf_says_it_needs_ocr():
    with pytest.raises(extract.NeedsOcr) as e:
        extract.extract("扫描件.pdf", pdf_bytes(None))
    assert "扫描件" in str(e.value) and "OCR" in str(e.value)


def test_plain_text_in_utf8_or_gbk_and_csv():
    assert extract.extract("a.txt", "反应釜\r\n\r\n\r\n\r\n密封".encode()).chunks[0]["text"] == "反应釜\n\n密封"
    assert extract.extract("a.md", "国标码的文字".encode("gbk")).chunks[0]["text"] == "国标码的文字"
    assert extract.extract("a.csv", "品名,数量\n垫片,3\n".encode("utf-8-sig")).chunks[0]["text"] == "品名 | 数量\n垫片 | 3"


def test_images_have_no_text_and_old_formats_are_refused():
    assert extract.extract("图.png", PNG).chunks == []
    with pytest.raises(extract.ExtractError):
        extract.extract("老.doc", b"\xd0\xcf\x11\xe0")
    with pytest.raises(extract.ExtractError):
        extract.extract("坏的.docx", b"not a zip")


def test_long_text_is_cut_into_chunks_and_capped():
    para = "压力容器的设计要按标准来。" * 20
    got = extract.extract("长.txt", "\n\n".join([para] * 40).encode())
    assert len(got.chunks) > 3 and all(len(c["text"]) <= 3700 for c in got.chunks)
    assert [c["seq"] for c in got.chunks] == list(range(len(got.chunks)))
    huge = extract.extract("超长.txt", ("字" * 1000 + "\n\n").encode() * 700)
    assert huge.char_count <= extract.MAX_CHARS and "只读了前" in (huge.note or "")


def test_limits_and_kinds_match_the_old_system():
    # 老系统 ChatAttachmentTests「限制_20MB_5个_常见格式」
    from app.modules.attachments import service

    assert service.MAX_BYTES == 20 * 1024 * 1024 and service.MAX_PER_MESSAGE == 5
    for ext in (".docx", ".xlsx", ".pptx", ".pdf", ".png", ".jpg"):
        assert ext in extract.EXTENSIONS
    assert ".doc" not in extract.EXTENSIONS and ".exe" not in extract.EXTENSIONS
    assert extract.is_image("现场.JPG") and not extract.is_image("a.pdf")
    assert extract.image_type("a.jpg", "application/octet-stream") == "image/jpeg"
    assert extract.image_type("a.png", "image/webp") == "image/webp"
    assert [extract.kind_of(n) for n in ("a.png", "a.pdf", "a.docx", "a.xlsm", "a.pptx", "a.md")] == \
        ["image", "pdf", "word", "excel", "ppt", "text"]


@pytest.mark.parametrize(("name", "kind"), [("报价单.xlsx", "xlsx"), ("out/修订.DOCX", "docx"), ("a.csv", "csv"),
                                             ("模型.stp", "step"), ("a.exe", None)])
def test_made_file_kind_from_name(name, kind):
    # 老系统 MadeFileTests.Kind_from_name（.txt 老系统不认，这里认成文本文件）
    from app.modules.attachments import service

    assert service.made_kind(name) == kind
