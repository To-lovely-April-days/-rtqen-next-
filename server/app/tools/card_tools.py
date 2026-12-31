"""在回答里显示卡片：组件（show_block）和表格（show_table）。照搬老系统的说明、限制和核对。

卡片数据只给界面（structuredContent.rtqen.cards），模型只看到一句「已显示」和核对结果。
卡片的样子以 web/src/lib/types.ts 的 ToolArtifact 为准：
- 组件 ``{kind:"block", block, title, note, data, draft, replaces}``
- 表格 ``{kind:"table", style, title, columns:[{label,type}], rows:[[…]], highlight, note, draft, replaces}``
``draft`` 是这张卡的编号；``replaces`` 是「这张是改过的，换掉编号是它的那一张」。
"""
from __future__ import annotations

import copy
import json
from typing import Any

from app.tools import blocks
from app.tools.base import ToolContext, ToolOutcome, arg_str, integer, obj, string, tool
from app.tools.blocks import clip, text_of

_BLOCK_DESCRIPTION = """
在回答里显示一个组件（排好版、可导出）。kind 选组件类型，data 按下面的格式给（ref 是依据编号，可省略）：
metrics {items:[{label,value,unit,note,ref}]}
callout {tone:结论|提示|注意|危险, title, text}
chart {type:bar|line|pie, categories:[…], series:[{name, values:[数字], type:bar|line, axis:left|right}], y_label, y2_label, source}
steps {items:[{title, detail, expect, ref}]}
timeline {items:[{date, title, status:done|now|todo|late, note}]}
checklist {items:[{text, note}]}
options {items:[{name, price, pros, cons, recommended:true|false}]}
formula {formula, vars:[{symbol,name,value,ref}], result:{expr:"1.25*16*1.0", value:"20.0 MPa"}, sketch:{shape:"cylinder", inner:"Di 1200 mm", wall:"δ 1.95 mm", length:"L 800 mm"}}（sketch 可选：算圆筒、管子壁厚时带上，界面画剖面示意；length 没有就不写）
flow {nodes:[{id,label,sub,highlight}], edges:[{from,to,label,dashed}]}
quote {items:[{text, ref, source}]}
datasheet {header:[{label,value}], sections:[{title, col_a, col_b, rows:[{name,a,b,unit,ref}]}]}
deviation {items:[{clause, requirement, response, type:无偏离|正偏离|负偏离, note}]}
window {items:[{name, unit, max, normal:[低,高], alarm:[低,高], design, ask, verdict}], conclusion}
fault_tree {symptom, causes:[{cause, likelihood:高|中|低, check, fix, cases}]}
risk_matrix {items:[{id, title, likelihood:1-5, severity:1-5, measure}]}
bom {items:[{level:0|1|2…, name, qty, material, drawing}]}
properties {substance, cas, condition, phase, items:[{name,value,unit}], source, note}
clause {standard, status:现行|废止|即将实施, title, clause, text, ref, applies, notes, related}
match {model, basis, items:[{need, required, offered, ok:yes|no|partial}]}
followups {items:[{task, owner, due, status:待办|进行中|已完成|客户方}]}
gantt {tasks:[{name, start:"2026-11-02", end:"2026-11-20", status:done|doing|plan|late, milestone:true|false}], today, conclusion}
化工图（只给结构化内容，图由系统按标准图例画、自动排版）：
pfd 工艺流程图 {units:[{id:"R-101", type:reactor|column|exchanger|heater|cooler|pump|compressor|tank|vessel|separator|filter|mixer|valve, label, params}],
    streams:[{id:"1", from:"R-101"（进料留空）, to:"E-101"（产品留空）, label, T:"80 ℃", P:"0.3 MPa", flow:数字, unit:"kg/h", phase, comp:{"组分":质量分率%}}]}
pid 管道仪表图 {project:"项目名（可省）", drawing_no:"图号（可省）", process:"工艺名，如 硝化（危险工艺按安全控制要求核对）",
    equipment:[{tag, type:reactor（搅拌釜）|microreactor（微通道 / 板式连续流反应器）|tubular（管式反应器、延时管）|mixer（静态混合器、淬灭混合器）|separator（分相器、卧式分离器）|vessel|tank|column|exchanger|pump|compressor|filter,
      label, material, op_t:"操作温度", op_p:"操作压力", design_t, design_p（不知道就不写）}],
    lines:[{id:"P-1001-50-A1"（介质代号-序号-管径，冷却水 CWS/CWR、蒸汽 LS、氮气 N 等公用工程用对应代号，从设备下方进、上方出）, from, to（来自上游 / 去下游时留空）,
      label:"一头留空时写去哪或从哪来，如 去火炬总管", size:"DN50", spec, utility:true（公用工程，按介质代号能认出来时可省）,
      valves:[{type:gate|globe|ball|check|control|on-off（切断阀，位号 XV）|safety|rupture（爆破片）|butterfly|needle, tag}]}],
    instruments:[{tag:"TIC-101", on:设备位号或管线号, location:field|panel|dcs（就地 / 控制室盘面 / DCS，不确定就省略）, service, range, signal_to:"TV-101"（几个用顿号隔开）}],
    interlocks:[{tag:"I-101", causes:["TZA-102"], effects:["XV-101","XV-102"]}]（联锁：触发的仪表 → 动作的阀）, notes:["补充说明，最多 3 条"]}
    （排版、走线由系统按流程顺序自动做；分相器第一条出料是轻相，第二条是重相；安全阀、爆破片的管线 from 写设备，to 写泄放去的设备或留空）
molecule {smiles, name, cas}（分子式、分子量由系统按 SMILES 算）
reaction {reactants:[{coef, formula, name}], products:[{coef, formula, name}], above:"催化剂", below:"80 ℃, 0.5 MPa", reversible:true|false, dH:"-92 kJ/mol"}（系统核对配平）
equipment 设备简图 {type:vertical_vessel|horizontal_vessel|column|tank|exchanger, diameter:毫米, length:切线长毫米, head:椭圆封头|平盖|锥底, support,
    nozzles:[{id:"N1", size:"DN50", flange:"PN16 RF", service:"进料", position:top|bottom|side|left|right, at:离下切线或左切线的距离毫米}]}
interlock 联锁因果表 {causes:[{id:"C1", tag:"LT-101", condition:"液位 ≥ 85%"}], effects:[{id:"E1", tag:"XV-101", action:"关闭进料阀"}], links:[{cause:"C1", effect:"E1"}], sil}
thermal 反应热安全评估 {reaction:"反应名", dH:反应热 kJ/mol, conc:限量反应物浓度 mol/L, density:反应液密度 kg/L, cp:比热 kJ/(kg·K)（或直接给 q:单位质量反应热 kJ/kg）,
    Tp:工艺温度 ℃, TD24:℃（没有实测就不写）, MTT:℃（敞口是沸点，密闭是设备允许最高温度）, accumulation:滴加时的最大累积度 0–1（不写就只算一次全投）,
    inputs:[{name, value, source:"用户给的|查的|假设"}]}（绝热温升、MTSR、Stoessel 等级由系统算）
"""

