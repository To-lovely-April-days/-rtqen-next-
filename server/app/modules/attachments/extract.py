"""从附件里读出文字：txt / md / csv / docx / xlsx / pptx / pdf（只读文字层）。图片不读字（留着原件给看图的工具）。

读出来的是一串分块 ``[{"seq": 0, "section": "第 1 页", "page": 1, "text": "……"}]``，和老库 chat_attachment.chunks 一个形状。

读不了的两种情况说清楚：
- 扫描件 PDF（没有文字层）：``NeedsOcr``。识别扫描件要 OCR 服务，这里没有。
- 老格式（.doc / .xls / .ppt / .wps）：上传时就挡掉，让人另存为新格式。
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
TEXT_EXTENSIONS = (".txt", ".md", ".csv")
OFFICE_EXTENSIONS = (".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pdf")
OLD_EXTENSIONS = (".doc", ".xls", ".ppt", ".wps")
# 老系统收的那几种，加上纯文字的三种
EXTENSIONS = (*OFFICE_EXTENSIONS, *TEXT_EXTENSIONS, *IMAGE_EXTENSIONS)

MSG_NEEDS_OCR = "这份 PDF 是扫描件，没有可以直接读的文字；识别扫描件（OCR）还没接上，读不了。可以传带文字的 PDF 或 Word。"
MSG_PARTIAL_OCR = "有 {n} 页是扫描的图片，没有读出文字（识别扫描件还没接上）"

# 一个文件最多留这么多字（再长的后面截掉，说明里写清）
MAX_CHARS = 600_000
_CHUNK_CHARS = 1800


class ExtractError(Exception):
    """读不出来。话是给人看的。"""


class NeedsOcr(ExtractError):
    """扫描件，要 OCR 才能读。"""


@dataclass
class Extracted:
    chunks: list[dict[str, Any]] = field(default_factory=list)
    note: str | None = None                 # 读是读了，但有要告诉人的事（有几页是扫描的、太长截掉了）

    @property
    def char_count(self) -> int:
        return sum(len(c.get("text") or "") for c in self.chunks)


def ext_of(name: str) -> str:
    return PurePosixPath((name or "").replace("\\", "/")).suffix.lower()


def is_image(name: str) -> bool:
    return ext_of(name) in IMAGE_EXTENSIONS


def image_type(name: str, content_type: str | None) -> str:
    """图片的类型：浏览器给的不对（有的给 application/octet-stream）就按扩展名定。"""
    if content_type and content_type.lower().startswith("image/"):
        return content_type
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif",
            ".bmp": "image/bmp"}.get(ext_of(name), "image/png")


def kind_of(name: str) -> str:
    """附件算哪一类：image / pdf / word / excel / ppt / text。"""
    ext = ext_of(name)
    if ext in IMAGE_EXTENSIONS:
        return "image"
    return {".pdf": "pdf", ".docx": "word", ".docm": "word", ".xlsx": "excel", ".xlsm": "excel",
            ".pptx": "ppt"}.get(ext, "text")


def _clean(text: str) -> str:
    text = (text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\u3000]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class _Collector:
    """把读到的一段段文字按「章节 / 页」攒成分块，太长的切开。"""

    def __init__(self) -> None:
        self.chunks: list[dict[str, Any]] = []
        self.total = 0
        self.cut = False

    def add(self, text: str, *, section: str | None = None, page: int | None = None) -> None:
        text = _clean(text)
        if not text or self.cut:
            return
        for piece in _split(text):
            if self.total + len(piece) > MAX_CHARS:
                piece = piece[: max(0, MAX_CHARS - self.total)]
                self.cut = True
            if piece:
                self.chunks.append({"seq": len(self.chunks), "section": section, "page": page, "text": piece})
                self.total += len(piece)
            if self.cut:
                return

    def result(self, note: str | None = None) -> Extracted:
        notes = [n for n in (note, f"内容太长，只读了前 {MAX_CHARS // 10000} 万字" if self.cut else None) if n]
        return Extracted(self.chunks, "；".join(notes) or None)


def _split(text: str) -> list[str]:
    """按段落攒到差不多 1800 字一块；单段超长的硬切。"""
    out: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        while len(para) > _CHUNK_CHARS * 2:
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[: _CHUNK_CHARS * 2])
            para = para[_CHUNK_CHARS * 2:]
        if cur and len(cur) + len(para) + 2 > _CHUNK_CHARS:
            out.append(cur)
            cur = para
        else:
            cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out


def decode_text(data: bytes) -> str:
    """纯文字文件：先按 UTF-8（带不带 BOM 都认），不行按国标码，再不行把认不出的字换掉。"""
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _table_text(rows: list[list[str]]) -> str:
    lines = []
    for row in rows:
        while row and not row[-1]:
            row = row[:-1]
        if any(row):
            lines.append(" | ".join(c.replace("\n", " ") for c in row))
    return "\n".join(lines)


def _docx(data: bytes) -> Extracted:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        doc = docx.Document(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001 坏文件、加密文件各种错都有
        raise ExtractError("这份 Word 打不开（文件坏了，或者加了密码）") from e
    col = _Collector()
    section: str | None = None
    buf: list[str] = []

    def flush() -> None:
        if buf:
            col.add("\n\n".join(buf), section=section)
            buf.clear()

    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(child, doc)
            text = p.text.strip()
            if not text:
                continue
            style = (p.style.name if p.style is not None else "") or ""
            if style.lower().startswith(("heading", "标题")) and len(text) <= 80:
                flush()
                section = text
            buf.append(text)
        elif tag == "tbl":
            t = Table(child, doc)
            rows = []
            for row in t.rows:
                cells, seen = [], set()
                for c in row.cells:            # 合并的格子会重复出现，只留一次
                    if id(c._tc) in seen:
                        continue
                    seen.add(id(c._tc))
                    cells.append(c.text.strip())
                rows.append(cells)
            text = _table_text(rows)
            if text:
                buf.append(text)
    flush()
    return col.result()


def _xlsx(data: bytes) -> Extracted:
    import openpyxl

    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001
        raise ExtractError("这份 Excel 打不开（文件坏了，或者加了密码）") from e
    col = _Collector()
    try:
        for ws in wb.worksheets:
            rows: list[list[str]] = []
            count = 0
            for row in ws.iter_rows(values_only=True):
                cells = [_cell(v) for v in row]
                if not any(cells):
                    continue
                rows.append(cells)
                count += 1
                if len(rows) >= 40:              # 四十行一块：每块开头都带上表名，问到哪一行都知道是哪张表
                    col.add(_table_text(rows), section=f"工作表「{ws.title}」")
                    rows = []
                if col.cut:
                    break
            if rows:
                col.add(_table_text(rows), section=f"工作表「{ws.title}」")
            if col.cut:
                break
    finally:
        wb.close()
    return col.result()


def _pptx(data: bytes) -> Extracted:
    from pptx import Presentation

    try:
        prs = Presentation(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001
        raise ExtractError("这份 PPT 打不开（文件坏了，或者加了密码）") from e
    col = _Collector()

    def shape_text(shape: Any) -> list[str]:
        parts: list[str] = []
        if getattr(shape, "shape_type", None) == 6 and hasattr(shape, "shapes"):      # 组合
            for s in shape.shapes:
                parts += shape_text(s)
            return parts
        if getattr(shape, "has_text_frame", False) and shape.text_frame is not None:
            t = shape.text_frame.text.strip()
            if t:
                parts.append(t)
        if getattr(shape, "has_table", False):
            t = _table_text([[c.text.strip() for c in row.cells] for row in shape.table.rows])
            if t:
                parts.append(t)
        return parts

    for i, slide in enumerate(prs.slides, start=1):
        parts: list[str] = []
        for shape in slide.shapes:
            parts += shape_text(shape)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append("（备注）" + notes)
        if parts:
            col.add("\n\n".join(parts), section=f"第 {i} 页", page=i)
    return col.result()


def _pdf(data: bytes) -> Extracted:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception:  # noqa: BLE001
                ok = 0
            if not ok:
                raise ExtractError("这份 PDF 加了密码，读不了")
        pages = len(reader.pages)
    except ExtractError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ExtractError("这份 PDF 打不开（文件坏了）") from e
    col = _Collector()
    empty = 0
    for i in range(pages):
        try:
            text = reader.pages[i].extract_text() or ""
        except Exception:  # noqa: BLE001 个别页读不出来不耽误别的页
            text = ""
        if len(re.sub(r"\s+", "", text)) < 8:        # 只有页码、水印那点字的也算没读出来
            empty += 1
            continue
        col.add(text, section=f"第 {i + 1} 页", page=i + 1)
        if col.cut:
            break
    if pages == 0:
        raise ExtractError("这份 PDF 是空的")
    if not col.chunks:
        raise NeedsOcr(MSG_NEEDS_OCR)
    return col.result(MSG_PARTIAL_OCR.format(n=empty) if empty else None)


def _csv(data: bytes) -> Extracted:
    text = decode_text(data)
    try:
        rows = [[c.strip() for c in row] for row in csv.reader(io.StringIO(text))]
    except csv.Error:
        rows = []
    col = _Collector()
    if rows:
        for at in range(0, len(rows), 40):
            col.add(_table_text(rows[at:at + 40]))
    else:
        col.add(text)
    return col.result()


def extract(name: str, data: bytes) -> Extracted:
    """按扩展名读出文字。图片返回空的分块（不算错）。读不了抛 ``ExtractError`` / ``NeedsOcr``。"""
    ext = ext_of(name)
    if ext in IMAGE_EXTENSIONS:
        return Extracted()
    if ext in (".docx", ".docm"):
        return _docx(data)
    if ext in (".xlsx", ".xlsm"):
        return _xlsx(data)
    if ext == ".pptx":
        return _pptx(data)
    if ext == ".pdf":
        return _pdf(data)
    if ext == ".csv":
        return _csv(data)
    if ext in (".txt", ".md"):
        col = _Collector()
        col.add(decode_text(data))
        return col.result()
    if ext in OLD_EXTENSIONS:
        raise ExtractError("老格式读不了——用 Office 另存为 .docx / .xlsx / .pptx 再传")
    raise ExtractError("这种格式读不了")
