"""卡片（组件、表格）的核对（照搬老系统 AssistantService.cs 里 show_block 那一段）。

模型只给结构化内容；能由系统算、能由系统核的，在这里算和核：
- 逐字引用（quote / clause）：原文是不是真在引用的依据里
- 计算书（formula）：按式子重算一遍
- 分子、反应式、工艺流程图、反应热评估：分子式分子量、配平、物料衡算、Stoessel 分级
- 管道仪表图（pid）：阀有没有接信号、位号重不重、危险工艺的安全控制画没画

核对结果写回 data 给界面显示，有问题的记进 ``checks`` 告诉模型。
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

from app.tools import chem, unitcalc

BLOCK_KINDS: tuple[str, ...] = (
    "metrics", "callout", "chart", "steps", "timeline", "checklist", "options", "formula", "flow", "quote",
    "datasheet", "deviation", "window", "fault_tree", "risk_matrix", "bom", "properties", "clause", "match",
    "followups", "gantt",
    "pfd", "pid", "molecule", "reaction", "equipment", "interlock", "thermal",
)

TABLE_STYLES: tuple[str, ...] = ("matrix", "trend", "projects", "compare", "spec", "plain")

# 同一种组件核对有问题时，最多让模型改几版（兜底）
MAX_BLOCK_FIXES = 4


def clip(s: Any, limit: int) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= limit else s[:limit] + "…"


def text_of(v: Any) -> str:
    """把模型给的值当文字用（和老系统 JsonNode.ToString 一个意思：数字照写，布尔写成 true/false）。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def objects(v: Any) -> list[dict]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


# ── 数字 ─────────────────────────────────────────────

_FULLWIDTH = str.maketrans({**{chr(0xFF10 + d): str(d) for d in range(10)}, "．": "."})
_ANY_NUMBER = re.compile(r"(?<![\d.])\d+(?:\.\d+)?")


def numbers(text: str) -> list[float]:
    """一段话里所有数字（全角转半角、去千分位）。"""
    s = (text or "").translate(_FULLWIDTH)
    s = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)
    return [round(float(m.group(0)), 6) for m in _ANY_NUMBER.finditer(s)]


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"-?\d[\d,]*(\.\d+)?", text_of(v))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _fmt2(v: float) -> str:
    """C# 的 0.##。"""
    return unitcalc.fmt(unitcalc._round_away(v, 2))


def _fmt3(v: float) -> str:
    """C# 的 0.###。"""
    return unitcalc.fmt(unitcalc._round_away(v, 3))


# ── 逐字引用 ─────────────────────────────────────────

_QUOTE_NOISE = re.compile(r"[\s「」『』\"'“”‘’…\.。，,、；;：:（）()\[\]【】]+")


def quote_match(quote: str, source: str) -> bool:
    """逐字引用的核对：去掉空白和常见标点差异后，引文要整段出现在依据原文里。"""

    def norm(s: str) -> str:
        return _QUOTE_NOISE.sub("", unicodedata.normalize("NFKC", s or "")).lower()

    q = norm(quote)
    return len(q) > 0 and q in norm(source)


def check_quotes(kind: str, data: dict, evidence_text: Any, checks: list[str]) -> None:
    """quote / clause：每条引文对一遍依据原文，结果写进 ``verified``（true / false / null 没法核）。

    ``evidence_text(n)`` 给出编号 n 的依据原文，没有这个编号返回 None。
    """
    items = objects(data.get("items")) if kind == "quote" else [data]
    for q in items:
        text = text_of(q.get("text"))
        ref = q.get("ref")
        n: int | None
        if isinstance(ref, int) and not isinstance(ref, bool):
            n = ref
        else:
            try:
                n = int(text_of(ref).strip().strip("[]"))
            except ValueError:
                n = None
        source = evidence_text(n) if n is not None else None
        ok = quote_match(text, source) if (source is not None and text) else None
        q["verified"] = ok
        if ok is False:
            checks.append(f"「{clip(text, 30)}」在 [{n}] 里没找到原文")


# ── 计算书 ───────────────────────────────────────────