MAX_BLOCK_CHARS = 40_000


def _dump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@tool(
    "show_block", label="显示组件",
    description=_BLOCK_DESCRIPTION,
    schema=obj({
        "kind": {"type": "string", "enum": list(blocks.BLOCK_KINDS)},
        "title": string("组件标题（可省略）"),
        "data": {"type": "object", "description": "按 kind 对应的格式"},
        "note": string("组件下方一句说明，如数据来源（可省略）"),
    }, "kind", "data"),
    config_key="show_block", for_customers=True, private=("title", "data", "note"),
)
def show_block(ctx: ToolContext, args: dict) -> ToolOutcome:
    kind = arg_str(args, "kind") or ""
    title = arg_str(args, "title")
    block_detail = f"{kind} {title or ''}".strip()
    if kind not in blocks.BLOCK_KINDS:
        return ToolOutcome(f"没有「{kind}」这种组件。", summary="类型不对", detail=kind)
    if not isinstance(args.get("data"), dict):
        return ToolOutcome("data 要是一个对象，按 kind 对应的格式给。", summary="格式不对", detail=kind)
    data: dict = copy.deepcopy(args["data"])
    raw = _dump(data)
    if len(raw) > MAX_BLOCK_CHARS:
        return ToolOutcome("组件内容太长，没有显示。拆成几个小的（每个单独调用一次），或者只出最主要的部分、其余在回答里用文字说明。",
                           summary="太长", detail=kind, failed=True)

    conv = ctx.conv
    with conv.lock:
        turn = conv.turn
        # 不让一张图画了又画：一模一样的不再显示；管道仪表图、工艺流程图连着改太多次就拦住
        big = kind in ("pid", "pfd")
        tkey = blocks.title_key(kind, title or "")
        if kind + raw in turn.block_seen:
            return ToolOutcome("这个组件和刚才显示的一模一样，用户已经看到了，不要再显示。现在直接写回答。",
                               summary="和刚才的一样，没有重画", detail=block_detail, empty=True)
        # 图上的设备位号：和上一张一半以上对得上、名字也对得上，才算同一张图又画了一遍
        sig = blocks.block_signature(kind, data)
        prev = turn.block_last.get(kind)

        def same_block(one: str, other: str) -> bool:
            if one == other:
                return True
            floor = len(kind) + 1
            return len(one) > floor and len(other) > floor and (other in one or one in other)

        same_as_prev = (prev is not None and same_block(prev["title_key"], tkey)
                        and blocks.same_content(turn.block_sigs.get(kind), sig))
        chain = kind + "#again"
        # 兜底：同一张图连着画到第 6 次、一次回答里大图画到第 9 张才拦
        if big and (turn.block_draws.get(kind, 0) >= 8 or (same_as_prev and turn.block_draws.get(chain, 0) >= 5)):
            return ToolOutcome("这张图这次已经画过、也改过了，不再重画（用户看到的是最后显示的那张）。还想调整的地方写进回答里，请用户在图上直接改，或者下一句再提。现在直接写回答。",
                               summary="已经画过，不再重画", detail=block_detail, empty=True)

        checks: list[str] = []
        computed: list[float] = []
        if kind in ("quote", "clause"):     # 逐字引用：核对原文是否真在引用的依据里
            def evidence_text(n: int) -> str | None:
                e = conv.get(n)
                return e.text if e is not None else None

            blocks.check_quotes(kind, data, evidence_text, checks)
        if kind == "formula":               # 计算过程：系统重算一遍
            v = blocks.check_formula(data, checks)
            if v is not None:
                turn.computed.append(v)
                computed.append(v)
        blocks.chem_checks(kind, data, checks)

        turn.block_seen.add(kind + raw)
        turn.block_draws[kind] = turn.block_draws.get(kind, 0) + 1
        turn.block_draws[chain] = turn.block_draws.get(chain, 0) + 1 if same_as_prev else 1
        turn.block_sigs[kind] = sig
        # 上一张同类、同名的卡核对有问题，这张是改过的（或者同一张大图又画了一遍）：换掉上一张，回答里只留一张。
        # 名字或内容对不上的不换（一次出两张不同的图、两段不同的引用，都要留着）
        replaces: str | None = None
        if same_as_prev and prev is not None and (prev["flagged"] or big):
            replaces = prev["draft"]
            if prev["flagged"]:
                turn.block_fixes[kind] = turn.block_fixes.get(kind, 0) + 1
        card = {"kind": "block", "block": kind, "title": clip(title or "", 60), "note": clip(arg_str(args, "note") or "", 160),
                "data": data, "draft": ctx.call_id, "replaces": replaces}
        # 核对有问题：让模型接着改。这一版比上一版问题少了，就还让它改；一处没少，就不再重画、写进回答
        fixes = turn.block_fixes.get(kind, 0)
        last_issues = turn.block_issues.get(kind)
        can_fix = bool(checks) and fixes < blocks.MAX_BLOCK_FIXES and (fixes == 0 or last_issues is None or len(checks) < last_issues)
        turn.block_issues[kind] = len(checks)
        turn.block_last[kind] = {"draft": ctx.call_id, "flagged": can_fix, "title_key": tkey}

    found = "；".join(checks)
    if not checks:
        msg = "组件已显示给用户。回答里不用再把这部分内容写一遍。"
    elif can_fix:
        msg = f"组件已显示给用户。系统核对发现：{found}。只改这几处、其余内容原样带上，重新显示一次（新的会换掉这一张）；改不了的不要再画，在回答里说明。"
    else:
        msg = f"组件已显示给用户。系统核对还有：{found}。改过了这几点还在，再重画也是一样，不要再重画了：把这几点在回答里如实写出来。"
    summary = "核对有问题" if checks else ("已改好，换掉上一张" if replaces is not None else "已显示")
    return ToolOutcome(msg, summary=summary, detail=block_detail, cards=[card], computed=computed)


