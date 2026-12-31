"""文献任务做完交的两个文件：Excel 对比表（一篇一行，带出处）、Word 报告（结论 + 对比表 + 参考文献）。
老系统是把一段代码交给沙箱跑出来的；这里直接在后端做（数据是我们自己整理的，不是外面来的代码）。
"""
from __future__ import annotations

import io
import re
from typing import Any

_BOLD = re.compile(r"\*\*(.+?)\*\*")
_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_name(title: str) -> str:
    name = _BAD_NAME.sub("", title or "").strip()[:40]
    return name or "文献调研"


def make_xlsx(data: dict[str, Any]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    fields = list(data["fields"])
    wb = Workbook()
    ws = wb.active
    ws.title = "条件对比"
    ws.append(["编号", "来源", "年份", "标题", *fields, "页", "读的是", "链接"])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="3B33A6")
        c.alignment = Alignment(vertical="center")
    for r in data["rows"]:
        ws.append([r["n"], r["kind"], r["year"], r["title"], *[r["values"].get(f, "—") for f in fields],
                   r["page"], r["read"], r["url"]])
    for i, w in enumerate([6, 8, 8, 50, *[16] * len(fields), 6, 12, 40]):
        ws.column_dimensions[ws.cell(row=1, column=i + 1).column_letter].width = w
    ws.freeze_panes = "A2"
    ws2 = wb.create_sheet("说明")
    ws2.append(["调研", data["topic"]])
    ws2.append(["统计", data["stats"]])
    ws2.append(["说明", "数值照原文摘录；「只读了摘要」的那几篇没读到全文，数值仅供参考。"])
    ws2.column_dimensions["A"].width = 10
    ws2.column_dimensions["B"].width = 90
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def make_docx(data: dict[str, Any]) -> bytes:
    from docx import Document
    from docx.shared import Pt

    fields = list(data["fields"])
    doc = Document()
    doc.styles["Normal"].font.size = Pt(10.5)
    doc.add_heading(data["title"], level=1)
    doc.add_paragraph(data["stats"])
    for line in str(data["summary"]).splitlines():
        line = line.rstrip()
        if not line:
            continue
        if line.startswith("### "):
            doc.add_heading(line[4:], level=2)
        elif line.startswith("- "):
            doc.add_paragraph(line[2:], style="List Bullet")
        else:
            doc.add_paragraph(_BOLD.sub(r"\1", line))
    doc.add_heading("对比表", level=2)
    table = doc.add_table(rows=1, cols=3 + len(fields))
    table.style = "Table Grid"
    for i, h in enumerate(["编号", "来源", *fields, "读的是"]):
        table.rows[0].cells[i].text = h
    for r in data["rows"]:
        cells = table.add_row().cells
        values = [f"[{r['n']}]", f"{r['kind']} {r['year']}", *[r["values"].get(f, "—") for f in fields], r["read"]]
        for i, v in enumerate(values):
            cells[i].text = str(v)
    doc.add_heading("参考文献", level=2)
    for x in data["refs"]:
        doc.add_paragraph(f"[{x['n']}] {x['kind']}：{x['title']}（{x['meta']}）"
                          f"{'读了全文' if x['full'] else '只读了摘要'} {x['url']}")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
