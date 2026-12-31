"""查业务数据的四个工具：查价格（search_prices）、材料成本估算（cost_estimate）、查项目（query_projects）、看取值（list_catalog）。

照搬老系统的说明和交回的样子。数据在价格库、项目台账那两块，这里只认它们给工具留的入口（用到才引，那一块没装就说没接上）::

    app.modules.prices.api.search(db, user, query, limit, supplier=None) -> [价格行]   没有看采购价的权限抛 ApiError
    app.modules.prices.api.estimate(db, user, items) -> {"groups", "total", "priced", "count", "oldest", "stale", "problems"}
        items 每项 {"name", "spec", "qty", "qty_unit", "price_id", "group", "note", "ref"}；单价、小计由它按价格库重新取、重新算
    app.modules.prices.api.can_view(user) -> 这个人能不能看采购价（没有这个函数就看 price.view 权限）
    app.modules.projects.api.query_result(db, user, **filters) -> {"rows", "amountVisible", "amountFilterIgnored", "truncated"}
        （只有 query(db, user, **filters) -> [项目行] 也行）
    app.modules.projects.api.catalog(db, user, customer_contains="") -> {"deviceTypes", "customers", "docCategories"}
价格行、项目行的键名写 camelCase（taxLow）或下划线（tax_low）都认。

系统强制的规矩：
- 采购价只给有权限的人：没有权限的人工具清单里就没有这两个工具，调用时再查一遍。
- 估算表里的单价、小计、合计都是系统按价格库算的：模型只给「哪一项、用多少、引用哪条价格的编号」，它写的任何价格数字都不看；
  合计在这里按各行的小计再加一遍，不用别处给的总数。
- 项目台账不整张给：一个条件都没有就不查；客户名单要先给名字里的几个字。合同金额只给有权限的人（台账那块裁）。
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.core.audit import write_audit
from app.core.errors import ApiError
from app.tools import files
from app.tools.base import ToolContext, ToolOutcome, arg_float, arg_int, arg_str, integer, number, obj, string, tool
from app.tools.blocks import clip
from app.tools.registry import Evidence

PRICE_VIEW = "price.view"
PROJECT_SEARCH = "project.search"
CHAT_LIMIT = 20

_prices_override: Any = None
_projects_override: Any = None


def install(*, prices: Any = None, projects: Any = None) -> None:
    """换掉价格库、项目台账那两块的入口（测试用）。"""
    global _prices_override, _projects_override
    if prices is not None:
        _prices_override = prices
    if projects is not None:
        _projects_override = projects


def reset() -> None:
    global _prices_override, _projects_override
    _prices_override = _projects_override = None


def prices_api() -> Any | None:
    if _prices_override is not None:
        return _prices_override
    try:
        from app.modules.prices import api
    except ImportError:
        return None
    return api


def projects_api() -> Any | None:
    if _projects_override is not None:
        return _projects_override
    try:
        from app.modules.projects import api
    except ImportError:
        return None
    return api


def _g(row: Any, *names: str) -> Any:
    """取一个字段：camelCase、下划线两种键名都认，对象的属性也认。"""
    for n in names:
        v = row.get(n) if isinstance(row, dict) else getattr(row, n, None)
        if v is not None:
            return v
    return None


def _dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def money(low: Any, high: Any = None) -> str:
    """金额怎么写（老系统 Money）：100 以上不带小数，以下最多两位；有高低两个数写成区间。"""
    lo, hi = _dec(low), _dec(high)
    if lo is None:
        return "—"

    def f(v: Decimal) -> str:
        if v >= 100:
            return f"{v.quantize(Decimal(1), rounding=ROUND_HALF_UP):,}"
        s = f"{v.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,}"
        return s.rstrip("0").rstrip(".") if "." in s else s

    return f(lo) if hi is None or hi == lo else f"{f(lo)}–{f(hi)}"


def _date(v: Any) -> str:
    return str(v)[:10] if v is not None else ""


# ── 价格 ─────────────────────────────────────────────

def can_view_prices(me: Any, db: Any = None) -> bool:
    api = prices_api()
    checker = getattr(api, "can_view", None) if api is not None else None
    if callable(checker):
        try:
            return bool(checker(me))
        except Exception:  # noqa: BLE001 查不了就按没有权限
            return False
    return me.has(PRICE_VIEW)


def _price_tools_on(me: Any, db: Any) -> bool:
    return prices_api() is not None and can_view_prices(me, db)


def _audit_tool(ctx: ToolContext, tool_name: str, **more: Any) -> None:
    # 价格库总览里「近 30 天助手查了几次」按这个数
    ctx.db.commit()
    write_audit("qa.tool", user=ctx.me, target_type="qa_session", target_id=str(ctx.session_id), detail={"tool": tool_name, **more})


@tool(
    "search_prices", label="查价格",
    description="在公司价格库（采购进价）里查价格：原材料（管、棒、板、封头、焊材）、标准件（接头、阀门）、仪表等。"
                "返回含税 / 未税单价、计价单位、供应商、型号、货期和价格表版本，带编号；cost_estimate 要引用这些编号。",
    schema=obj({
        "query": string("材质 + 品名 + 规格，如「C276 板」「316L 管 φ25」「1/4 卡套直通」"),
        "supplier": string("只看某家供应商（可不填）"),
    }, "query"),
    allowed=_price_tools_on, config_key="search_prices", read_only=True,
)
def search_prices(ctx: ToolContext, args: dict) -> ToolOutcome:
    api = prices_api()
    if api is None:
        return ToolOutcome("价格库这一块现在用不了（还没接上）。在回答里说明没能查价格库。", summary="用不了", failed=True)
    if not can_view_prices(ctx.me, ctx.db):
        ctx.db.rollback()
        write_audit("tool.denied", "Denied", user=ctx.me, target_type="tool", target_id="search_prices")
        return ToolOutcome("当前用户没有查看采购价格的权限。", summary="无权限")
    query = arg_str(args, "query") or files.question_of(ctx)
    supplier = arg_str(args, "supplier")
    try:
        hits = list(api.search(ctx.db, ctx.me, query, 12, supplier=supplier) or [])
    except TypeError:
        # 那一块的 search 不收 supplier：查出来再按供应商筛
        hits = list(api.search(ctx.db, ctx.me, query, 12) or [])
        if supplier:
            hits = [h for h in hits if supplier.lower() in str(_g(h, "supplier") or "").lower()]
    _audit_tool(ctx, "search_prices", query=clip(query, 100), hits=len(hits))
    if not hits:
        return ToolOutcome(f"价格库里没有查到「{query}」。可以换个说法（材质 + 品名，如「316L 管」），或者告诉用户价格库里没有这一项、需要找采购询价。",
                           summary="没查到", detail=query, empty=True)
    out: list[str] = []
    sources: list[Evidence] = []
    for h in hits:
        tax_low, tax_high = _g(h, "taxLow", "tax_low"), _g(h, "taxHigh", "tax_high")
        net_low, net_high = _g(h, "netLow", "net_low"), _g(h, "netHigh", "net_high")
        if tax_low is None:
            price = "没有价格"
        else:
            price = (f"含税 {money(tax_low, tax_high)} 元" + (f"，未税 {money(net_low, net_high)} 元" if net_low is not None else "")
                     + ("（含税价是按未税推算的）" if _g(h, "taxDerived", "tax_derived") else ""))
        name, spec = str(_g(h, "name") or ""), _g(h, "spec")
        table, row_no = str(_g(h, "tableName", "table_name") or ""), _g(h, "rowNo", "row_no")
        stale = " · 可能过时" if _g(h, "stale") else ""
        price_date, purchases = _g(h, "priceDate", "price_date"), int(_g(h, "purchases") or 0)
        parts: list[str | None] = [
            f"名称：{name}", f"规格：{spec}" if spec else None,
            f"供应商：{_g(h, 'supplier')}" if _g(h, "supplier") else None,
            f"型号：{_g(h, 'model')}" if _g(h, "model") else None,
            f"{price}（计价单位 {_g(h, 'priceUnit', 'price_unit') or '未注明'}）",
            f"货期：{_g(h, 'leadTime', 'lead_time')}" if _g(h, "leadTime", "lead_time") else None,
            f"备注：{_g(h, 'note')}" if _g(h, "note") else None,
        ]
        row_text = f"第 {row_no} 行" if row_no is not None else ""
        if price_date is not None:
            line = f"最近一次采购：{_date(price_date)}"
            if purchases > 1:
                line += f"；{_date(_g(h, 'firstDate', 'first_date'))} 以来共采购 {purchases} 次，含税 {money(_g(h, 'minTax', 'min_tax'), _g(h, 'maxTax', 'max_tax'))} 元"
                change = _dec(_g(h, "changePct", "change_pct"))
                if change is not None and change != 0:
                    line += f"，比上一次{'涨' if change > 0 else '降'} {abs(change).normalize():f}%"
            else:
                line += "；只采购过这一次"
            parts += [line, f"来源：采购记录「{table}」{row_text}{stale}"]
        else:
            parts.append(f"来源：{table} {row_text} · 版本 {_date(_g(h, 'versionDate', 'version_date'))}{stale}")
        text = "；".join(p for p in parts if p)
        pid = _g(h, "id")
        e = ctx.conv.add(f"price:{pid}", lambda n, name=name, spec=spec, table=table, text=text, h=h, pid=pid: Evidence(
            n, "price", f"{table} · {name}{' ' + str(spec) if spec else ''}", text,
            section=str(_g(h, "supplier")) if _g(h, "supplier") else None, classification="Confidential", price_id=pid))
        sources.append(e)
        out.append(f"[{e.n}] {text}")
    return ToolOutcome("".join(x + "\n" for x in out), summary=f"{len(hits)} 条", detail=query, sources=sources)


@tool(
    "cost_estimate", label="材料成本估算",
    description="材料成本估算：列出一台设备要用的材料和零件、各自用量，并引用 search_prices 查到的价格编号。"
                "系统按价格库计算小计和合计，显示成估算表。只算材料，不含人工、加工和利润。",
    schema=obj({
        "title": string("如「材料成本估算 · 50L 加氢釜」"),
        "subtitle": string("主要条件，如「C276 · 16 MPa / 250℃」"),
        "groups": {"type": "array", "items": obj({
            "name": string("大类，如 主体材料、阀门与管件、仪表与配件"),
            "lines": {"type": "array", "items": obj({
                "name": string("材料或零件，如「C276 板（筒体）」"),
                "spec": string("规格"),
                "qty": number("用量，按价格的计价单位"),
                "qty_unit": string("用量单位，如 kg、米、个"),
                "price_ref": integer("search_prices 结果里的编号；查不到价格就不填"),
                "note": string("用量怎么估的，一句话"),
            }, "name", "qty", "qty_unit")},
        }, "name", "lines")},
    }, "title", "groups"),
    allowed=_price_tools_on, config_key="search_prices",
)
def cost_estimate(ctx: ToolContext, args: dict) -> ToolOutcome:
    api = prices_api()
    if api is None:
        return ToolOutcome("价格库这一块现在用不了（还没接上）。在回答里说明没能估算。", summary="用不了", failed=True)
    if not can_view_prices(ctx.me, ctx.db):
        ctx.db.rollback()
        write_audit("tool.denied", "Denied", user=ctx.me, target_type="tool", target_id="cost_estimate")
        return ToolOutcome("当前用户没有查看采购价格的权限。", summary="无权限")
    title = clip(arg_str(args, "title") or "材料成本估算", 60)
    items: list[dict[str, Any]] = []
    wrong_refs: dict[int, int] = {}          # 第几项（按交来的先后）→ 模型写的、不是这次查到的价格的编号
    for g in args.get("groups") if isinstance(args.get("groups"), list) else []:
        if not isinstance(g, dict):
            continue
        group = clip(str(g.get("name") or "其他"), 20)
        for line in g.get("lines") if isinstance(g.get("lines"), list) else []:
            if not isinstance(line, dict):
                continue
            ref = line.get("price_ref")
            ref = ref if isinstance(ref, int) and not isinstance(ref, bool) else None
            # 编号 → 价格库里的那一条（只认这条对话里 search_prices 查到的；价格由价格库那块重新取，不用模型说的数字）
            ev = ctx.conv.get(ref) if ref is not None else None
            price_id = ev.price_id if ev is not None and ev.kind == "price" else None
            if ref is not None and price_id is None:
                wrong_refs[len(items)] = ref
            items.append({"name": clip(str(line.get("name") or ""), 60), "spec": clip(str(line.get("spec") or ""), 60),
                          "qty": line.get("qty"), "qty_unit": clip(str(line.get("qty_unit") or ""), 10),
                          "price_id": price_id, "group": group, "note": clip(str(line.get("note") or ""), 80),
                          "ref": ref if price_id is not None else None})
    if not items:
        return ToolOutcome("估算表是空的，至少要列一项。", summary="空的", detail=title)
    r = api.estimate(ctx.db, ctx.me, items)
    if not isinstance(r, dict):
        raise ApiError.rule("PRICE_ESTIMATE", "价格库这次没能算出估算表")
    groups = [g for g in (r.get("groups") or []) if isinstance(g, dict)]
    # 估算表里的行是按大类归拢过的：算出归拢以后第几行是交来的第几项，好把「编号不对」的原因写回对应的那一行
    by_group: dict[str, list[int]] = {}
    for i, it in enumerate(items):
        by_group.setdefault(it["group"], []).append(i)
    original = [i for idxs in by_group.values() for i in idxs]
    # 合计按各行的小计再加一遍（只算有价格、单位对得上的行）
    total_low = total_high = Decimal(0)
    priced = count = 0
    problems: list[str] = []
    for g in groups:
        group_low = group_high = Decimal(0)
        for line in g.get("lines") or []:
            if not isinstance(line, dict):
                continue
            idx = original[count] if count < len(original) else -1
            count += 1
            if idx in wrong_refs and line.get("status") != "ok":
                line["why"] = f"编号 [{wrong_refs[idx]}] 不是这次查到的价格"
            lo, hi = _dec(line.get("subLow")), _dec(line.get("subHigh"))
            if line.get("status") == "ok" and lo is not None:
                priced += 1
                group_low += lo
                group_high += hi if hi is not None else lo
            else:
                problems.append(f"{line.get('name')}：{line.get('why')}")
        g["subLow"], g["subHigh"] = float(group_low), float(group_high)
        total_low += group_low
        total_high += group_high
    given = r.get("total") if isinstance(r.get("total"), dict) else {}
    net_low, net_high = _dec(given.get("netLow")) or Decimal(0), _dec(given.get("netHigh")) or Decimal(0)
    oldest, stale = r.get("oldest"), bool(r.get("stale"))
    card = {"kind": "estimate", "title": title, "subtitle": clip(arg_str(args, "subtitle") or "", 60), "groups": groups,
            "total": {"taxLow": float(total_low), "taxHigh": float(total_high), "netLow": float(round(net_low, 2)), "netHigh": float(round(net_high, 2))},
            "priced": priced, "count": count, "oldest": _date(oldest) or None, "stale": stale}
    _audit_tool(ctx, "cost_estimate", lines=count, priced=priced)
    text = f"估算表已显示给用户：材料合计含税 {money(total_low, total_high)} 元（未税 {money(round(net_low, 2), round(net_high, 2))} 元），{count} 项里算了 {priced} 项。"
    if problems:
        text += f"\n没算进去的：{'；'.join(problems)}。单位对不上的请改用计价单位重新调用 cost_estimate；没有价格的在回答里说明需要询价。"
    if stale:
        text += f"\n用到的价格表里有可能过时的（最早 {_date(oldest)[:7]}），提醒用户找采购确认。"
    text += "\n回答里不用把表再写一遍，说结论、主要构成和没算进去的项；写明只含材料成本，不含人工、加工和利润。"
    computed = [float(total_low), float(total_high)]
    return ToolOutcome(text, summary=f"{priced}/{count} 项有价格", detail=title, cards=[card], computed=computed)


# ── 项目台账 ─────────────────────────────────────────

_STATUS_WORDS = {"inprogress": "进行中", "delivered": "已交付", "closed": "已关闭"}


def ledger_text(p: Any, amount_visible: bool) -> str:
    """一个项目写成一行给模型看（老系统 LedgerText）。"""
    parts = [f"项目编号 {_g(p, 'projectNo', 'project_no')}", f"客户 {_g(p, 'customerName', 'customer_name')}",
             f"年份 {_g(p, 'year')}", f"设备类型 {_g(p, 'deviceType', 'device_type')}"]
    model = str(_g(p, "deviceModel", "device_model") or "").strip()
    if model:
        parts.append(f"型号 {model}")
    spec = str(_g(p, "specParams", "spec_params") or "").strip()
    if spec:
        parts.append(f"规模参数 {spec}")
    status = _g(p, "deliveryStatus", "delivery_status")
    if status is not None:
        parts.append(f"交付状态 {_STATUS_WORDS.get(str(status).lower(), str(status))}")
    if amount_visible:
        amount = _dec(_g(p, "contractAmount", "contract_amount"))
        parts.append("合同金额 未登记" if amount is None else f"合同金额 {amount.quantize(Decimal('0.01')).normalize():f}（台账原值）")
    owner = str(_g(p, "ownerName", "owner_name") or "").strip()
    if owner:
        parts.append(f"负责人 {owner}")
    return "；".join(parts)


def _can_projects(me: Any, db: Any) -> bool:
    return projects_api() is not None and me.has(PROJECT_SEARCH)


@tool(
    "query_projects", label="查项目",
    description="查公司项目台账：做过哪些项目、客户、年份、设备类型、型号、规模参数、交付状态、合同金额（有权限才返回金额）。"
                "至少给一个条件，可组合，一次最多返回 20 个；返回每条带编号 [n]。"
                "不提供整张台账：用户要全部项目或全部客户的清单时，说明只能按客户、设备、关键词查，不要换着条件拼出全部。",
    schema=obj({
        "customer": string("客户名称（包含即可）"),
        "device_type": string("设备类型（包含即可），如 反应釜、高压釜"),
        "keyword": string("在项目编号、型号、规模参数里找的关键词，如 20L、10MPa、哈氏合金"),
        "year_from": integer("起始年份"),
        "year_to": integer("截止年份"),
        "delivery_status": string("交付状态：InProgress（进行中）/ Delivered（已交付）/ Closed（已关闭）"),
        "amount_min": number("合同金额下限"),
        "amount_max": number("合同金额上限"),
        "limit": integer("最多返回几条，默认 20，最多 20"),
    }),
    allowed=_can_projects, read_only=True,
)
def query_projects(ctx: ToolContext, args: dict) -> ToolOutcome:
    api = projects_api()
    if api is None:
        return ToolOutcome("项目台账这一块现在用不了（还没接上）。在回答里说明没能查台账。", summary="用不了", failed=True)
    if not ctx.me.has(PROJECT_SEARCH):
        return ToolOutcome("当前用户没有查项目台账的权限。", summary="无权限")
    limit = max(1, min(CHAT_LIMIT, arg_int(args, "limit") or CHAT_LIMIT))
    filters: dict[str, Any] = {
        "customer": arg_str(args, "customer"), "device_type": arg_str(args, "device_type"), "keyword": arg_str(args, "keyword"),
        "year_from": arg_int(args, "year_from"), "year_to": arg_int(args, "year_to"),
        "delivery_status": arg_str(args, "delivery_status"),
        "amount_min": arg_float(args, "amount_min"), "amount_max": arg_float(args, "amount_max"),
    }
    filters = {k: v for k, v in filters.items() if v is not None}
    detail = " · ".join(f"{v}" for v in filters.values())
    if not filters:
        return ToolOutcome("没有给条件，不查整张台账。从用户的问题里取客户、设备类型、年份或关键词再查；问题里确实没有的，请用户说明要查哪个客户或哪类设备。",
                           summary="要先给条件", empty=True)
    full = getattr(api, "query_result", None)
    if callable(full):
        r = full(ctx.db, ctx.me, limit=limit, **filters)
        rows = list(r.get("rows") or [])
        amount_visible = bool(r.get("amountVisible"))
        amount_ignored = bool(r.get("amountFilterIgnored"))
    else:
        rows = list(api.query(ctx.db, ctx.me, limit=limit, **filters) or [])
        amount_visible = any(_g(p, "contractAmount", "contract_amount") is not None for p in rows)
        amount_ignored = False
    rows = rows[:limit]
    if not rows:
        return ToolOutcome("台账里没有符合这些条件的项目。可以放宽条件（比如只留设备类型或关键词）再查。", summary="0 个项目", detail=detail, empty=True)
    head = (f"共 {len(rows)} 个项目{f'（最多列 {limit} 个，可能还有，请用户加条件缩小）' if len(rows) >= limit else ''}。"
            + ("" if amount_visible else "当前用户无权查看合同金额。") + ("金额条件因无权限已忽略。" if amount_ignored else ""))
    out = [head]
    sources: list[Evidence] = []
    for p in rows:
        text = ledger_text(p, amount_visible)
        no = str(_g(p, "projectNo", "project_no") or "")
        e = ctx.conv.add(f"p{no}", lambda n, p=p, no=no, text=text: Evidence(
            n, "ledger", f"{no} · {_g(p, 'customerName', 'customer_name')}", text, project_no=no,
            classification="Confidential" if amount_visible else "Internal"))
        sources.append(e)
        out.append(f"[{e.n}] {text}")
    return ToolOutcome("".join(x + "\n" for x in out), summary=f"{len(rows)} 个项目", detail=detail, sources=sources)


def _can_catalog(me: Any, db: Any) -> bool:
    from app.tools import access

    return projects_api() is not None and (me.has(PROJECT_SEARCH) or access.can_search(me))


@tool(
    "list_catalog", label="看取值",
    description="看资料库和台账里有哪些取值：文档类别、设备类型、客户名称。不确定该填什么条件时先看一眼。",
    schema=obj({
        "field": {"type": "string", "enum": ["doc_category", "device_type", "customer"]},
        "contains": string("查客户名称时必填：名称里的几个字（至少 2 个字），如 化工、华东"),
    }, "field"),
    allowed=_can_catalog, read_only=True,
)
def list_catalog(ctx: ToolContext, args: dict) -> ToolOutcome:
    api = projects_api()
    if api is None:
        return ToolOutcome("项目台账这一块现在用不了（还没接上）。", summary="用不了", failed=True)
    field = arg_str(args, "field") or "doc_category"
    # 客户名单不整份给：只按名称里的几个字找
    part = (arg_str(args, "contains") or "").strip()
    if field == "customer" and len(part) < 2:
        return ToolOutcome("客户名单不整份列出。请在 contains 里填客户名称中的至少 2 个字再查。", summary="要先给客户名称", detail=field, empty=True)
    try:
        cat = api.catalog(ctx.db, ctx.me, customer_contains=part if field == "customer" else "")
    except TypeError:
        cat = api.catalog(ctx.db, ctx.me)
    cat = cat if isinstance(cat, dict) else {}
    can_ledger = ctx.me.has(PROJECT_SEARCH)
    values: list[str] = []
    if field == "device_type" and can_ledger:
        values = [str(v) for v in (_g(cat, "deviceTypes", "device_types", "device_type") or [])][:200]
    elif field == "customer" and can_ledger:
        values = [str(v) for v in (_g(cat, "customers", "customer") or []) if part in str(v)][:CHAT_LIMIT]
    elif field == "doc_category":
        values = [str(v) for v in (_g(cat, "docCategories", "doc_categories", "doc_category") or [])]
    return ToolOutcome("没有可列的取值（或无权限）。" if not values else "、".join(values), summary=f"{len(values)} 项", detail=field)