@tool(
    "show_table", label="生成表格",
    description="按场景排版显示一张表格（比价、涨跌、历史项目、方案对比、参数清单等）。用户看到的是排好版、能导出 Excel 的表。",
    schema=obj({
        "kind": {"type": "string", "enum": list(blocks.TABLE_STYLES)},
        "title": string("表格标题"),
        "columns": {
            "type": "array",
            "items": obj({
                "label": string("列名"),
                "type": {"type": "string", "enum": ["text", "number", "money", "percent", "delta", "status", "project",
                                                    "ref", "series", "mark"]},
            }, "label"),
        },
        "rows": {
            "type": "array", "description": "每行一个字符串数组，和 columns 一一对应；series 列写逗号分隔的数字",
            "items": {"type": "array", "items": {"type": "string"}},
        },
        "highlight": integer("compare：推荐方案所在的列号（从 0 起）"),
        "note": string("表格下方的一句说明，如数据来源"),
    }, "kind", "title", "columns", "rows"),
    config_key="show_table", for_customers=True, private=("title", "columns", "rows", "note"),
)
def show_table(ctx: ToolContext, args: dict) -> ToolOutcome:
    title = clip(arg_str(args, "title") or "", 60)
    style = arg_str(args, "kind")
    if style not in blocks.TABLE_STYLES:
        style = "plain"
    cols = [{"label": clip(text_of(c.get("label")), 30), "type": text_of(c.get("type")) or "text"}
            for c in blocks.objects(args.get("columns"))[:12]]
    raw_rows = args.get("rows") if isinstance(args.get("rows"), list) else []
    rows = [[clip(text_of(x), 200) for x in r[:len(cols)]] for r in raw_rows if isinstance(r, list)][:80]
    if not cols or not rows:
        return ToolOutcome("表格至少要有一列、一行。", summary="空的", detail=title)

    conv = ctx.conv
    with conv.lock:
        turn = conv.turn
        # 不让一张表出了又出（回答重写一遍时模型常把整张表再出一次）：一模一样的不再显示；同名的表最多改两次，后出的换掉先出的
        tkey = blocks.title_key("table", title)
        table_raw = "table|" + _dump(cols) + _dump(rows)
        # 每行开头三格：和上一张同名的表一半以上对得上，才算同一张表又出了一遍；对不上的是另一部分，两张都留
        sig = {"|".join(cells[:3]) for cells in rows}
        same = len(tkey) > 6 and tkey in turn.block_last and blocks.same_content(turn.block_sigs.get(tkey), sig)
        again = tkey + "#again"
        if table_raw in turn.block_seen:
            return ToolOutcome(f"表格「{title}」和刚才显示的一模一样，用户已经看到了，不要再出。现在直接写回答。",
                               summary="和刚才的一样，没有重出", detail=title, empty=True)
        if same and turn.block_draws.get(again, 0) >= 2:
            return ToolOutcome(f"表格「{title}」这次已经出过、也改过了，不再重出（用户看到的是最后显示的那张）。还要调整的写进回答里。现在直接写回答。",
                               summary="已经出过，不再重出", detail=title, empty=True)
        replaces = turn.block_last[tkey]["draft"] if same else None
        turn.block_seen.add(table_raw)
        turn.block_draws[again] = turn.block_draws.get(again, 0) + 1 if same else 1
        turn.block_sigs[tkey] = sig
        hv = args.get("highlight")
        highlight = hv if isinstance(hv, int) and not isinstance(hv, bool) and 0 <= hv < len(cols) else None
        card = {"kind": "table", "style": style, "title": title, "columns": cols, "rows": rows, "highlight": highlight,
                "note": clip(arg_str(args, "note") or "", 120), "draft": ctx.call_id, "replaces": replaces}
        turn.block_last[tkey] = {"draft": ctx.call_id, "flagged": False, "title_key": tkey}

    return ToolOutcome(f"表格「{title}」已显示给用户（{len(rows)} 行）。回答里不要再把这张表写一遍，说结论和要注意的地方就行。",
                       summary=f"{len(rows)} 行", detail=title, cards=[card])
