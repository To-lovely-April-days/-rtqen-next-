"""把助手的回答（Markdown）存成 Word：标题、段落、加粗、列表、表格、引用块（照搬老系统 MarkdownDocx.cs）。
够发给客户或领导看，不追求花哨排版。"""
from __future__ import annotations

import io
import re
from collections.abc import Iterable
from typing import Any

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor, Twips

FONT_EA, FONT_ASCII = "微软雅黑", "Calibri"
GREY, SHADE, BORDER = "4A4A4A", "F3F3F1", "BFBFBF"

_TABLE_RULE = re.compile(r"\s*+\|?\s*+:?-{2,}")
_H = re.compile(r"(#{1,4})\s+(.*)")
_LI = re.compile(r"\s*+([-*+]|\d+[.)])\s+(.*)")
_QUOTE = re.compile(r"\s*+>\s?(.*)")
_RUN = re.compile(r"\*\*(.+?)\*\*|[^*]+|\*")
# XML 里不许有的控制字符（换行和制表除外）
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _shade(props: Any, fill: str) -> None:
    shd = OxmlElement("w:shd")
    for k, v in (("w:val", "clear"), ("w:color", "auto"), ("w:fill", fill)):
        shd.set(qn(k), v)
    props.append(shd)


def _fill(p: Any, text: str, *, bold: bool = False, size: float = 11, color: str | None = None, indent: bool = False,
          shade: bool = False) -> None:
    """往一个段落里写字：**加粗** 拆成加粗的片段。"""
    if shade:
        _shade(p._p.get_or_add_pPr(), SHADE)
    f = p.paragraph_format
    f.space_after = Pt(6)
    f.line_spacing = 320 / 240
    if indent:
        f.left_indent = Twips(420)
    for m in _RUN.finditer(text):
        strong = m.group(1)
        run = p.add_run(strong if strong is not None else m.group(0))
        run.font.name = FONT_ASCII
        run._r.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), FONT_EA)
        run.font.size = Pt(size)
        run.font.bold = True if bold or strong is not None else None
        if color:
            run.font.color.rgb = RGBColor.from_string(color)


def _table(doc: Any, lines: list[str]) -> None:
    rows = [[c.strip() for c in line.strip().strip("|").split("|")] for line in lines]
    width = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=width)
    table.alignment = WD_TABLE_ALIGNMENT.LEFT
    props = table._tbl.tblPr
    w = props.find(qn("w:tblW"))
    if w is None:
        w = OxmlElement("w:tblW")
        props.append(w)
    w.set(qn("w:type"), "pct")
    w.set(qn("w:w"), "5000")
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{side}")
        for k, v in (("w:val", "single"), ("w:sz", "4"), ("w:space", "0"), ("w:color", BORDER)):
            el.set(qn(k), v)
        borders.append(el)
    # 元素先后有规定：边框要在 tblLayout、tblLook 前面
    after = next((c for c in props if c.tag in (qn("w:shd"), qn("w:tblLayout"), qn("w:tblCellMar"), qn("w:tblLook"))), None)
    props.append(borders) if after is None else after.addprevious(borders)
    for r, row in enumerate(rows):
        cells = table.rows[r].cells
        for c in range(width):
            if r == 0:
                _shade(cells[c]._tc.get_or_add_tcPr(), SHADE)
            _fill(cells[c].paragraphs[0], row[c] if c < len(row) else "", bold=r == 0, size=10)


def build(markdown: str, sources: Iterable[str] | None = None, title: str | None = None) -> bytes:
    """``title`` 不给就不加标题（导出回答时只要正文，不把提问那句话当标题）。"""
    doc = Document()
    page = doc.sections[0]
    page.page_width, page.page_height = Mm(210), Mm(297)

    def para(text: str, **style: Any) -> None:
        _fill(doc.add_paragraph(), text, **style)

    if title and title.strip():
        para(_CONTROL.sub("", title), bold=True, size=16)
    lines = _CONTROL.sub("", markdown.replace("\r\n", "\n").replace("\r", "\n")).split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip():
            continue
        if line.lstrip().startswith("|") and i < len(lines) and _TABLE_RULE.match(lines[i]):
            rows = [line]
            i += 1
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(lines[i])
                i += 1
            _table(doc, rows)
            continue
        if m := _H.fullmatch(line):
            para(m.group(2), bold=True, size={1: 15, 2: 13}.get(len(m.group(1)), 12))
        elif m := _LI.fullmatch(line):
            mark = m.group(1)
            para((mark + " " if mark[0].isdigit() else "• ") + m.group(2), indent=True)
        elif m := _QUOTE.fullmatch(line):
            para(m.group(1), color=GREY, indent=True, shade=True)
        else:
            para(line)
    refs = [_CONTROL.sub("", s) for s in sources or [] if s and s.strip()]
    if refs:
        para("参考资料", bold=True, size=13)
        for s in refs:
            para(s, size=10, color=GREY)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
