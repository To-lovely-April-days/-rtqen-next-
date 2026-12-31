"""价格库：导入价格表（认列、找问题、和上一版比）、查价格、看价格历史。老系统的 PriceService。

看要 price.view（或 price.manage），导入和删除要 price.manage；全部按公司隔离。
权限在这里校验（不只在接口上），工具那边直接调这里也一样拦得住。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser, AuditLog
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.prices import reader, sheet
from app.modules.prices.models import PriceItem, PriceTable, PriceVersion
from app.modules.prices.sheet import ColumnMap, ParsedPrice, PriceIssue, SheetGrid, num

CONFIG_STALE_MONTHS = "price.stale_months"
CONFIG_TAX_RATE = "price.tax_rate"
runtime_config.register_defaults({CONFIG_STALE_MONTHS: "12", CONFIG_TAX_RATE: "1.13"})

MAX_FILE_BYTES = 30 * 1024 * 1024
STAGE_SECONDS = 2 * 60 * 60

# 助手查价格、估成本在操作记录里的工具名：老系统的两个，和新工具可能用的名字。总览里「近 30 天助手查了几次」按这些数
PRICE_TOOL_NAMES = frozenset({"search_prices", "cost_estimate", "price_search", "price_estimate"})


# ── 权限 ─────────────────────────────────────────────────

def can_view(me: CurrentUser) -> bool:
    return me.has(P.PRICE_VIEW) or me.has(P.PRICE_MANAGE)


def require_view(me: CurrentUser) -> None:
    if not can_view(me):
        raise ApiError.forbidden("PRICE_FORBIDDEN", "没有查看采购价格的权限")


def require_manage(me: CurrentUser) -> None:
    if not me.has(P.PRICE_MANAGE):
        raise ApiError.forbidden("PRICE_FORBIDDEN", "没有管理价格库的权限")


# ── 小工具 ───────────────────────────────────────────────

def stale_months(db: Session) -> int:
    return max(1, min(120, runtime_config.get_int(db, CONFIG_STALE_MONTHS, 12)))


def tax_rate(db: Session) -> Decimal:
    try:
        r = Decimal(runtime_config.get_str(db, CONFIG_TAX_RATE, "1.13").strip())
    except (InvalidOperation, ValueError):
        return sheet.DEFAULT_TAX_RATE
    return r if r.is_finite() and Decimal(1) <= r < Decimal(2) else sheet.DEFAULT_TAX_RATE


def age_months(d: date, today: date | None = None) -> int:
    today = today or datetime.now(timezone.utc).date()
    return max(0, (today.year - d.year) * 12 + today.month - d.month - (1 if today.day < d.day else 0))


_NORM_TRANS = str.maketrans({"ф": "φ", "Φ": "φ", "ϕ": "φ", "×": "x", "*": "x", " ": None})


def normalize(s: str | None) -> str:
    """搜索用的归一：全角半角统一、小写、φ 的几种写法统一、× 和 * 当 x、去空格。"""
    return unicodedata.normalize("NFKC", s or "").lower().translate(_NORM_TRANS)


def search_text_of(p: ParsedPrice) -> str:
    return normalize(" ".join(s for s in (p.group, p.name, p.spec, p.material, p.supplier, p.model, p.code, p.note) if s))


def _clip(s: str | None, n: int) -> str | None:
    return s if s is None or len(s) <= n else s[:n]


def _tables(db: Session, me: CurrentUser):
    return select(PriceTable).where(PriceTable.company_id == me.company_id)


def _table(db: Session, me: CurrentUser, table_id: uuid.UUID) -> PriceTable:
    t = db.scalar(_tables(db, me).where(PriceTable.id == table_id))
    if t is None:
        raise ApiError.rule("PRICE_NOT_FOUND", "这张价格表不存在")
    return t


def _loads(text: str | None, fallback: Any) -> Any:
    try:
        v = json.loads(text or "")
    except ValueError:
        return fallback
    return v if isinstance(v, type(fallback)) else fallback


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


# ── 总览 ─────────────────────────────────────────────────

def tool_queries_30d(db: Session, me: CurrentUser) -> int:
    """近 30 天助手查价格、估成本的次数（操作记录里 action = qa.tool、detail.tool 是那几个工具名的）。"""
    since = utcnow() - timedelta(days=30)
    details = db.scalars(select(AuditLog.detail).where(
        AuditLog.at >= since, AuditLog.company_id == me.company_id, AuditLog.action == "qa.tool")).all()
    return sum(1 for d in details if isinstance(d, dict) and d.get("tool") in PRICE_TOOL_NAMES)


def overview(db: Session, me: CurrentUser) -> dict[str, Any]:
    require_view(me)
    stale = stale_months(db)
    tables = db.scalars(_tables(db, me).order_by(PriceTable.created_at, PriceTable.name)).all()
    ids = [t.id for t in tables]
    versions = db.scalars(select(PriceVersion).where(PriceVersion.table_id.in_(ids))).all() if ids else []
    by_id = {v.id: v for v in versions}
    count: dict[uuid.UUID, int] = {}
    for v in versions:
        count[v.table_id] = count.get(v.table_id, 0) + 1
    rows = []
    for t in tables:
        cur = by_id.get(t.current_version_id) if t.current_version_id else None
        age = 0 if cur is None else age_months(cur.version_date)
        rows.append({
            "id": t.id, "name": t.name, "description": t.description, "itemCount": cur.item_count if cur else 0,
            "versionDate": _iso(cur.version_date) if cur else None, "ageMonths": age,
            "stale": cur is not None and age >= stale, "uploadedBy": cur.uploaded_by_name if cur else None,
            "uploadedAt": cur.uploaded_at if cur else None, "versions": count.get(t.id, 0),
            "issues": _loads(cur.issues, []) if cur else [],
        })
    cur_ids = [t.current_version_id for t in tables if t.current_version_id is not None]
    materials: list[str] = []
    suppliers: list[str] = []
    if cur_ids:
        materials = list(db.scalars(select(PriceItem.material).where(
            PriceItem.version_id.in_(cur_ids), PriceItem.material.is_not(None)).distinct().order_by(PriceItem.material).limit(60)).all())
        suppliers = list(db.scalars(select(PriceItem.supplier).where(
            PriceItem.version_id.in_(cur_ids), PriceItem.supplier.is_not(None)).distinct().order_by(PriceItem.supplier).limit(60)).all())
    return {"tables": rows, "totalItems": sum(r["itemCount"] for r in rows), "queries30d": tool_queries_30d(db, me),
            "staleMonths": stale, "materials": materials, "suppliers": suppliers}


# ── 导入 ─────────────────────────────────────────────────

# 传上来还没导入的文件：只有上传的人、在两小时内能拿去预览和导入。记在这个进程的内存里（和老系统一样），
# 后端重启后要重新上传。
_staged: dict[tuple[uuid.UUID, str], tuple[str, float]] = {}
_staged_lock = threading.Lock()


def _stage(me: CurrentUser, file_key: str, file_name: str) -> None:
    now = time.monotonic()
    with _staged_lock:
        for k in [k for k, (_, exp) in _staged.items() if exp <= now]:
            _staged.pop(k, None)
        _staged[(me.id, file_key)] = (file_name, now + STAGE_SECONDS)


def _unstage(me: CurrentUser, file_key: str) -> None:
    with _staged_lock:
        _staged.pop((me.id, file_key), None)


def clear_staged() -> None:
    """测试用：清掉所有传上来还没导入的记录。"""
    with _staged_lock:
        _staged.clear()


def _storage():
    from app.modules.documents.storage import get_storage   # 原件和资料的原件放同一个目录
    return get_storage()


def _staged_sheets(me: CurrentUser, file_key: str, file_name: str = "") -> list[SheetGrid]:
    with _staged_lock:
        hit = _staged.get((me.id, file_key))
        if hit is not None and hit[1] <= time.monotonic():
            _staged.pop((me.id, file_key), None)
            hit = None
    if hit is None:
        raise ApiError.rule("PRICE_STAGE_EXPIRED", "上传的文件已过期，请重新上传")
    try:
        data = _storage().read(file_key)
    except (OSError, ValueError):
        raise ApiError.rule("PRICE_STAGE_EXPIRED", "上传的文件已过期，请重新上传") from None
    return reader.read(data, hit[0] or file_name)


def upload(db: Session, me: CurrentUser, data: bytes, file_name: str) -> dict[str, Any]:
    require_manage(me)
    file_name = os.path.basename((file_name or "").replace("\\", "/")) or "价格表.xlsx"
    lower = file_name.lower()
    if not (lower.endswith(".xlsx") or (lower.endswith(".xls") and reader.xls_supported())):
        raise ApiError.rule("PRICE_BAD_FILE", "只支持 .xlsx；老的 .xls 请用 Excel 另存为 .xlsx 再上传")
    if len(data) > MAX_FILE_BYTES:
        raise ApiError.rule("PRICE_TOO_LARGE", "文件太大（超过 30MB）")
    sheets = reader.read(data, file_name)
    if all(not s.rows for s in sheets):
        raise ApiError.rule("PRICE_EMPTY", "这个文件里没有内容")
    key, _, _ = _storage().save(data, "price_" + file_name)
    _stage(me, key, file_name)
    return {"fileKey": key, "fileName": file_name, "sheets": [s.name for s in sheets if s.rows]}


def _pick_sheet(sheets: list[SheetGrid], name: str | None) -> SheetGrid:
    for s in sheets:
        if s.name == name and s.rows:
            return s
    for s in sheets:
        if s.rows:
            return s
    raise ApiError.rule("PRICE_EMPTY", "这个文件里没有内容")


_NAME_NOISE = re.compile(r"[-_ ]*([A-Za-z]{0,4}20\d{2}[-_.]?\d{1,2}[-_.]?\d{1,2}|v\d+|\(\d+\)|（\d+）)", re.IGNORECASE)


def name_from_file(file_name: str) -> str:
    """文件名去掉日期、版本号和扩展名，当默认表名。"""
    base = os.path.basename((file_name or "").replace("\\", "/"))
    stem = base.rsplit(".", 1)[0] if "." in base else base
    n = _NAME_NOISE.sub("", stem).strip("-_ ")
    return n or stem


def _map_for(raw: SheetGrid, given: list[ColumnMap] | None, table: PriceTable | None):
    grid, guessed, data_index, header_row = sheet.guess(raw)
    if given:
        valid = [m for m in given if m.col >= 0 and m.field in sheet.FIELD_KEYS]
        return grid, valid, data_index, header_row
    if table is not None:
        # 同一张表的新版本：表头没变就沿用上次确认过的对应关系
        stored = [ColumnMap.from_dict(d) for d in _loads(table.column_map, []) if isinstance(d, dict)]
        by_col = {g.col: g for g in guessed}
        if stored and all(s.col in by_col and by_col[s.col].header == s.header for s in stored):
            return grid, stored, data_index, header_row
    return grid, guessed, data_index, header_row


def _headers(cols: list[ColumnMap]) -> list[tuple[int, str]]:
    return [(m.col, m.header) for m in cols if m.header]


def _extract_all(sheets: list[SheetGrid], chosen: SheetGrid, grid: SheetGrid, cols: list[ColumnMap], data_index: int,
                 table_name: str, rate: Decimal) -> tuple[list[ParsedPrice], list[PriceIssue], list[str]]:
    """选中的工作表 + 表头和它一模一样的其它工作表（如「标准品价格表」里的 Sheet1 和「阀门」）一起取。
    其它工作表取出的价格，分组记成工作表名。"""
    from dataclasses import replace

    items, issues = sheet.extract(grid, cols, data_index, table_name, rate)
    included = [chosen.name]
    headers = _headers(sheet.guess(chosen)[1])
    for other in sheets:
        if other is chosen or not other.rows:
            continue
        og, ocols, odi, _ = sheet.guess(other)
        if _headers(ocols) != headers:
            continue
        more, more_issues = sheet.extract(og, cols, odi, table_name, rate)
        items.extend(replace(p, group=p.group or other.name) for p in more)
        for mi in more_issues:
            same = next((x for x in issues if x.kind == mi.kind), None)
            if same is None:
                issues.append(PriceIssue(mi.kind, mi.label, mi.count, [], mi.message))
            else:
                same.count += mi.count
        included.append(other.name)
    return items, issues, included


def _current_keys(db: Session, t: PriceTable | None) -> list[sheet.DiffRow]:
    if t is None or t.current_version_id is None:
        return []
    rows = db.execute(select(PriceItem.key, PriceItem.name, PriceItem.spec, PriceItem.supplier, PriceItem.tax_low)
                      .where(PriceItem.version_id == t.current_version_id)).all()
    return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]


def _diff_rows(items: list[ParsedPrice]) -> list[sheet.DiffRow]:
    return [(i.key, i.name, i.spec, i.supplier, i.tax_low) for i in items]


def _maps(raw: list[dict[str, Any]] | None) -> list[ColumnMap] | None:
    if not raw:
        return None
    return [ColumnMap.from_dict(d) for d in raw if isinstance(d, dict)]


def preview(db: Session, me: CurrentUser, *, file_key: str, file_name: str, table_id: uuid.UUID | None = None,
            sheet_name: str | None = None, column_map: list[dict[str, Any]] | None = None,
            table_name: str | None = None) -> dict[str, Any]:
    require_manage(me)
    sheets = _staged_sheets(me, file_key, file_name)
    table = _table(db, me, table_id) if table_id is not None else None
    name = (table_name or "").strip() or (table.name if table else name_from_file(file_name))
    if table is None and table_id is None:
        table = db.scalar(_tables(db, me).where(PriceTable.name == name))   # 同名的表：多半是上传新版
    raw = _pick_sheet(sheets, sheet_name or (table.sheet_name if table else None))
    grid, cols, data_index, header_row = _map_for(raw, _maps(column_map), table)
    items, issues, included = _extract_all(sheets, raw, grid, cols, data_index, name, tax_rate(db))
    d = None
    if table is not None and table.current_version_id is not None:
        d = sheet.diff(_current_keys(db, table), _diff_rows(items))
    dates = [i.date for i in items if i.date is not None]
    suggested = (max(dates) if dates else None) or sheet.date_in_name(file_name) or datetime.now(timezone.utc).date()
    return {
        "sheets": [s.name for s in sheets if s.rows], "sheet": raw.name, "includedSheets": included,
        "headerRowNo": header_row, "map": [m.to_dict() for m in cols], "sample": [i.to_dict() for i in items[:8]],
        "itemCount": len(items), "issues": [i.to_dict() for i in issues], "diff": d.to_dict() if d else None,
        "suggestedDate": suggested.isoformat(), "tableId": table.id if table else None, "tableName": name,
    }


def commit(db: Session, me: CurrentUser, *, file_key: str, file_name: str, version_date: date,
           column_map: list[dict[str, Any]] | None, table_id: uuid.UUID | None = None, table_name: str | None = None,
           description: str | None = None, sheet_name: str | None = None) -> uuid.UUID:
    require_manage(me)
    given = _maps(column_map)
    if not given or not any(m.field in ("price", "price_net") for m in given):
        raise ApiError.rule("PRICE_NO_PRICE_COL", "至少要有一列是单价")
    sheets = _staged_sheets(me, file_key, file_name)
    now = utcnow()
    if table_id is not None:
        table = _table(db, me, table_id)
    else:
        name = (table_name or "").strip()
        if not name or len(name) > 60:
            raise ApiError.rule("PRICE_NAME", "请填写价格表名称（60 字以内）")
        if db.scalar(_tables(db, me).where(PriceTable.name == name)) is not None:
            raise ApiError.rule("PRICE_NAME_TAKEN", f"已经有一张叫「{name}」的价格表，要更新它请选「上传新版」")
        table = PriceTable(id=new_id(), company_id=me.company_id, name=name, created_at=now, updated_at=now)
        db.add(table)
    if description is not None:
        table.description = description.strip()[:200] or None

    raw = _pick_sheet(sheets, sheet_name)
    grid, cols, data_index, _ = _map_for(raw, given, None)
    items, issues, _ = _extract_all(sheets, raw, grid, cols, data_index, table.name, tax_rate(db))
    if not items:
        db.rollback()
        raise ApiError.rule("PRICE_EMPTY", "按现在的列对应关系一条价格都取不出来，请检查「名称」「单价」列")

    d = None if table.current_version_id is None else sheet.diff(_current_keys(db, table), _diff_rows(items))
    uploader = db.scalar(select(AppUser.display_name).where(AppUser.id == me.id)) or me.username
    stored_name = os.path.basename((file_name or "").replace("\\", "/"))
    version = PriceVersion(
        id=new_id(), table_id=table.id, file_name=stored_name, file_key=file_key, version_date=version_date,
        uploaded_by_id=me.id, uploaded_by_name=uploader, uploaded_at=now, item_count=len(items),
        issues=json.dumps([i.to_dict() for i in issues], ensure_ascii=False),
        diff=json.dumps(d.to_dict(), ensure_ascii=False) if d else "{}")
    db.add(version)
    db.add_all(PriceItem(
        table_id=table.id, version_id=version.id, row_no=p.row_no, key=p.key, group=_clip(p.group, 100),
        name=_clip(p.name, 200), spec=_clip(p.spec, 300), material=_clip(p.material, 40), supplier=_clip(p.supplier, 80),
        model=_clip(p.model, 120), code=_clip(p.code, 60), unit=_clip(p.unit, 20), price_unit=_clip(p.price_unit, 30),
        tax_low=p.tax_low, tax_high=p.tax_high, net_low=p.net_low, net_high=p.net_high, tax_derived=p.tax_derived,
        lead_time=_clip(p.lead_time, 200), frequency=_clip(p.frequency, 20), note=_clip(p.note, 300),
        price_date=p.date, search_text=search_text_of(p)) for p in items)
    table.current_version_id = version.id
    table.column_map = json.dumps([m.to_dict() for m in cols], ensure_ascii=False)
    table.sheet_name = raw.name
    table.updated_at = now
    table_pk, table_label = table.id, table.name
    db.commit()
    _unstage(me, file_key)
    write_audit("price.import", user=me, target_type="price_table", target_id=table_pk, detail={
        "table": table_label, "file": stored_name, "items": len(items), "date": version_date.isoformat(),
        "up": d.up if d else None, "down": d.down if d else None, "added": d.added if d else None,
        "removed": d.removed if d else None})
    return table_pk


# ── 查询 ─────────────────────────────────────────────────

def _pct(now: Decimal, before: Decimal) -> float:
    return round(float((now - before) / before * 100), 1)


def _ledger_rows(db: Session, me: CurrentUser, keys: list[str], table_id: uuid.UUID | None = None) -> list[Any]:
    """各采购记录表（当前版本、带采购日期的）里这些物料的每次采购。"""
    q = select(PriceTable.current_version_id).where(PriceTable.company_id == me.company_id,
                                                    PriceTable.current_version_id.is_not(None))
    if table_id is not None:
        q = q.where(PriceTable.id == table_id)
    cur = list(db.scalars(q).all())
    if not cur or not keys:
        return []
    out: list[Any] = []
    for i in range(0, len(keys), 500):
        out.extend(db.execute(select(PriceItem.id, PriceItem.key, PriceItem.price_date, PriceItem.row_no, PriceItem.tax_low,
                                     PriceItem.tax_high)
                              .where(PriceItem.version_id.in_(cur), PriceItem.price_date.is_not(None),
                                     PriceItem.key.in_(keys[i:i + 500]))).all())
    return out


def _hits(db: Session, me: CurrentUser, items: list[PriceItem]) -> list[dict[str, Any]]:
    if not items:
        return []
    stale = stale_months(db)
    table_ids = list({i.table_id for i in items})
    tables = {t.id: t for t in db.scalars(_tables(db, me).where(PriceTable.id.in_(table_ids))).all()}
    vmap = {v.id: v for v in db.scalars(select(PriceVersion).where(PriceVersion.table_id.in_(table_ids))).all()}
    keys = list({i.key for i in items})
    # 同一物料在各版本里的价格：算较上一版的涨跌和版本数
    history: dict[tuple[uuid.UUID, str], list[Any]] = {}
    for n in range(0, len(keys), 500):
        for r in db.execute(select(PriceItem.table_id, PriceItem.key, PriceItem.version_id, PriceItem.tax_low)
                            .where(PriceItem.table_id.in_(table_ids), PriceItem.key.in_(keys[n:n + 500]))).all():
            if r.version_id in vmap:
                history.setdefault((r.table_id, r.key), []).append(r)
    # 采购记录：同一物料、同一供应商在所有采购记录表（当前版本）里的每次采购
    ledger_keys = list({i.key for i in items if i.price_date is not None})
    buys: dict[str, list[Any]] = {}
    for b in _ledger_rows(db, me, ledger_keys):
        buys.setdefault(b.key, []).append(b)
    for rows in buys.values():
        rows.sort(key=lambda b: (b.price_date, b.row_no))

    out: list[dict[str, Any]] = []
    for i in items:
        t, v = tables.get(i.table_id), vmap.get(i.version_id)
        if t is None or v is None:
            continue
        base = {
            "id": i.id, "tableId": t.id, "tableName": t.name, "rowNo": i.row_no, "group": i.group, "name": i.name,
            "spec": i.spec, "material": i.material, "supplier": i.supplier, "model": i.model, "code": i.code,
            "unit": i.unit, "priceUnit": i.price_unit, "taxLow": num(i.tax_low), "taxHigh": num(i.tax_high),
            "netLow": num(i.net_low), "netHigh": num(i.net_high), "taxDerived": bool(i.tax_derived),
            "leadTime": i.lead_time, "note": i.note,
        }
        if i.price_date is not None:
            pd = i.price_date
            mine = buys.get(i.key, [])
            at = next((n for n, b in enumerate(mine) if b.id == i.id), -1)
            moved = None
            if at > 0 and mine[at - 1].tax_low is not None and mine[at - 1].tax_low > 0 and i.tax_low is not None:
                moved = _pct(i.tax_low, mine[at - 1].tax_low)
            priced = [b for b in mine if b.tax_low is not None]
            base.update({
                "versionDate": pd.isoformat(), "stale": age_months(pd) >= stale, "changePct": moved, "versions": 1,
                "priceDate": pd.isoformat(), "purchases": max(1, len(mine)),
                "minTax": num(min(b.tax_low for b in priced)) if priced else None,
                "maxTax": num(max(b.tax_high if b.tax_high is not None else b.tax_low for b in priced)) if priced else None,
                "firstDate": (mine[0].price_date if mine else pd).isoformat(),
            })
            out.append(base)
            continue
        hist = sorted(history.get((i.table_id, i.key), []),
                      key=lambda x: (vmap[x.version_id].version_date, vmap[x.version_id].uploaded_at))
        idx = next((n for n, x in enumerate(hist) if x.version_id == i.version_id), -1)
        change = None
        if idx > 0 and hist[idx - 1].tax_low is not None and hist[idx - 1].tax_low > 0 and i.tax_low is not None:
            change = _pct(i.tax_low, hist[idx - 1].tax_low)
        base.update({
            "versionDate": v.version_date.isoformat(), "stale": age_months(v.version_date) >= stale, "changePct": change,
            "versions": len(hist), "priceDate": None, "purchases": 0, "minTax": None, "maxTax": None, "firstDate": None,
        })
        out.append(base)
    return out


_SPLIT = re.compile(r"[\s,，、;；/]+")


def search(db: Session, me: CurrentUser, query: str | None = None, table_id: uuid.UUID | None = None,
           material: str | None = None, supplier: str | None = None, take: int = 50) -> list[dict[str, Any]]:
    require_view(me)
    take = max(1, min(200, take))
    cq = select(PriceTable.current_version_id).where(PriceTable.company_id == me.company_id,
                                                     PriceTable.current_version_id.is_not(None))
    if table_id is not None:
        cq = cq.where(PriceTable.id == table_id)
    cur = list(db.scalars(cq).all())
    if not cur:
        return []
    q = select(PriceItem).where(PriceItem.version_id.in_(cur))
    if material and material.strip():
        q = q.where(PriceItem.material == material)
    if supplier and supplier.strip():
        q = q.where(PriceItem.supplier == supplier)
    tokens = list(dict.fromkeys(t for t in (normalize(x) for x in _SPLIT.split(query or "")) if t))[:8]
    for tok in tokens:
        q = q.where(PriceItem.search_text.contains(tok, autoescape=True))
    rows = list(db.scalars(q.order_by(PriceItem.table_id, PriceItem.row_no).limit(600)).all())
    # 采购记录：同一物料、同一供应商买过很多次的，只出最近一次（几张采购记录表合在一起看），次数和价格区间另外带上
    ledger_keys = list({i.key for i in rows if i.price_date is not None})
    if ledger_keys:
        by_key: dict[str, list[Any]] = {}
        for b in _ledger_rows(db, me, ledger_keys, table_id):
            by_key.setdefault(b.key, []).append(b)
        latest = {max(g, key=lambda b: (b.price_date, b.tax_low is not None, b.row_no)).id for g in by_key.values()}
        keep = [i for i in rows if i.price_date is None or i.id in latest]
        missing = latest - {i.id for i in keep}
        if missing:
            keep.extend(db.scalars(select(PriceItem).where(PriceItem.id.in_(missing))).all())
        rows = keep
    # 名称里就有关键词的排前面；同样匹配的，有价格的、最近买过的排前面
    rows.sort(key=lambda i: (-sum(1 for t in tokens if t in normalize(i.name)), i.tax_low is None,
                             -(i.price_date.toordinal() if i.price_date else 0), i.row_no))
    return _hits(db, me, rows[:take])


def get(db: Session, me: CurrentUser, ids: list[int]) -> list[dict[str, Any]]:
    """按编号取几条价格（只给本公司的）。估算时用它重新从库里取价，不用模型说的数字。"""
    require_view(me)
    ids = [int(i) for i in dict.fromkeys(ids)]
    if not ids:
        return []
    table_ids = select(PriceTable.id).where(PriceTable.company_id == me.company_id)
    items = db.scalars(select(PriceItem).where(PriceItem.id.in_(ids), PriceItem.table_id.in_(table_ids))).all()
    return _hits(db, me, list(items))


def history(db: Session, me: CurrentUser, item_id: int) -> list[dict[str, Any]]:
    require_view(me)
    table_ids = select(PriceTable.id).where(PriceTable.company_id == me.company_id)
    item = db.scalar(select(PriceItem).where(PriceItem.id == item_id, PriceItem.table_id.in_(table_ids)))
    if item is None:
        raise ApiError.rule("PRICE_NOT_FOUND", "这条价格不存在")
    if item.price_date is not None:
        # 采购记录：每次采购一个点（各采购记录表合在一起）
        buys = db.execute(
            select(PriceItem.price_date, PriceItem.row_no, PriceItem.tax_low, PriceItem.tax_high, PriceTable.name)
            .join(PriceTable, PriceTable.id == PriceItem.table_id)
            .where(PriceTable.company_id == me.company_id, PriceItem.version_id == PriceTable.current_version_id,
                   PriceItem.price_date.is_not(None), PriceItem.key == item.key)).all()
        return [{"versionDate": b.price_date.isoformat(), "taxLow": num(b.tax_low), "taxHigh": num(b.tax_high),
                 "fileName": f"{b.name} 第 {b.row_no} 行"} for b in sorted(buys, key=lambda b: (b.price_date, b.row_no))]
    rows = db.execute(
        select(PriceVersion.version_date, PriceVersion.uploaded_at, PriceItem.tax_low, PriceItem.tax_high, PriceVersion.file_name)
        .join(PriceVersion, PriceVersion.id == PriceItem.version_id)
        .where(PriceItem.table_id == item.table_id, PriceItem.key == item.key)).all()
    return [{"versionDate": r.version_date.isoformat(), "taxLow": num(r.tax_low), "taxHigh": num(r.tax_high),
             "fileName": r.file_name} for r in sorted(rows, key=lambda r: (r.version_date, r.uploaded_at))]


def delete_table(db: Session, me: CurrentUser, table_id: uuid.UUID) -> None:
    require_manage(me)
    t = _table(db, me, table_id)
    versions = db.scalars(select(PriceVersion).where(PriceVersion.table_id == table_id)).all()
    keys = [v.file_key for v in versions]
    name = t.name
    db.execute(delete(PriceItem).where(PriceItem.table_id == table_id))
    for v in versions:
        db.delete(v)
    db.delete(t)
    db.commit()
    storage = _storage()
    for k in keys:
        try:
            storage.delete(k)
        except (OSError, ValueError):
            pass   # 文件已经不在就算了
    write_audit("price.delete", user=me, target_type="price_table", target_id=table_id,
                detail={"table": name, "versions": len(keys)})
