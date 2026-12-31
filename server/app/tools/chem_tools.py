"""化学品数据（chemical_info）和国家目录（hazard_lookup）。照搬老系统的说明和交回的样子。

- chemical_info：查 PubChem 的公开数据，并按 CAS 号对一下本地的《危险化学品目录》。出外网，只连公网，名称先隐去内部信息。
- hazard_lookup：查本地的国家目录（重点监管危险化工工艺、危险化学品目录、易制爆、易制毒），不联网。
  查到的原文进参考资料（可以引用），界面上出一张卡片；查不到就明说，不让模型凭记忆补。
"""
from __future__ import annotations

from typing import Any

from app.tools import hazard, lookups, outbound
from app.tools.base import ToolContext, ToolOutcome, arg_str, obj, string, tool
from app.tools.registry import Evidence


@tool(
    "chemical_info", label="化学品数据",
    description="查化学品的公开数据（PubChem）：CAS 号、分子式、沸点、闪点、蒸气压、密度、GHS 危险性说明，并判断是否列入《危险化学品目录》。"
                "名称请用英文名或 CAS 号（如 dichloromethane 或 75-09-2）。",
    schema=obj({"name": string("英文名或 CAS 号")}, "name"),
    config_key="chemical_info", read_only=True, slow=True,
)
def chemical_info(ctx: ToolContext, args: dict) -> ToolOutcome:
    name, _ = outbound.redact_for(ctx.db, ctx.me, arg_str(args, "name") or "")
    ctx.progress(0, 1, f"正在查 PubChem：{name[:40]}")
    try:
        info = lookups.pubchem_lookup(name)
    except lookups.LookupFailed:
        return ToolOutcome("PubChem 这次没连上（外网不通或对方没回应）。用已有的资料回答，并说明没能核对公开数据。",
                           summary="没连上", detail=name, failed=True)
    if info is None:
        return ToolOutcome(f"PubChem 里没查到「{name}」。换英文名或 CAS 号再试。", summary="没查到", detail=name, empty=True)
    haz = hazard.listed(ctx.db, info.cas) if info.cas is not None else None
    url = f"https://pubchem.ncbi.nlm.nih.gov/compound/{info.cid}"
    lines = [f"名称 {info.title}"]
    if info.cas is not None:
        lines.append(f"CAS {info.cas}")
    if info.formula is not None:
        lines.append(f"分子式 {info.formula}，分子量 {info.weight}")
    lines += [f"{k}：{'；'.join(v)}" for k, v in info.props.items()]
    if info.hazards:
        lines.append("GHS 危险性：" + "；".join(info.hazards))
    lines.append("列入本地《危险化学品目录》" if haz is True else "未在本地《危险化学品目录》中找到" if haz is False
                 else "本地《危险化学品目录》未导入，不判断是否危化品")
    text = "\n".join(lines)
    e = ctx.conv.add(f"chem{info.cid}", lambda n: Evidence(n, "web", f"PubChem：{info.title}", text, url=url, classification="Public"))
    card = {"kind": "chem", "n": e.n, "title": info.title, "cid": info.cid, "cas": info.cas, "formula": info.formula, "weight": info.weight,
            "props": info.props, "hazards": info.hazards, "pictograms": info.pictograms, "hazchem": haz, "url": url}
    return ToolOutcome(f"[{e.n}] 来自 PubChem 公开数据库（{url}）：\n{text}", summary=info.cas or info.title, detail=name,
                       cards=[card], sources=[e])


