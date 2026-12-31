"""把 Excel 读成 ``SheetGrid``：每个工作表的非空行（带 Excel 行号）和合并单元格。老系统的 PriceSheetReader。

.xlsx 用 openpyxl。老的 .xls 要 xlrd，这个库现在没装：没装时照老系统的说法让人另存成 .xlsx。
"""
from __future__ import annotations

import io
import zipfile
from datetime import date, datetime, time

from app.core.errors import ApiError
from app.modules.prices.sheet import CellRange, SheetGrid, SheetRow

MAX_ROWS = 20000
BAD_FILE = "读不了这个文件。只支持 .xlsx；老的 .xls 请用 Excel 另存为 .xlsx 再上传"


def xls_supported() -> bool:
    try:
        import xlrd  # noqa: F401
    except ImportError:
        return False
    return True


def cell_text(v: object) -> str:
    """格子里的值 → 文字。数字原样（不四舍五入，入库时再按需要取舍）；日期写成 2026-01-02。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return ""
        return str(int(v)) if v.is_integer() and abs(v) < 1e15 else repr(v)
    if isinstance(v, datetime):
        return v.date().isoformat() if v.time() == time(0) else v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, date):
        return v.isoformat()
    return str(v).replace("\r", " ").replace("\n", " ").strip()


def _trim(cells: list[str]) -> list[str]:
    while cells and not cells[-1]:
        cells.pop()
    return cells


def read(data: bytes, file_name: str = "", max_rows: int = MAX_ROWS) -> list[SheetGrid]:
    """读出全部工作表。读不了抛 422 ``PRICE_BAD_FILE``。"""
    if file_name.lower().endswith(".xls") or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return _read_xls(data, max_rows)
    return _read_xlsx(data, max_rows)


def _read_xlsx(data: bytes, max_rows: int) -> list[SheetGrid]:
    import openpyxl
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        # 要拿合并单元格，所以不能用只读方式开；data_only：公式取上次算好的值
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    except (InvalidFileException, zipfile.BadZipFile, KeyError, ValueError, OSError, EOFError):
        raise ApiError.rule("PRICE_BAD_FILE", BAD_FILE) from None
    try:
        out: list[SheetGrid] = []
        for ws in wb.worksheets:
            rows: list[SheetRow] = []
            for n, values in enumerate(ws.iter_rows(values_only=True), start=1):   # 不给范围时从第 1 行起
                if n > max_rows:
                    break
                cells = _trim([cell_text(v) for v in values])
                if cells:
                    rows.append(SheetRow(n, cells))
            merges = [CellRange(m.min_row, m.min_col - 1, m.max_row, m.max_col - 1) for m in ws.merged_cells.ranges
                      if m.min_row > 0 and m.max_row >= m.min_row and m.max_col >= m.min_col]
            out.append(SheetGrid(ws.title or f"Sheet{len(out) + 1}", rows, merges))
        return out
    finally:
        wb.close()


def _read_xls(data: bytes, max_rows: int) -> list[SheetGrid]:
    try:
        import xlrd
    except ImportError:
        raise ApiError.rule("PRICE_BAD_FILE", "只支持 .xlsx；老的 .xls 请用 Excel 另存为 .xlsx 再上传") from None
    try:
        try:
            book = xlrd.open_workbook(file_contents=data, formatting_info=True)   # 带格式才有合并单元格
        except NotImplementedError:
            book = xlrd.open_workbook(file_contents=data)
    except Exception:  # noqa: BLE001  xlrd 读坏文件时抛的错五花八门
        raise ApiError.rule("PRICE_BAD_FILE", BAD_FILE) from None
    out: list[SheetGrid] = []
    for sh in book.sheets():
        rows: list[SheetRow] = []
        for r in range(min(sh.nrows, max_rows)):
            cells: list[str] = []
            for c in range(sh.ncols):
                cell = sh.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        cells.append(cell_text(xlrd.xldate_as_datetime(cell.value, book.datemode)))
                    except Exception:  # noqa: BLE001
                        cells.append(cell_text(cell.value))
                elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                    cells.append("TRUE" if cell.value else "FALSE")
                elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
                    cells.append("")
                else:
                    cells.append(cell_text(cell.value))
            cells = _trim(cells)
            if cells:
                rows.append(SheetRow(r + 1, cells))
        merges = [CellRange(r1 + 1, c1, r2, c2 - 1) for (r1, r2, c1, c2) in getattr(sh, "merged_cells", [])]
        out.append(SheetGrid(sh.name or f"Sheet{len(out) + 1}", rows, merges))
    return out