def check_formula(data: dict, checks: list[str]) -> float | None:
    """formula：按 result.expr 重算，和 result.value 里写的数对一下。返回算出来的数（没法算返回 None）。"""
    res = data.get("result")
    if not isinstance(res, dict):
        return None
    expr = text_of(res.get("expr"))
    if not expr:
        return None
    try:
        v = unitcalc.evaluate(expr.replace("×", "*").replace("÷", "/").replace("·", "*"))
    except (unitcalc.CalcError, ArithmeticError, ValueError):
        res["checked"] = None
        return None
    stated_all = numbers(text_of(res.get("value")))
    stated = stated_all[0] if stated_all else 0.0
    ok = stated == 0 or abs(v - stated) <= max(1e-9, abs(v) * 0.005)
    res["checked"] = ok
    res["computed"] = unitcalc.fmt(v)
    if not ok:
        checks.append(f"计算结果写的是 {text_of(res.get('value'))}，按式子算是 {unitcalc.fmt(v)}")
    return v


# ── 化工组件 ─────────────────────────────────────────

def chem_checks(kind: str, data: dict, checks: list[str]) -> None:
    """化工组件的系统核对：SMILES 算分子式分子量、反应式配平、物料衡算、反应热分级。"""
    if kind == "molecule":
        smiles = text_of(data.get("smiles"))
        try:
            r = chem.from_smiles(smiles)
        except chem.ChemError as e:
            data["error"] = str(e)
            checks.append(f"SMILES「{clip(smiles, 60)}」有问题：{e}")
            return
        data["formula"] = r.formula
        data["weight"] = round(r.weight, 2)
        if r.charge != 0:
            data["charge"] = r.charge
        data.pop("error", None)
    elif kind == "reaction":
        def side(key: str) -> list[chem.Species]:
            return [chem.Species(_num(x.get("coef")) or 1.0, text_of(x.get("formula"))) for x in objects(data.get(key))]

        diff, error = chem.balance(side("reactants"), side("products"))
        if error is not None:
            data["balance"] = {"ok": None, "error": error}
            return
        assert diff is not None
        ok = not diff
        detail = "，".join(f"{k} 左边{'多' if v > 0 else '少'} {_fmt2(abs(v))}" for k, v in diff.items())
        data["balance"] = {"ok": ok, "detail": None if ok else detail}
        if not ok:
            checks.append(f"反应式没配平：{detail}")
    elif kind == "pid":
        pid_checks(data, checks)
    elif kind == "pfd":
        rows = objects(data.get("streams"))
        streams = [chem.Stream(text_of(x.get("id")), _none_if_empty(x.get("from")), _none_if_empty(x.get("to")),
                               _num(x.get("flow"))) for x in rows]
        unit_names: list[str] = []
        for x in rows:
            u = text_of(x.get("unit")).strip()
            if u and u not in unit_names:
                unit_names.append(u)
        if len(unit_names) > 1:
            data["balance"] = {"note": "物流的流量单位不一致，没做物料衡算"}
            return
        per, overall = chem.mass_balance(streams)
        every = per + ([overall] if overall else [])
        data["balance"] = {
            "items": [{"unit": u.unit, "in": round(u.inflow, 3), "out": round(u.outflow, 3), "ok": u.ok} for u in every],
            "flowUnit": unit_names[0] if unit_names else "",
        }
        for u in every:
            if not u.ok:
                checks.append(f"{u.unit} 物料不平：进 {_fmt3(u.inflow)}，出 {_fmt3(u.outflow)}")
    elif kind == "thermal":
        # 绝热温升、MTSR、等级都由系统按给的数算，模型写的不算数
        dtad = chem.adiabatic_rise(_num(data.get("dH")), _num(data.get("conc")), _num(data.get("density")),
                                   _num(data.get("cp")), _num(data.get("q")))
        tp = _num(data.get("Tp"))
        if dtad is None or tp is None:
            data["computed"] = {"error": "缺数据：要 Tp，和 cp 加上 q，或 cp 加上 dH、conc、density"}
            checks.append("反应热评估缺数据（Tp、cp，以及 q 或 dH + conc + density）")
            return
        mtt, td24 = _num(data.get("MTT")), _num(data.get("TD24"))
        acc = _num(data.get("accumulation"))
        if acc is not None and acc > 1:
            acc /= 100   # 写成了百分数
        batch = chem.mtsr(tp, dtad)
        cls = chem.stoessel_class(batch, mtt, td24)
        computed: dict[str, Any] = {
            "dTad": round(dtad, 1),
            "batch": {"mtsr": round(batch, 1), "class": cls, "text": chem.describe_class(cls)},
        }
        if acc is not None and acc < 1:
            semi = chem.mtsr(tp, dtad, acc)
            scls = chem.stoessel_class(semi, mtt, td24)
            computed["semi"] = {"accumulation": round(acc, 3), "mtsr": round(semi, 1), "class": scls,
                                "text": chem.describe_class(scls)}
        data["computed"] = computed
        if td24 is None:
            checks.append("没有 TD24：等级分不出来，回答里要写明需要做 DSC / ARC 测分解温度")