@tool(
    "hazard_lookup", label="查危险工艺和危化品",
    description="查国家公布的目录（本地数据，不联网）：① 重点监管危险化工工艺（18 类：加氢、氧化、硝化、聚合……），给出重点监控参数、安全控制的基本要求、宜采用的控制方式原文；"
                "② 危险化学品目录（2015 版）及分类信息表：是不是危化品、危险性类别、是否剧毒；③ 易制爆、易制毒。"
                "客户说了工艺或介质、问釜要配哪些安全控制时用。只引用查到的原文，查不到就说目录里没有。",
    schema=obj({
        "process": string("工艺或反应（如 催化加氢、硝基苯加氢制苯胺、乙烯聚合），不查工艺就省略"),
        "chemicals": {"type": "array", "maxItems": 10, "items": {"type": "string"},
                      "description": "介质的中文名、别名或 CAS 号（如 氢气、甲醇、75-09-2），不查就省略"},
    }),
    config_key="hazard_lookup", read_only=True,
)
def hazard_lookup(ctx: ToolContext, args: dict) -> ToolOutcome:
    process = arg_str(args, "process")
    raw = args.get("chemicals") if isinstance(args.get("chemicals"), list) else []
    names = list(dict.fromkeys(str(x).strip() for x in raw if x is not None and str(x).strip()))[:10]
    if not process and not names:
        return ToolOutcome("要给工艺（process）或介质（chemicals）至少一样。", summary="没给要查什么")
    cat = hazard.catalog(ctx.db)
    detail = " · ".join(x for x in [process or "", *names] if x)
    if not cat.processes and not cat.chemicals:
        return ToolOutcome("本地目录还没导入（重启后端会自动导入）。回答时说明没能核对国家目录。", summary="目录没导入", detail=detail)
    out: list[str] = []
    sources: list[Evidence] = []
    proc_cards: list[dict[str, Any]] = []
    if process:
        found = hazard.match_processes(process, cat.processes)
        if not found:
            out.append(f"「{process}」在重点监管危险化工工艺目录（18 类）里没有对得上的。目录里的工艺：{'、'.join(p.name for p in cat.processes)}。"
                       "不在目录里就不属于重点监管工艺，但仍要按反应风险评估；如果其实是其中某一类，换个说法再查。")
        for p in found:
            text = (f"{p.name}（反应类型：{p.reaction_type}；重点监控单元：{p.monitor_units}）\n"
                    f"重点监控工艺参数：{p.params}\n安全控制的基本要求：{p.requirements}\n宜采用的控制方式：{p.controls}\n"
                    f"工艺危险特点：{p.hazards}\n典型工艺：{p.typical}")
            e = ctx.conv.add(f"hzp{p.no}", lambda n, p=p, text=text: Evidence(
                n, "reg", f"重点监管危险化工工艺 · {p.name}", text, doc_category=p.source, classification="Public"))
            sources.append(e)
            out.append(f"[{e.n}] 来自《{p.source}》：\n{text}\n")
            proc_cards.append({"n": e.n, "no": p.no, "name": p.name, "reactionType": p.reaction_type, "monitorUnits": p.monitor_units,
                               "params": p.params, "requirements": p.requirements, "controls": p.controls, "hazards": p.hazards,
                               "typical": p.typical, "source": p.source, "edited": p.edited})
    chem_cards: list[dict[str, Any]] = []
    for name in names:
        r = hazard.lookup_chemical(ctx.db, name)
        main = next((x for x in r.rows if not x.sub), r.rows[0] if r.rows else None)
        ctl = list(dict.fromkeys(f"易制爆（名录 {c.no}）" if c.list == "yzb" else f"易制毒（{c.category}）" for c in r.controlled))
        if main is None and not ctl:
            near = f"（名字相近的：{'、'.join(x.name for x in r.suggest)}，确认是不是其中一个）" if r.suggest else ""
            out.append(f"「{name}」：《危险化学品目录（2015版）》里没有这个名称或 CAS 号{near}。没列入不等于没有危险，可以再用化学品数据（PubChem）查 GHS 分类。")
            chem_cards.append({"query": name, "found": False, "suggest": [x.name for x in r.suggest]})
            continue
        rows = [f"{'　' if x.sub else ''}{x.seq} {x.name}{f'（CAS {x.cas}）' if x.cas else ''}："
                f"{x.classes.replace(chr(10), '；') if x.classes else '—'}{'；剧毒' if x.toxic else ''}" for x in r.rows]
        body = ("列入《危险化学品目录（2015版）》：\n" + "\n".join(rows) if rows else "未列入《危险化学品目录（2015版）》")
        if ctl:
            body += f"\n另列入：{'、'.join(ctl)}"
        if main is not None and main.note:
            body += f"\n调整：{main.note}"
        title = main.name if main is not None else r.controlled[0].name
        key = main.key if main is not None else title
        ev = ctx.conv.add(f"hzc:{key}", lambda n, title=title, body=body: Evidence(
            n, "reg", f"危险化学品目录 · {title}", body,
            doc_category="危险化学品目录（2015版）及分类信息表；易制爆危险化学品名录（2017年版）；易制毒化学品分类和品种目录",
            classification="Public"))
        sources.append(ev)
        out.append(f"[{ev.n}] 「{name}」{body}\n")
        chem_cards.append({
            "query": name, "found": True, "n": ev.n, "name": title, "seq": main.seq if main is not None else None,
            "cas": (main.cas if main is not None and main.cas else None) or (r.controlled[0].cas if r.controlled else None),
            "aliases": main.aliases if main is not None else None, "toxic": main.toxic if main is not None else False,
            "listed": main is not None,
            "classes": [x for x in (main.classes if main is not None else "").split("\n") if x],
            "variants": [{"name": x.name, "classes": x.classes.replace("\n", "；")} for x in r.rows if x.sub],
            "controlled": ctl, "note": main.note if main is not None else None,
        })
    card = {"kind": "hazard", "processes": proc_cards, "chemicals": chem_cards}
    out.append("引用时写编号；条文按原文说，不要改写成更宽或更严的要求。我们产品有哪些对应配置，要从公司资料里查，查不到写「待确认」。")
    found_chems = sum(1 for c in chem_cards if c["found"])
    return ToolOutcome("".join(x + "\n" for x in out), summary=f"{len(proc_cards)} 类工艺 · {found_chems}/{len(names)} 种介质",
                       detail=detail, cards=[card], sources=sources)
