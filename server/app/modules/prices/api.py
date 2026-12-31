"""给工具那块用的两个入口。权限在这里面查：没有 price.view / price.manage 的人一条价格都拿不到（抛 403 ``PRICE_FORBIDDEN``）。

- ``search(db, user, query, limit=20)``：查价格库，返回的每条和 ``GET /api/prices/search`` 的一样（camelCase）。
- ``estimate(db, user, items)``：材料成本估算。**单价、小计、合计全部由系统按价格库重新取、重新算**，
  调用方（模型）给的任何价格数字都不看。

工具那边记操作记录时 ``action="qa.tool"``、``detail={"tool": "search_prices"}``（或 ``cost_estimate``），
价格库总览里「近 30 天助手查了几次」就是按这个数的。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.orm import Session

from app.core.deps import CurrentUser
from app.modules.prices import service, sheet
from app.modules.prices.sheet import num

MAX_LINES = 200


def can_view(user: CurrentUser) -> bool:
    """这个人能不能看采购价（工具清单里要不要出现查价格）。"""
    return service.can_view(user)


def search(db: Session, user: CurrentUser, query: str, limit: int = 20, *, supplier: str | None = None,
           material: str | None = None) -> list[dict[str, Any]]:
    """在价格库里查。每条有 id（估算时引用）、tableName、name、spec、supplier、model、priceUnit、
    taxLow / taxHigh / netLow / netHigh、taxDerived、leadTime、note、versionDate、stale、
    采购记录另有 priceDate、purchases、minTax、maxTax、firstDate、changePct。"""
    return service.search(db, user, query, None, material, supplier, limit)


def _text(v: Any, n: int) -> str:
    s = "" if v is None else str(v).strip()
    return s[:n]


def _qty(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _int(v: Any) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(str(v).strip())
    except ValueError:
        return None


def _dec(v: Any) -> Decimal | None:
    return None if v is None else Decimal(str(v))


def estimate(db: Session, user: CurrentUser, items: list[dict[str, Any]]) -> dict[str, Any]:
    """材料成本估算。``items`` 每项::

        {"name": "C276 板（筒体）", "spec": "δ12", "qty": 86, "qty_unit": "kg",
         "price_id": 123,            # 价格库里那一条的 id（search 结果里的）；查不到价格就不给
         "group": "主体材料", "note": "用量怎么估的", "ref": 3}   # ref 原样带回，给调用方对引用编号用

    键名写 ``qtyUnit`` / ``priceId`` 也认。返回::

        {"groups": [{"name", "subLow", "subHigh", "lines": [{"i", "name", "spec", "qty", "qtyUnit", "status", "why",
                     "ref", "priceId", "priceLow", "priceHigh", "priceUnit", "supplier", "subLow", "subHigh", "note"}]}],
         "total": {"taxLow", "taxHigh", "netLow", "netHigh"}, "priced": 算进去几项, "count": 一共几项,
         "oldest": 用到的最早的价格日期, "stale": 有没有可能过时的, "problems": ["名称：原因", …]}

    ``status``：ok / missing（没有价格）/ noqty（没有用量）/ unit（单位对不上）。只有 ok 的进合计。
    """
    service.require_view(user)
    lines_in = [x for x in (items or []) if isinstance(x, dict)][:MAX_LINES]
    ids = [i for i in (_int(x.get("price_id", x.get("priceId"))) for x in lines_in) if i is not None]
    hits = {h["id"]: h for h in service.get(db, user, ids)}   # 重新从库里取，不用调用方说的数字

    order: list[str] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for x in lines_in:
        g = _text(x.get("group"), 20) or "其他"
        if g not in grouped:
            grouped[g] = []
            order.append(g)
        grouped[g].append(x)

    tl = th = nl = nh = Decimal(0)
    priced = idx = 0
    oldest: str | None = None
    stale = False
    problems: list[str] = []
    groups: list[dict[str, Any]] = []
    for g in order:
        gl = gh = Decimal(0)
        lines: list[dict[str, Any]] = []
        for x in grouped[g]:
            idx += 1
            name = _text(x.get("name"), 60)
            qty = _qty(x.get("qty"))
            qty_unit = _text(x.get("qty_unit", x.get("qtyUnit")), 10)
            pid = _int(x.get("price_id", x.get("priceId")))
            hit = hits.get(pid) if pid is not None else None
            unit = hit["priceUnit"] if hit else None
            r = sheet.cost_line(qty, qty_unit, _dec(hit["taxLow"]) if hit else None, _dec(hit["taxHigh"]) if hit else None, unit)
            why = r.why
            if pid is not None and hit is None:
                why = f"价格编号 {pid} 在价格库里找不到"
            if r.status == "ok":
                rnet = sheet.cost_line(qty, qty_unit, _dec(hit["netLow"]), _dec(hit["netHigh"]), unit)
                priced += 1
                gl += r.sub_low
                gh += r.sub_high
                nl += rnet.sub_low or 0
                nh += rnet.sub_high or 0
                if oldest is None or hit["versionDate"] < oldest:
                    oldest = hit["versionDate"]
                stale = stale or bool(hit["stale"])
            else:
                problems.append(f"{name}：{why}")
            lines.append({
                "i": idx, "name": name, "spec": _text(x.get("spec"), 60), "qty": num(qty), "qtyUnit": qty_unit,
                "status": r.status, "why": why, "ref": x.get("ref") if hit else None, "priceId": pid if hit else None,
                "priceLow": hit["taxLow"] if hit else None, "priceHigh": hit["taxHigh"] if hit else None,
                "priceUnit": unit, "supplier": hit["supplier"] if hit else None,
                "subLow": num(r.sub_low), "subHigh": num(r.sub_high), "note": _text(x.get("note"), 80),
            })
        tl += gl
        th += gh
        groups.append({"name": g, "subLow": num(gl), "subHigh": num(gh), "lines": lines})
    two = Decimal("0.01")
    return {
        "groups": groups,
        "total": {"taxLow": num(tl), "taxHigh": num(th), "netLow": num(nl.quantize(two)), "netHigh": num(nh.quantize(two))},
        "priced": priced, "count": idx, "oldest": oldest, "stale": stale, "problems": problems,
    }