def _none_if_empty(v: Any) -> str | None:
    s = text_of(v).strip()
    return s or None


# ── 管道仪表图 ───────────────────────────────────────

_SPLIT = re.compile(r"[,，、;；/ ]+")
_PROCESSES = (
    ("硝化", "硝化|nitrat"), ("氯化", "氯化|chlorinat"), ("氟化", "氟化|fluorinat"), ("加氢", "加氢|氢化|hydrogenat"),
    ("重氮化", "重氮|diazo"), ("过氧化", "过氧化|peroxid"), ("磺化", "磺化|sulfonat"), ("氧化", "氧化|oxidat"),
    ("聚合", "聚合|polymeri"), ("烷基化", "烷基化|alkylat"),
)
_SHUTOFF = re.compile(r"^(XV|SDV|ESDV)")


def _s(v: Any) -> str:
    return text_of(v).strip()


def _targets(v: Any) -> list[str]:
    raw = ",".join(_s(x) for x in v) if isinstance(v, list) else _s(v)
    return [x.strip().upper() for x in _SPLIT.split(raw) if x.strip()]


def _fn(tag: str) -> str:
    m = re.match(r"[A-Za-z]+", tag.strip())
    return m.group(0).upper() if m else ""


def pid_checks(data: dict, checks: list[str]) -> None:
    eqs = []
    for e in objects(data.get("equipment")):
        tag = _s(e.get("tag")) or _s(e.get("id"))
        if tag:
            eqs.append((tag, _s(e.get("type")), _s(e.get("label"))))
    lines = objects(data.get("lines"))
    insts = [(_s(x.get("tag")), _s(x.get("on")), _targets(x.get("signal_to")))
             for x in objects(data.get("instruments")) if _s(x.get("tag"))]
    locks = [(_targets(x.get("causes")), _targets(x.get("effects"))) for x in objects(data.get("interlocks"))]
    valves = [(line, _s(v.get("type")).lower(), _s(v.get("tag")).upper())
              for line in lines for v in objects(line.get("valves"))]

    def actuated(v: tuple) -> bool:
        return bool(re.search("control|调节|on.?off|切断|开关|气动|电动", v[1])
                    or re.match("^(TV|FV|LV|PV|XV|SDV|ESDV|HV|FFV)", v[2]))

    def relief(v: tuple) -> bool:
        return bool(re.search("safety|relief|rupture|安全|泄放|爆破", v[1]) or re.match("^(PSV|PRV|RD|BD)", v[2]))

    def uniq(xs: list[str]) -> list[str]:
        seen: set[str] = set()
        return [x for x in xs if not (x in seen or seen.add(x))]

    signalled = {t for _, _, to in insts for t in to} | {t for _, effects in locks for t in effects}
    orphan = uniq([v[2] for v in valves if actuated(v) and v[2] and v[2] not in signalled])
    if orphan:
        checks.append(f"{'、'.join(orphan)} 是调节阀 / 切断阀，但没有仪表的 signal_to 或联锁 effects 接过来")
    valve_tags = {v[2] for v in valves if v[2]}
    ctrl = [tag for tag, _, to in insts
            if len(_fn(tag)) > 1 and "C" in _fn(tag)[1:] and not any(t in valve_tags for t in to)]
    if ctrl:
        checks.append(f"{'、'.join(ctrl)} 是控制仪表，signal_to 没写到图上有的阀")
    eq_tags = {e[0] for e in eqs}
    line_ids = {_s(line.get("id")) for line in lines if _s(line.get("id"))}
    lost = [f"{tag}（on {on}）" for tag, on, _ in insts if on and on not in eq_tags and on not in line_ids]
    if lost:
        checks.append(f"{'、'.join(lost)} 装的位置在图上找不到，on 要写设备位号或管线号")
    every = [t.upper() for t in [e[0] for e in eqs] + [i[0] for i in insts] + sorted(valve_tags)]
    dup = uniq([t for t in every if every.count(t) > 1])
    if dup:
        checks.append(f"位号重复：{'、'.join(dup)}")

    # 危险工艺：按《重点监管危险化工工艺目录》的安全控制要求看图上有没有画
    text = " ".join([_s(data.get("process")), _s(data.get("title"))] + [e[2] for e in eqs])
    proc = next((name for name, pattern in _PROCESSES if re.search(pattern, text, re.IGNORECASE)), None)
    if proc is None:
        return
    reactors = {e[0] for e in eqs if re.search("react|micro|tubular|反应|釜|延时|管式", f"{e[1]} {e[2]}", re.IGNORECASE)}
    if not reactors:
        return
    into = [line for line in lines if _s(line.get("to")) in reactors and text_of(line.get("utility")) != "true"]
    missing: list[str] = []
    t_alarm = [i for i in insts if i[1] in reactors and _fn(i[0]).startswith("T") and re.search("[AZ]", _fn(i[0])[1:])]
    if not t_alarm:
        missing.append("反应温度报警")
    elif not any("Z" in _fn(tag) or any(_SHUTOFF.match(t) for t in to)
                 or any(tag.upper() in causes for causes, _ in locks) for tag, _, to in t_alarm):
        missing.append("温度高高联锁（切断进料）")
    into_ids = {_s(line.get("id")) for line in into if _s(line.get("id"))}
    into_valves = [v for v in valves if any(v[0] is line for line in into)]
    into_valve_tags = {v[2] for v in into_valves}
    if not any(_fn(tag).startswith("F") and "C" in _fn(tag) and (on in into_ids or any(t in into_valve_tags for t in to))
               for tag, on, to in insts):
        missing.append("进料流量控制")
    if not any(_SHUTOFF.match(v[2]) for v in into_valves):
        missing.append("进料紧急切断阀")
    blob = " ".join([f"{_s(line.get('label'))} {_s(line.get('id'))}" for line in lines] + [f"{e[2]} {e[1]}" for e in eqs])
    if not re.search("淬灭|猝灭|quench|紧急冷却|急冷", blob, re.IGNORECASE):
        missing.append("紧急冷却或淬灭")
    if not any(relief(v) and _s(v[0].get("from")) in reactors for v in valves):
        missing.append("反应器安全泄放（安全阀或爆破片）")
    if missing:
        checks.append(f"这是{proc}工艺（列入重点监管危险化工工艺），图上没有：{'、'.join(missing)}。补上；确实不需要就在 notes 里写明原因")


# ── 是不是同一张卡又出了一遍 ─────────────────────────

_TITLE_NOISE = re.compile(r"[\s\W_]+", re.UNICODE)


def title_key(prefix: str, title: str) -> str:
    """去掉空白、标点、符号后的名字（比「是不是同一张」用）。"""
    return prefix + "|" + _TITLE_NOISE.sub("", title or "")


def same_content(before: set[str] | None, now: set[str]) -> bool:
    """和上一张一半以上对得上才算同一张（哪边是空的就不比，算同一张）。"""
    if not before or not now:
        return True
    return sum(1 for x in now if x in before) * 2 >= min(len(before), len(now))


def block_signature(kind: str, data: dict) -> set[str]:
    """图上的设备位号（管道仪表图、工艺流程图用它认是不是同一张图）。"""
    field = {"pid": "equipment", "pfd": "units"}.get(kind)
    if field is None:
        return set()
    out = set()
    for item in objects(data.get(field)):
        tag = (_s(item.get("tag")) or _s(item.get("id"))).upper()
        if tag:
            out.add(tag)
    return out
