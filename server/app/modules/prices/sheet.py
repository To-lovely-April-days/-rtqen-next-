"""价格表导入的纯逻辑：认表头、猜每列是什么、逐行取出价格、找出问题、和上一版比。照搬老系统 Logic/PriceSheet.cs。

只按表格的形态和表头的通用叫法来认（名称、规格、单价、型号…），不针对某一张表写死；认错了由人在导入页改。
这份逻辑很脆，改之前先看 tests/prices/test_sheet.py（从老系统的 PriceSheetTests 原样翻过来的）。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, Iterable


# ── 数据的样子 ───────────────────────────────────────────

@dataclass
class SheetRow:
    """一行：带 Excel 行号。"""
    row_no: int
    cells: list[str]


@dataclass(frozen=True)
class CellRange:
    """合并区域：行是 Excel 行号，列从 0 起。"""
    r1: int
    c1: int
    r2: int
    c2: int


@dataclass
class SheetGrid:
    """一个工作表的原始内容：每行带 Excel 行号；合并单元格单独给。"""
    name: str
    rows: list[SheetRow]
    merges: list[CellRange] = field(default_factory=list)


@dataclass(frozen=True)
class ColumnMap:
    """一列对应什么。supplier 不空表示「多家供应商并排」的表里这一列属于哪一家。"""
    col: int
    header: str
    field: str
    supplier: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"col": self.col, "header": self.header, "field": self.field, "supplier": self.supplier}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ColumnMap":
        return cls(int(d.get("col", -1)), str(d.get("header") or ""), str(d.get("field") or ""),
                   (d.get("supplier") or None))


@dataclass(frozen=True)
class ParsedPrice:
    row_no: int
    group: str | None
    name: str
    spec: str | None
    material: str | None
    supplier: str | None
    model: str | None
    code: str | None
    unit: str | None
    price_unit: str | None
    tax_low: Decimal | None
    tax_high: Decimal | None
    net_low: Decimal | None
    net_high: Decimal | None
    tax_derived: bool
    lead_time: str | None
    frequency: str | None
    note: str | None
    date: date | None = None

    @property
    def key(self) -> str:
        return key_of(self.name, self.spec, self.supplier, self.model)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rowNo": self.row_no, "group": self.group, "name": self.name, "spec": self.spec, "material": self.material,
            "supplier": self.supplier, "model": self.model, "code": self.code, "unit": self.unit,
            "priceUnit": self.price_unit, "taxLow": num(self.tax_low), "taxHigh": num(self.tax_high),
            "netLow": num(self.net_low), "netHigh": num(self.net_high), "taxDerived": self.tax_derived,
            "leadTime": self.lead_time, "frequency": self.frequency, "note": self.note,
            "date": self.date.isoformat() if self.date else None, "key": self.key,
        }


@dataclass
class PriceIssue:
    """导入时发现的一类问题：数量、涉及的行号（最多 20 个）、给人看的说明。"""
    kind: str
    label: str
    count: int
    rows: list[int]
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "label": self.label, "count": self.count, "rows": list(self.rows),
                "message": self.message}


@dataclass(frozen=True)
class PriceChange:
    name: str
    spec: str | None
    supplier: str | None
    old: Decimal | None
    new: Decimal | None
    pct: float

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "spec": self.spec, "supplier": self.supplier, "old": num(self.old),
                "new": num(self.new), "pct": self.pct}


@dataclass(frozen=True)
class PriceDiff:
    up: int
    down: int
    added: int
    removed: int
    same: int
    top: list[PriceChange]

    def to_dict(self) -> dict[str, Any]:
        return {"up": self.up, "down": self.down, "added": self.added, "removed": self.removed, "same": self.same,
                "top": [c.to_dict() for c in self.top]}


def num(v: Decimal | None) -> float | int | None:
    """给界面的数字：整数就给整数，其余给小数。"""
    if v is None:
        return None
    if v == v.to_integral_value():
        return int(v)
    return float(v)


# 可选的列含义（导入页下拉框用同一套）
FIELDS: tuple[tuple[str, str], ...] = (
    ("name", "名称"), ("spec", "规格"), ("group", "分组"), ("unit", "数量单位"), ("price", "含税单价"),
    ("price_net", "未税单价"), ("price_unit", "计价单位"), ("supplier", "供应商 / 品牌"), ("model", "型号"),
    ("code", "物料代码"), ("lead", "货期"), ("freq", "采购频率"), ("note", "备注"), ("date", "采购日期"),
    ("tax_rate", "税率"), ("ignore", "不导入"),
)
FIELD_KEYS: frozenset[str] = frozenset(f for f, _ in FIELDS)

DEFAULT_TAX_RATE = Decimal("1.13")


# ── 表头 ─────────────────────────────────────────────────

_WS = re.compile(r"\s+")


def _nfkc(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "")


def norm(s: str | None) -> str:
    return _WS.sub("", _nfkc(s)).lower()


def field_of(header: str | None) -> str | None:
    """按表头文字猜含义；认不出返回 None。判断的先后不能换。"""
    h = norm(header)
    if not h:
        return None
    if "税率" in h:
        return "tax_rate"
    # 日期：采购 / 订单 / 单据日期是这条价格的日期；交货、到货、有效期这类不是
    if "日期" in h or "时间" in h or h == "date":
        if any(w in h for w in ("交货", "到货", "交期", "有效", "截止", "审核")):
            return "ignore"
        return "date"
    # 金额、价税合计、数量：不是单价
    if "合计" in h or "金额" in h or "总价" in h or "数量" in h:
        return "ignore"
    if "未税" in h or "不含税" in h:
        return "price_net"
    if "含税" in h:
        return "price"
    if "单价" in h or "价格" in h or "采购价" in h or "报价" in h or h == "价" or "price" in h:
        return "price"
    # 「规格型号」「型号规格」写在一列的，是规格（供应商自己的型号另有一列「供应商型号」时那列才是型号）
    if "规格" in h and "型号" in h and "供应商" not in h:
        return "spec"
    if "型号" in h or h == "model":
        return "model"
    if "代码" in h or "编码" in h or "料号" in h:
        return "code"
    if "单据" in h or "订单号" in h or "单号" in h:
        return "ignore"
    if "分组" in h or "类别" in h or "分类" in h or "大类" in h:
        return "group"
    if "名称" in h or "品名" in h or h == "name":
        return "name"
    if any(w in h for w in ("规格", "描述", "尺寸", "通径", "外径", "直径", "材质")):
        return "spec"
    if "计价单位" in h:
        return "price_unit"
    if "单位" in h or h == "unit":
        return "unit"
    if "品牌" in h or "供应商" in h or "厂家" in h or "厂商" in h:
        return "supplier"
    if "货期" in h or "交期" in h or "交货" in h:
        return "lead"
    if "频率" in h:
        return "freq"
    if "备注" in h or "说明" in h:
        return "note"
    if "序号" in h or h == "no" or h == "no.":
        return "ignore"
    return None


def _cell(r: SheetRow, c: int) -> str:
    return (r.cells[c] or "").strip() if c < len(r.cells) else ""


def _blank(s: str | None) -> bool:
    return s is None or not s.strip()


def _recognised(r: SheetRow) -> int:
    """这一行里认得出的表头有几个（「不导入」的不算）。"""
    return sum(1 for c in r.cells if field_of(c or "") not in (None, "ignore"))


_SUB_FIELDS = ("price", "price_net", "model", "lead")


def _sub_only(r: SheetRow) -> bool:
    fields = [f for f in (field_of(c or "") for c in r.cells) if f not in (None, "ignore")]
    return all(f in _SUB_FIELDS for f in fields)


def find_header(rows: list[SheetRow]) -> tuple[int, bool]:
    """表头在哪一行：前 15 行里认得出的表头最多的那行；再看下一行是不是二级表头（多家供应商并排时的「单价 / 型号」）。
    返回（在 rows 里的下标，是不是两行表头）。"""
    best, best_score = 0, -1
    for i in range(min(15, len(rows))):
        score = _recognised(rows[i])
        if score > best_score:
            best, best_score = i, score
    # 选中的是二级表头（只有「单价 / 型号 / 货期」）而上一行才是真表头：退回上一行
    if best > 0 and _sub_only(rows[best]) and _recognised(rows[best - 1]) >= 2:
        return best - 1, True
    two_row = False
    if best + 1 < len(rows):
        nxt = sum(1 for c in rows[best + 1].cells if field_of(c or "") in _SUB_FIELDS)
        next_numeric = sum(1 for c in rows[best + 1].cells if parse_price(c or "")[0] is not None)
        two_row = nxt >= 2 and next_numeric == 0
    return best, two_row


def apply_merges(g: SheetGrid, header_end_row_no: int) -> SheetGrid:
    """把合并单元格的值补到它覆盖的格子里：表头区域横竖都补；数据区域只往下补（如「元/kg」写一次管几十行）。
    不改传进来的表，返回补好的一份。"""
    rows = [SheetRow(r.row_no, list(r.cells)) for r in g.rows]
    by_row = {r.row_no: r for r in rows}
    for m in g.merges:
        top = by_row.get(m.r1)
        if top is None:
            continue
        value = _cell(top, m.c1)
        if not value:
            continue
        in_header = m.r1 <= header_end_row_no
        for rn in range(m.r1, m.r2 + 1):
            row = by_row.get(rn)
            if row is None:
                continue
            last_col = m.c2 if in_header else m.c1
            for c in range(m.c1, last_col + 1):
                if rn == m.r1 and c == m.c1:
                    continue
                if c >= len(row.cells):
                    row.cells.extend([""] * (c + 1 - len(row.cells)))
                if _blank(row.cells[c]):
                    row.cells[c] = value
    return SheetGrid(g.name, rows, list(g.merges))


def _numeric_share(data: list[SheetRow], c: int) -> float:
    vals = [v for v in (_cell(r, c) for r in data) if v]
    if not vals:
        return 0.0
    return sum(1 for v in vals if parse_price(v)[0] is not None) / len(vals)


def _guess_by_values(data: list[SheetRow], c: int) -> str | None:
    vals = [v for v in (_cell(r, c) for r in data) if v]
    if not vals:
        return None
    if sum(1 for v in vals if v.startswith("元/") or v.startswith("元／")) / len(vals) >= 0.6:
        return "price_unit"
    return None


def guess(raw: SheetGrid) -> tuple[SheetGrid, list[ColumnMap], int, int]:
    """猜整张表的列对应关系。返回（补过合并格的表，列对应，数据起始行在 rows 里的下标，表头的 Excel 行号）。"""
    if not raw.rows:
        return raw, [], 0, 0
    hi, two_row = find_header(raw.rows)
    header_row_no = raw.rows[hi].row_no
    g = apply_merges(raw, raw.rows[hi + 1].row_no if two_row else header_row_no)
    head = g.rows[hi]
    sub = g.rows[hi + 1] if two_row else None
    data_index = hi + (2 if two_row else 1)
    width = max(len(r.cells) for r in g.rows)
    data = g.rows[data_index:]

    cols: list[ColumnMap] = []
    for c in range(width):
        top = _cell(head, c)
        s = "" if sub is None else _cell(sub, c)
        supplier: str | None = None
        top_field = field_of(top)
        if s and top and top != s and top_field in (None, "price", "price_net"):
            # 二级表头：上面是供应商名、下面是「单价 / 型号」
            header = f"{top} / {s}"
            fld = field_of(s)
            if top_field is None and fld in _SUB_FIELDS:
                supplier = top
        elif sub is not None and (not s or s == top) and top and top_field is None and _numeric_share(data, c) >= 0.5:
            # 二级表头里只写了供应商名、下面直接是价格
            header = top
            fld = "price"
            supplier = top
        else:
            header = top if top else s
            fld = field_of(header)
        if fld is None and not header:
            fld = _guess_by_values(data, c)
        cols.append(ColumnMap(c, header, fld or "ignore", supplier))

    # 没有一列被认成价格：找一列大多是数字的、没有表头的，当价格（导入页会提示确认）
    if not any(m.field in ("price", "price_net") for m in cols):
        cand = next((m for m in cols if m.field == "ignore" and not m.header and _numeric_share(data, m.col) >= 0.5), None)
        if cand is not None:
            cols[cand.col] = replace(cand, field="price")
    # 同一家既有「单价」又有明确写「含税」的那列（金蝶、用友导出的采购单就是这样）：没写含税的「单价」是未税价
    by_supplier: dict[str | None, list[ColumnMap]] = {}
    for m in cols:
        if m.field == "price":
            by_supplier.setdefault(m.supplier, []).append(m)
    for sup, grp in by_supplier.items():
        explicit = [m for m in grp if "含税" in norm(m.header)]
        if not explicit or any(m.field == "price_net" and m.supplier == sup for m in cols):
            continue
        for m in grp:
            if "含税" not in norm(m.header):
                idx = next(i for i, x in enumerate(cols) if x.col == m.col)
                cols[idx] = replace(m, field="price_net")
    # 同一含义只认第一列，规格可以多列
    seen: set[tuple[str, str | None]] = set()
    for i, m in enumerate(cols):
        if m.field in ("ignore", "spec"):
            continue
        k = (m.field, m.supplier)
        if k in seen:
            cols[i] = replace(m, field="ignore")
        else:
            seen.add(k)
    return g, cols, data_index, header_row_no


# ── 取值 ─────────────────────────────────────────────────

_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_RANGE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:-|~|～|—|至|到)\s*([0-9]+(?:\.[0-9]+)?)")


def _decimal(text: str) -> Decimal | None:
    """只认普通写法的数字（可以带正负号、小数点、科学计数）；别的都不算数字。"""
    t = text.strip()
    if not _NUMBER.fullmatch(t):
        return None
    try:
        return Decimal(t)
    except InvalidOperation:
        return None


def _round(v: Decimal, places: int) -> Decimal:
    return v.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def parse_price(s: str | None) -> tuple[Decimal | None, Decimal | None]:
    """价格文字 → 最低 / 最高。认得「26.1」「¥1,120」「36-40」「36~40」；「无」「/」「-」之类返回空。"""
    t = _nfkc(s).replace(",", "").replace("¥", "").replace("元", "").replace("约", "").strip()
    if not t:
        return None, None
    m = _RANGE.fullmatch(t)
    if m:
        a, b = Decimal(m.group(1)), Decimal(m.group(2))
        return min(a, b), max(a, b)
    v = _decimal(t)
    if v is not None and v > 0:
        try:
            r = _round(v, 4)
        except InvalidOperation:
            return None, None
        return r, r
    return None, None


_MATERIAL = re.compile(
    r"(316L|316|304L|304|310S|321|2205|2507|904L|C-?276|C-?22|哈氏合金|Inconel\s?625|625|825|Monel|蒙乃尔|M400|TA\d+|TC4"
    r"|Zr\s?702|702|锆|钛|PTFE|PEEK|PPL|PP|尼龙|铝|6061|碳钢|Q235|Q345|45#|20#|35Cr\w*|黄铜|紫铜|青铜|铜)",
    re.IGNORECASE)


def material_of(text: str | None) -> str | None:
    m = _MATERIAL.search(text or "")
    return m.group(0).upper().replace("C-276", "C276").replace("C-22", "C22") if m else None


_KEY_TRANS = str.maketrans({"ф": "φ", "Φ": "φ", "ϕ": "φ", "×": "x", "*": "x"})


def _key_part(s: str | None) -> str:
    return _WS.sub("", _nfkc(s)).lower().translate(_KEY_TRANS)


def key_of(name: str | None, spec: str | None, supplier: str | None, model: str | None) -> str:
    """同一物料在不同版本里的识别键（名称 + 规格 + 供应商 + 型号，归一化后）。"""
    return f"{_key_part(name)}|{_key_part(spec)}|{_key_part(supplier)}|{_key_part(model)}"


_UNIT_BASE = {
    "kg": "kg", "公斤": "kg", "千克": "kg", "gk": "kg",
    "米": "m", "m": "m", "毫米": "mm", "mm": "mm", "克": "g", "g": "g", "吨": "t", "t": "t",
    "个": "个", "只": "个", "件": "个", "pcs": "个", "pc": "个",
}


def unit_base(unit: str | None) -> str:
    """单位归一：kg/公斤/KG（含常见手误 GK）→ kg；米/m → m；其余原样小写。"""
    u = norm(unit).strip("()（）")
    return _UNIT_BASE.get(u, u)


_DENOM = re.compile(r"([0-9]+(?:\.[0-9]+)?)(.*)")


def price_unit_of(price_unit: str | None) -> tuple[str, Decimal]:
    """计价单位「元/5kg」→（基本单位 kg，每份 5）。"""
    p = norm(price_unit).replace("／", "/")
    i = p.find("/")
    denom = p[i + 1:] if i >= 0 else p
    m = _DENOM.fullmatch(denom)
    if m and m.group(2):
        return unit_base(m.group(2)), Decimal(m.group(1))
    return unit_base(denom), Decimal(1)


_DATE = re.compile(r"(20\d{2}|19\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
_OA_EPOCH = date(1899, 12, 30)


def date_of(s: str | None) -> date | None:
    """表格里的日期：2026-01-02、2026/1/2、2026.1.2、2026年1月2日，后面带时间也行；Excel 的日期序号（45000 左右）也认。"""
    t = (s or "").strip()
    if not t:
        return None
    m = _DATE.match(t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    v = _decimal(t)
    if v is not None and 20000 < v < 80000:
        return _OA_EPOCH + timedelta(days=int(v))
    return None


def rate_of(s: str | None) -> Decimal | None:
    """税率：「13」「13%」「13.00」「0.13」→ 1.13。认不出或不合理（大于 30%）返回 None。"""
    t = (s or "").replace("%", "").replace("％", "").strip()
    v = _decimal(t)
    if v is None or v < 0:
        return None
    if v < 1:
        v *= 100
    if v > 30:
        return None
    return 1 + _round(v, 2) / 100


_NAME_DATE = re.compile(r"(20\d{2})[-_.年]?(\d{1,2})[-_.月]?(\d{1,2})")


def date_in_name(file_name: str | None) -> date | None:
    """认文件名里的日期（HT20240409、2024-04-09、2024.4.9）。"""
    m = _NAME_DATE.search(file_name or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


_PRIORITY_ISSUES = ("unit", "missing", "noheader")


def _fmt_rate(rate: Decimal) -> str:
    return format(rate.normalize(), "f")


def extract(g: SheetGrid, cols: list[ColumnMap], data_index: int, table_name: str,
            tax_rate: Decimal = DEFAULT_TAX_RATE) -> tuple[list[ParsedPrice], list[PriceIssue]]:
    """逐行取出价格并汇总问题。"""
    items: list[ParsedPrice] = []
    issues: dict[str, tuple[str, list[int], str]] = {}

    def issue(kind: str, label: str, row: int, msg: str) -> None:
        if kind not in issues:
            issues[kind] = (label, [], msg)
        issues[kind][1].append(row)

    def one(r: SheetRow, fld: str, supplier: str | None = None) -> str | None:
        vals: list[str] = []
        for m in cols:
            if m.field == fld and m.supplier == supplier:
                v = _cell(r, m.col)
                if v and v not in vals:
                    vals.append(v)
        if not vals:
            return None
        return (" · " if fld == "spec" else " ").join(vals)

    suppliers = list(dict.fromkeys(m.supplier for m in cols if m.supplier is not None))
    header_texts = {h for h in (norm(m.header) for m in cols) if h}
    has_name_col = any(m.field == "name" for m in cols)
    has_rate_col = any(m.field == "tax_rate" for m in cols)
    # 有日期列的是采购记录（流水账）：一张订单只在第一行写供应商和日期，下面几行空着，沿用上面的
    ledger = any(m.field == "date" for m in cols)
    last_supplier: str | None = None
    last_date: date | None = None

    for r in g.rows[data_index:]:
        if all(_blank(c) for c in r.cells):
            continue
        # 表中间重复出现的表头行
        non_empty = [norm(c) for c in r.cells if not _blank(c)]
        if len(non_empty) >= 2 and sum(1 for c in non_empty if c in header_texts) >= len(non_empty) // 2 + 1:
            continue

        group = one(r, "group")
        name = one(r, "name")
        spec = one(r, "spec")
        if not has_name_col:
            name = table_name
        if _blank(name):
            name = group
        if _blank(name) and _blank(spec):
            continue
        if name is None:
            name = table_name

        unit = one(r, "unit")
        price_unit = one(r, "price_unit")
        row_date: date | None = None
        supplier_cell = one(r, "supplier")
        if ledger:
            row_date = date_of(one(r, "date"))
            filled = False
            # 日期空着的才是同一张订单的后续行：供应商也跟着沿用；日期写了的是新订单，供应商空着就是真没写
            if row_date is None and last_date is not None:
                row_date = last_date
                filled = True
                if supplier_cell is None and last_supplier is not None:
                    supplier_cell = last_supplier
            if filled:
                issue("filled", "沿用上面的订单", r.row_no, "这些行的供应商、日期空着，按采购记录沿用上面那张订单的")
            else:
                last_date = row_date or last_date
                last_supplier = supplier_cell
        row_rate = rate_of(one(r, "tax_rate")) or tax_rate
        name = name.strip()
        code, freq, note = one(r, "code"), one(r, "freq"), one(r, "note")
        material = material_of(f"{name} {spec or ''}")

        # 每个报价：（供应商，型号，货期，含税 (低, 高)，未税 (低, 高)）
        offers: list[tuple] = []
        if not suppliers:
            offers.append((supplier_cell, one(r, "model"), one(r, "lead"),
                           parse_price(one(r, "price") or ""), parse_price(one(r, "price_net") or "")))
        else:
            for s in suppliers:
                tax = parse_price(one(r, "price", s) or "")
                net = parse_price(one(r, "price_net", s) or "")
                model = one(r, "model", s)
                if tax[0] is None and net[0] is None and model is None:
                    continue  # 这家没报
                offers.append((s, model, one(r, "lead", s) or one(r, "lead"), tax, net))
            if not offers:
                offers.append((None, None, one(r, "lead"), (None, None), (None, None)))

        for o_supplier, o_model, o_lead, (tl, th), (nl, nh) in offers:
            derived = False
            if tl is None and nl is not None:
                tl = _round(nl * row_rate, 2)
                th = _round((nh if nh is not None else nl) * row_rate, 2)
                derived = True
            elif nl is None and tl is not None:
                nl = _round(tl / row_rate, 2)
                nh = _round((th if th is not None else tl) / row_rate, 2)

            if tl is None:
                issue("missing", "缺价格", r.row_no, "这些行没有价格，导入后标为「没有价格」，估算时不会计入")
            else:
                if th != tl:
                    issue("range", "区间价", r.row_no, "价格写的是区间（如 36-40），按最低和最高记，估算时两个都给")
                if derived:
                    issue("derived", "推算含税", r.row_no,
                          "只有未税价，含税价按这一行的税率推算，并标为推算" if has_rate_col
                          else f"只有未税价，含税价按未税 × {_fmt_rate(tax_rate)} 推算，并标为推算")
            pu = price_unit if price_unit is not None else (None if unit is None else f"元/{unit}")
            if price_unit is not None and unit is not None:
                pb, _ = price_unit_of(price_unit)
                if pb != unit_base(unit):
                    issue("unit", "单位冲突", r.row_no, "数量单位和计价单位对不上（如单位写「米」，旁边写「元/kg」），按计价单位导入，请确认")
            if norm(unit) == "gk":
                issue("typo", "单位疑似写错", r.row_no, "单位写成了「GK」，按 kg 处理")
            items.append(ParsedPrice(r.row_no, group, name, spec, material, o_supplier, o_model, code, unit, pu,
                                     tl, th, nl, nh, derived, o_lead, freq, note, row_date))

    if ledger:
        issues["ledger"] = ("采购记录", [], "有采购日期列，按采购记录导入：每一行记一次采购和它的日期。查价时同一物料、同一供应商用最近一次的价，"
                            "同时给出这段时间的最低、最高价和采购次数。不同时间段的采购记录请各建一张表（上传新版会替换上一版），查价时会合在一起看")
    if any(m.field == "price" and not m.header for m in cols):
        issues["noheader"] = ("价格列没有表头", [], "价格所在的列没有表头，是按内容认出来的，请确认")
    out = [PriceIssue(k, label, len(rows), rows[:20], msg) for k, (label, rows, msg) in issues.items()]
    # 要人确认的排前面，其余按数量多少排（数量一样的保持出现的先后）
    out.sort(key=lambda i: (0 if i.kind in _PRIORITY_ISSUES else 1, -i.count))
    return items, out


# ── 和上一版比 ───────────────────────────────────────────

DiffRow = tuple[str, str, "str | None", "str | None", "Decimal | None"]   # 键，名称，规格，供应商，含税最低价


def diff(old: Iterable[DiffRow], now: Iterable[DiffRow]) -> PriceDiff:
    """和上一版比：按识别键对上，比含税最低价。"""
    o: dict[str, DiffRow] = {}
    for x in old:
        o.setdefault(x[0], x)
    n: dict[str, DiffRow] = {}
    for x in now:
        n.setdefault(x[0], x)
    up = down = same = 0
    changes: list[PriceChange] = []
    for k, v in n.items():
        before = o.get(k)
        if before is None:
            continue
        b, a = before[4], v[4]
        if b is None or a is None or b == a:
            same += 1
            continue
        if b == 0:
            same += 1   # 上一版写的是 0：算不出涨跌，当没变（老系统这里会除零）
            continue
        pct = float((a - b) / b * 100)
        if pct > 0:
            up += 1
        else:
            down += 1
        changes.append(PriceChange(v[1], v[2], v[3], b, a, round(pct, 1)))
    changes.sort(key=lambda c: -abs(c.pct))
    return PriceDiff(up, down, sum(1 for k in n if k not in o), sum(1 for k in o if k not in n), same, changes[:10])


# ── 材料成本估算的一行 ───────────────────────────────────

@dataclass(frozen=True)
class CostLine:
    """估算的一行（助手给用量，系统按价格库算价）。status：ok / missing / noqty / unit。"""
    status: str
    factor: Decimal | None = None
    sub_low: Decimal | None = None
    sub_high: Decimal | None = None
    why: str | None = None


_CONV: dict[tuple[str, str], Decimal] = {
    ("m", "mm"): Decimal(1000), ("mm", "m"): Decimal("0.001"), ("kg", "g"): Decimal(1000), ("g", "kg"): Decimal("0.001"),
    ("t", "kg"): Decimal(1000), ("kg", "t"): Decimal("0.001"),
}


def cost_line(qty: Decimal | None, qty_unit: str | None, price_low: Decimal | None, price_high: Decimal | None,
              price_unit: str | None) -> CostLine:
    """一行的小计：用量换成计价单位再乘单价。单位对不上、没有价格、没有用量都不算，并说明原因。"""
    if price_low is None:
        return CostLine("missing", why="价格库里没有这一项的价格")
    if qty is None or qty <= 0:
        return CostLine("noqty", why="没有给用量")
    pb, per = price_unit_of(price_unit)
    if per <= 0:
        return CostLine("unit", why=f"计价单位「{price_unit}」看不懂")
    qb = unit_base(qty_unit)
    if not pb or not qb or pb == qb:
        factor = Decimal(1)
    elif (qb, pb) in _CONV:
        factor = _CONV[(qb, pb)]
    else:
        return CostLine("unit", why=f"用量单位「{qty_unit}」和计价单位「{price_unit}」对不上")
    q = qty * factor / per
    return CostLine("ok", factor, _round(q * price_low, 2),
                    _round(q * (price_high if price_high is not None else price_low), 2))
