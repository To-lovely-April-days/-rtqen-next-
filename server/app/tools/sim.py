"""流程模拟（DWSIM）：模型交来的流程描述 → 校验 → 一串 DWSIM 调用 → 取结果（照搬老系统 ProcessSim.cs / ProcessSimRunner.cs）。

流程描述里的单位按工程习惯：温度 ℃、压力 MPa（表压）、质量流量 kg/h、摩尔流量 kmol/h、热负荷 kW、压降 MPa；
交给 DWSIM 时都换成它要的 SI（K、Pa、kg/s、mol/s）。第一版支持的设备见 ``TYPES``，不支持循环（回流、循环气）和精馏塔。
每次都是新建、算完就关（无状态）；「换条件再算」就是再跑一次。
"""
from __future__ import annotations

import base64
import io
import os
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable
from xml.etree import ElementTree

from app.tools import services

# DWSIM 类型 → (中文名, 进口最少, 进口最多, 出口最少, 出口最多, 能量流接在哪一侧：feed 进 / product 出 / None 不要)
TYPES: dict[str, tuple[str, int, int, int, int, str | None]] = {
    "Mixer": ("混合器", 2, 6, 1, 1, None),
    "Splitter": ("分流器", 1, 1, 2, 3, None),
    "Heater": ("加热器", 1, 1, 1, 1, "feed"),
    "Cooler": ("冷却器", 1, 1, 1, 1, "product"),
    "Pump": ("泵", 1, 1, 1, 1, "feed"),
    "Compressor": ("压缩机", 1, 1, 1, 1, "feed"),
    "Valve": ("阀", 1, 1, 1, 1, None),
    "Vessel": ("气液分离罐（闪蒸）", 1, 3, 1, 2, None),
    "ConversionReactor": ("转化反应器", 1, 3, 1, 2, "product"),
}
_TYPE_KEYS = {k.lower(): k for k in TYPES}
ATM = 101325.0


def pfd_type(t: str) -> str:
    """流程图组件（pfd）里的设备类型。"""
    return {"mixer": "mixer", "splitter": "mixer", "heater": "heater", "cooler": "cooler", "pump": "pump",
            "compressor": "compressor", "valve": "valve", "vessel": "separator", "conversionreactor": "reactor"}.get(t.lower(), "vessel")


@dataclass
class Feed:
    id: str
    label: str
    t_c: float
    p_mpa_g: float
    mass_kg_h: float | None
    mole_kmol_h: float | None
    comp: dict[str, float]


@dataclass
class Unit:
    id: str
    type: str
    label: str
    ins: list[str]
    outs: list[str]
    raw: dict[str, Any]


@dataclass
class Reaction:
    name: str
    stoich: dict[str, float]
    base: str
    conversion: str
    phase: str


@dataclass
class Spec:
    title: str
    compounds: list[str]
    package: str
    reactions: list[Reaction]
    feeds: list[Feed]
    units: list[Unit]


@dataclass
class Call:
    """一步 DWSIM 调用：工具名、参数、出错时告诉模型是哪一步。"""

    tool: str
    args: dict[str, Any]
    what: str


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None or isinstance(v, (dict, list)):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().rstrip("%"))
    except ValueError:
        return None


def _str(v: Any) -> str:
    if v is None or isinstance(v, (dict, list)):
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v).strip()


def _map(v: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    if isinstance(v, dict):
        for k, x in v.items():
            n = _num(x)
            if n is not None:
                out[str(k).strip()] = n
    return out


def _ids(v: Any) -> list[str]:
    if isinstance(v, list):
        return [s for s in (_str(x) for x in v) if s]
    s = _str(v)
    return [s] if s else []


def _has(names: list[str], name: str) -> bool:
    low = name.lower()
    return any(n.lower() == low for n in names)


def _get_ci(d: dict[str, float], key: str) -> float | None:
    low = key.lower()
    return next((v for k, v in d.items() if k.lower() == low), None)


def parse(a: dict[str, Any]) -> tuple[Spec | None, list[str]]:
    """读模型交来的流程描述，并把所有问题一次列出来（模型改起来省事）。"""
    errors: list[str] = []
    compounds = _ids(a.get("compounds"))
    if not compounds:
        errors.append("compounds 要列出组分（DWSIM 的英文名，如 Water、Methanol、Hydrogen、Benzene）")
    if len(compounds) > 20:
        errors.append("组分最多 20 个")
    package = _str(a.get("package"))
    if not package:
        errors.append("package 要写物性方法（如 Peng-Robinson (PR)、Soave-Redlich-Kwong (SRK)、NRTL、UNIQUAC、Raoult's Law、Steam Tables (IAPWS-IF97)）")

    feeds: list[Feed] = []
    for f in (x for x in (a.get("feeds") if isinstance(a.get("feeds"), list) else []) if isinstance(x, dict)):
        fid = _str(f.get("id"))
        t, p, mass, mole = _num(f.get("T")), _num(f.get("P")), _num(f.get("mass")), _num(f.get("mole"))
        comp = _map(f.get("comp"))
        if not fid:
            errors.append("每股进料要有 id")
            continue
        if t is None or p is None:
            errors.append(f"进料 {fid} 要给温度 T（℃）和压力 P（MPa 表压）")
        if (mass is None) == (mole is None):
            errors.append(f"进料 {fid} 的流量 mass（kg/h）和 mole（kmol/h）给一个")
        if not comp:
            errors.append(f"进料 {fid} 要给组成 comp（质量分率，如 {{\"Water\":0.6,\"Methanol\":0.4}}）")
        for c in comp:
            if not _has(compounds, c):
                errors.append(f"进料 {fid} 的组分 {c} 不在 compounds 里")
        if p is not None and p < -0.1:
            errors.append(f"进料 {fid} 的压力是表压，不能低于 -0.1 MPa")
        if t is not None and t < -273:
            errors.append(f"进料 {fid} 的温度不对")
        feeds.append(Feed(fid, _str(f.get("label")), 25 if t is None else t, 0 if p is None else p, mass, mole, comp))
    if not feeds:
        errors.append("feeds 至少要有一股进料")

    units: list[Unit] = []
    for u in (x for x in (a.get("units") if isinstance(a.get("units"), list) else []) if isinstance(x, dict)):
        uid, kind = _str(u.get("id")), _str(u.get("type"))
        if not uid:
            errors.append("每台设备要有 id（位号，如 R-101）")
            continue
        key = _TYPE_KEYS.get(kind.lower())
        if key is None:
            usable = "、".join(f"{k}（{v[0]}）" for k, v in TYPES.items())
            errors.append(f"设备 {uid} 的类型「{kind}」第一版不支持；能用的：{usable}")
            continue
        name, in_min, in_max, out_min, out_max, _ = TYPES[key]
        ins, outs = _ids(u.get("in")), _ids(u.get("out"))
        if not in_min <= len(ins) <= in_max:
            errors.append(f"设备 {uid}（{name}）的进口 in 要 {in_min}{f'–{in_max}' if in_max > in_min else ''} 股")
        if not out_min <= len(outs) <= out_max:
            errors.append(f"设备 {uid}（{name}）的出口 out 要 {out_min}{f'–{out_max}' if out_max > out_min else ''} 股"
                          + ("（第 1 股气相、第 2 股液相）" if key in ("Vessel", "ConversionReactor") else ""))
        units.append(Unit(uid, key, _str(u.get("label")), ins, outs, u))
        errors.extend(_unit_errors(key, uid, u, len(outs)))
    if not units:
        errors.append("units 至少要有一台设备")
    if len(units) > 25:
        errors.append("设备最多 25 台")

    reactions: list[Reaction] = []
    for r in (x for x in (a.get("reactions") if isinstance(a.get("reactions"), list) else []) if isinstance(x, dict)):
        name = _str(r.get("name")) or f"R{len(reactions) + 1}"
        st, bas, conv = _map(r.get("stoich")), _str(r.get("base")), _num(r.get("conversion"))
        if len(st) < 2:
            errors.append(f"反应 {name} 的计量系数 stoich 要写全（反应物为负，如 {{\"Benzene\":-1,\"Hydrogen\":-3,\"Cyclohexane\":1}}）")
        bc = _get_ci(st, bas) if bas else None
        if not bas or bc is None or bc >= 0:
            errors.append(f"反应 {name} 的基准组分 base 要是一个反应物")
        if conv is None or not 0 < conv <= 100:
            errors.append(f"反应 {name} 的转化率 conversion 要在 0–100（%）之间")
        for c in st:
            if not _has(compounds, c):
                errors.append(f"反应 {name} 的组分 {c} 不在 compounds 里")
        phase = _str(r.get("phase"))
        reactions.append(Reaction(name, st, bas, _fmt_num(100 if conv is None else conv), phase if phase in ("Vapor", "Liquid") else "Mixture"))
    if any(u.type == "ConversionReactor" for u in units) and not reactions:
        errors.append("有转化反应器，要在 reactions 里写反应和转化率")

    # 物流连接：每股物流只能有一个来处（进料或某台设备的出口）、最多一个去处
    producers: dict[str, str] = {}
    for f in feeds:
        if f.id in producers:
            errors.append(f"物流号 {f.id} 重复了")
        else:
            producers[f.id] = "进料"
    for u in units:
        for o in u.outs:
            if o in producers:
                errors.append(f"物流 {o} 有两个来处（{producers[o]} 和 {u.id}）")
            else:
                producers[o] = u.id
    consumers: dict[str, str] = {}
    for u in units:
        for i in u.ins:
            if i not in producers:
                errors.append(f"设备 {u.id} 的进口 {i} 没有来处：要么是 feeds 里的进料，要么是某台设备的出口")
            if i in consumers:
                errors.append(f"物流 {i} 同时进了 {consumers[i]} 和 {u.id}，一股物流只能进一台设备（要分开就加 Splitter）")
            else:
                consumers[i] = u.id
    for u in units:
        if u.id in producers or u.id in consumers:
            errors.append(f"设备位号 {u.id} 和物流号重名了")
    seen_ids: set[str] = set()
    dup: list[str] = []
    for u in units:
        if u.id in seen_ids and u.id not in dup:
            dup.append(u.id)
        seen_ids.add(u.id)
    errors.extend(f"设备位号 {d} 重复了" for d in dup)
    if not errors and _has_cycle(units):
        errors.append("流程里有循环（循环气、回流），第一版不支持；先把循环断开，用估计的循环量作为进料来算")

    if errors:
        return None, errors
    return Spec(_str(a.get("title")) or "流程模拟", compounds, package, reactions, feeds, units), errors


def _fmt_num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(float(v))


def _unit_errors(kind: str, uid: str, u: dict[str, Any], outs: int) -> list[str]:
    def has(k: str) -> bool:
        return _num(u.get(k)) is not None

    e: list[str] = []
    if kind in ("Heater", "Cooler"):
        if not has("T_out") and not has("duty") and not has("vf_out"):
            e.append(f"{uid} 要给出口温度 T_out（℃）、热负荷 duty（kW）、出口汽化率 vf_out（0–1）之一")
    elif kind in ("Pump", "Compressor"):
        if not has("P_out") and not has("dP"):
            e.append(f"{uid} 要给出口压力 P_out（MPa 表压）或升压 dP（MPa）")
    elif kind == "Valve":
        if not has("P_out") and not has("dP"):
            e.append(f"{uid} 要给出口压力 P_out（MPa 表压）或压降 dP（MPa）")
    elif kind == "Splitter":
        ratio = [_num(x) for x in (u.get("ratio") if isinstance(u.get("ratio"), list) else [])]
        if len(ratio) != outs or any(r is None or not 0 <= r <= 1 for r in ratio) or abs(sum(r or 0 for r in ratio) - 1) > 0.01:
            e.append(f"{uid} 要给分流比 ratio（每个出口一个，0–1，加起来等于 1）")
    elif kind == "ConversionReactor":
        if not has("T_out") and _str(u.get("mode")).lower() not in ("adiabatic", "isothermal"):
            e.append(f"{uid} 要给出口温度 T_out（℃），或 mode 写 adiabatic（绝热）/ isothermal（等温，出口温度等于进口）")
    return e


def _has_cycle(units: list[Unit]) -> bool:
    nxt = {u.id: [v.id for v in units if any(i in u.outs for i in v.ins)] for u in units}
    state: dict[str, int] = {}

    def dfs(n: str) -> bool:
        state[n] = 1
        for m in nxt[n]:
            if state.get(m, 0) == 1:
                return True
            if state.get(m, 0) == 0 and dfs(m):
                return True
        state[n] = 2
        return False

    return any(state.get(u.id, 0) == 0 and dfs(u.id) for u in units)


def _k(c: float) -> float:
    return c + 273.15


def _pa(mpa_g: float) -> float:
    return mpa_g * 1e6 + ATM


def unit_props(u: Unit) -> dict[str, Any]:
    """设备的设定：流程描述的工程单位 → DWSIM 的属性名和 SI 值（K、Pa、kW）。属性名在真的 DWSIM 10.2 上核对过。"""
    r, p = u.raw, {}

    def n(k: str) -> float | None:
        return _num(r.get(k))

    if u.type in ("Heater", "Cooler"):
        if n("T_out") is not None:
            p["CalcMode"], p["OutletTemperature"] = "OutletTemperature", _k(n("T_out"))
        elif n("duty") is not None:
            p["CalcMode"], p["HeatDuty"] = ("HeatAdded" if u.type == "Heater" else "HeatRemoved"), abs(n("duty"))
        elif n("vf_out") is not None:
            p["CalcMode"], p["OutletVaporFraction"] = "OutletVaporFraction", n("vf_out")
        if n("dP") is not None:
            p["DeltaP"] = n("dP") * 1e6
    elif u.type == "Pump":
        if n("P_out") is not None:
            p["CalcMode"], p["Pout"] = "OutletPressure", _pa(n("P_out"))
        elif n("dP") is not None:
            p["CalcMode"], p["DeltaP"] = "Delta_P", n("dP") * 1e6
        if n("efficiency") is not None:
            p["Efficiency"] = n("efficiency")
    elif u.type == "Compressor":
        if n("P_out") is not None:
            p["CalcMode"], p["POut"] = "OutletPressure", _pa(n("P_out"))
        elif n("dP") is not None:
            p["CalcMode"], p["DeltaP"] = "Delta_P", n("dP") * 1e6
        if n("efficiency") is not None:
            p["AdiabaticEfficiency"] = n("efficiency")
    elif u.type == "Valve":
        if n("P_out") is not None:
            p["CalcMode"], p["OutletPressure"] = "OutletPressure", _pa(n("P_out"))
        elif n("dP") is not None:
            p["CalcMode"], p["DeltaP"] = "DeltaP", n("dP") * 1e6
    elif u.type == "Splitter":
        ratio = [_num(x) for x in (r.get("ratio") if isinstance(r.get("ratio"), list) else [])]
        p["OperationMode"] = "SplitRatios"
        for i in range(len(ratio) - 1):
            p[f"SR{i + 1}"] = ratio[i]
    elif u.type == "ConversionReactor":
        if n("T_out") is not None:
            p["ReactorOperationMode"], p["OutletTemperature"] = "OutletTemperature", _k(n("T_out"))
        else:
            p["ReactorOperationMode"] = "Adiabatic" if _str(r.get("mode")).lower() == "adiabatic" else "Isothermic"
        if n("dP") is not None:
            p["DeltaP"] = n("dP") * 1e6
    return p


def energy_id(u: Unit) -> str:
    return f"Q-{u.id}"


def plan(s: Spec) -> list[Call]:
    """流程描述 → DWSIM 调用顺序。flowsheet_id 由执行时填。"""
    calls = [Call("dwsim_thermo_add_compounds", {"names": list(s.compounds)}, "加组分"),
             Call("dwsim_thermo_set_property_package", {"name": s.package}, "设物性方法")]
    for r in s.reactions:
        calls.append(Call("dwsim_reaction_add_conversion", {
            "name": r.name, "stoichiometry": dict(r.stoich), "base_compound": r.base,
            "conversion": r.conversion, "phase": r.phase}, f"反应 {r.name}"))
    for f in s.feeds:
        args: dict[str, Any] = {"name": f.id, "temperature_K": _k(f.t_c), "pressure_Pa": _pa(f.p_mpa_g), "composition": dict(f.comp)}
        if f.mass_kg_h is not None:
            args["mass_flow_kg_s"] = f.mass_kg_h / 3600
        else:
            args["molar_flow_mol_s"] = (f.mole_kmol_h or 0) * 1000 / 3600
        calls.append(Call("dwsim_stream_add_material", args, f"进料 {f.id}"))
    for sid in dict.fromkeys(o for u in s.units for o in u.outs):
        calls.append(Call("dwsim_stream_add_material", {"name": sid}, f"物流 {sid}"))
    for u in s.units:
        calls.append(Call("dwsim_unitop_add", {"type": u.type, "name": u.id}, f"设备 {u.id}"))
        if TYPES[u.type][5] is not None:
            calls.append(Call("dwsim_stream_add_energy", {"name": energy_id(u)}, f"{u.id} 的能量流"))
    for u in s.units:
        for i, sid in enumerate(u.ins):
            calls.append(Call("dwsim_unitop_connect", {"unitop": u.id, "feed_stream": sid, "feed_port": i}, f"{u.id} 进口 {sid}"))
        for i, sid in enumerate(u.outs):
            calls.append(Call("dwsim_unitop_connect", {"unitop": u.id, "product_stream": sid, "product_port": i}, f"{u.id} 出口 {sid}"))
        side = TYPES[u.type][5]
        if side is not None:
            calls.append(Call("dwsim_unitop_connect", {"unitop": u.id, ("energy_feed" if side == "feed" else "energy_product"): energy_id(u)},
                              f"{u.id} 的能量流"))
        props = unit_props(u)
        if props:
            calls.append(Call("dwsim_unitop_set", {"name": u.id, "properties": props}, f"{u.id} 的设定"))
    return calls


def layout(s: Spec) -> dict[str, tuple[int, int]]:
    """排版：设备按流程先后分列（左进右出），进料在最左，中间物流放在两台设备之间，产品放在设备右边，能量流放在设备下面。"""
    producer = {o: u for u in s.units for o in u.outs}
    col: dict[str, int] = {}

    def col_of(u: Unit) -> int:
        if u.id in col:
            return col[u.id]
        col[u.id] = 1
        col[u.id] = 1 + max([col_of(producer[i]) if i in producer else 0 for i in u.ins] or [0])
        return col[u.id]

    for u in s.units:
        col_of(u)
    pos: dict[str, tuple[int, int]] = {}
    w, h, x0, y0 = 230, 200, 60, 120
    rows: dict[int, int] = {}
    for u in s.units:
        c = col[u.id]
        pos[u.id] = (x0 + c * w, y0 + rows.get(c, 0) * h)
        rows[c] = rows.get(c, 0) + 1
    for u in s.units:
        ux, uy = pos[u.id]
        if TYPES[u.type][5] is not None:
            pos[energy_id(u)] = (ux + 10, uy + 130)
        for i, sid in enumerate(u.ins):
            if sid not in producer:
                pos[sid] = (max(20, ux - w + 20), uy - 40 + i * 90)
        for i, o in enumerate(u.outs):
            nxt = next((v for v in s.units if o in v.ins), None)
            if nxt is None:
                pos[o] = (ux + 120, uy - 30 + i * 110)
            else:
                nx = pos[nxt.id][0] if nxt.id in pos else ux + w
                pos[o] = ((ux + nx) // 2 + 20, uy + 10 + i * 110)
    return pos


# ── 跑一次 ───────────────────────────────────────────

@dataclass
class Outcome:
    ok: bool
    problem: str | None
    unavailable: bool
    card: dict[str, Any] | None = None
    pfd: dict[str, Any] | None = None
    text: str = ""
    numbers: list[float] = field(default_factory=list)
    file: bytes | None = None
    image: bytes | None = None


def _f(v: float, d: int) -> str:
    r = round(v, d)
    if d <= 0 or float(r).is_integer():
        return str(int(r))
    return repr(float(r))


def _duty_kind(kind: str) -> str:
    """能量流的意思：接在出口一侧的是撤走的热（冷却器、反应器），进口一侧的是加进去的热或功。"""
    if kind in ("Pump", "Compressor"):
        return "功率"
    return "撤热" if TYPES[kind][5] == "product" else "加热"


def _findings(r: Any, severity: str | None) -> str:
    """DWSIM 的诊断提示（blocker / warning / info），一条一句。"""
    items = r.get("findings") if isinstance(r, dict) and isinstance(r.get("findings"), list) else []
    out: list[str] = []
    for f in items:
        if not isinstance(f, dict) or (severity is not None and str(f.get("severity")) != severity):
            continue
        fix = f.get("fix")
        out.append(f"{_str(f.get('object'))}：{_str(f.get('message'))}" + (f"（{_str(fix)}）" if fix is not None else ""))
    return "；".join(out[:6])


def energy_flows(dwxmz: bytes) -> dict[str, float]:
    """从存下来的 .dwxmz（zip 里一个 XML）取能量流：位号 → kW。"""
    out: dict[str, float] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(dwxmz)) as z:
            name = next((n for n in z.namelist() if n.lower().endswith(".xml")), None)
            if name is None:
                return out
            root = ElementTree.fromstring(z.read(name))
    except (zipfile.BadZipFile, ElementTree.ParseError, OSError, ValueError):
        return out
    tags: dict[str, str] = {}
    graphics = root.find("GraphicObjects")
    for g in list(graphics) if graphics is not None else []:
        name_el, tag_el = g.find("Name"), g.find("Tag")
        if name_el is not None and tag_el is not None and name_el.text is not None and tag_el.text is not None:
            tags.setdefault(name_el.text, tag_el.text)
    objects = root.find("SimulationObjects")
    for o in list(objects) if objects is not None else []:
        if "EnergyStream" not in (o.findtext("Type") or ""):
            continue
        name = o.findtext("Name")
        if name is None or name not in tags:
            continue
        try:
            out[tags[name]] = float(o.findtext("EnergyFlow") or "")
        except ValueError:
            continue
    return out


def _get(d: Any, key: str, default: float = 0.0) -> float:
    v = d.get(key) if isinstance(d, dict) else None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def run(s: Spec, base_url: str, files_dir: str, *, call: Callable[[str, str, dict[str, Any]], Any] | None = None,
        progress: Callable[[str], None] | None = None) -> Outcome:
    """跑一次流程模拟：按 ``plan`` 建流程、排好位置、求解、取物流和设备结果、存 DWSIM 文件、拿 DWSIM 自己画的流程图。"""
    do = call or services.dwsim_call
    started = time.monotonic()

    def fail(why: str, unavailable: bool) -> Outcome:
        return Outcome(False, why, unavailable, text=why)

    def say(what: str) -> None:
        if progress is not None:
            progress(what)

    try:
        created = do(base_url, "dwsim_flowsheet_create", {"name": s.title})
        fid = _str(created.get("flowsheet_id")) if isinstance(created, dict) else ""
        if not fid:
            raise services.DwsimError("没拿到流程编号", True)
    except services.DwsimError as e:
        return fail(e.message, e.unavailable)
    try:
        steps = plan(s)
        say(f"正在搭流程（{len(steps)} 步）")
        for i, c in enumerate(steps):
            try:
                do(base_url, c.tool, {**c.args, "flowsheet_id": fid})
            except services.DwsimError as e:
                return fail(f"第 {i + 1} 步（{c.what}）DWSIM 报错：{e.message}", e.unavailable)
        # 排版：下载的文件打开就是排好的，截图也好看。挪不动不影响计算
        for tag, (x, y) in layout(s).items():
            try:
                do(base_url, "dwsim_graphic_edit", {"flowsheet_id": fid, "name": tag, "x": x, "y": y})
            except services.DwsimError as e:
                if e.unavailable:
                    raise

        try:
            check = do(base_url, "dwsim_flowsheet_check", {"flowsheet_id": fid})
        except services.DwsimError as e:
            return fail(f"检查流程时出错：{e.message}", e.unavailable)
        if _get(check, "blockers") > 0:
            return fail("流程还没法算：" + _findings(check, "blocker"), False)

        say("正在求解")
        try:
            solve = do(base_url, "dwsim_solve_run", {"flowsheet_id": fid, "timeout_s": 120})
        except services.DwsimError as e:
            return fail(f"求解出错：{e.message}", e.unavailable)
        if not (isinstance(solve, dict) and solve.get("ok") is True):
            sv = solve if isinstance(solve, dict) else {}
            errs = [_str(e) for e in (sv.get("errors") if isinstance(sv.get("errors"), list) else []) if _str(e)][:5]
            obj_errs = [f"{_str(o.get('name'))}：{_str(o.get('error'))}"
                        for o in (sv.get("objects") if isinstance(sv.get("objects"), list) else [])
                        if isinstance(o, dict) and _str(o.get("error"))][:5]
            return fail("没算收敛：" + "；".join(errs + obj_errs or ["DWSIM 没给原因"]) + _findings(solve, None), False)

        # 物流结果
        say("正在取结果")
        stream_ids = list(dict.fromkeys([f.id for f in s.feeds] + [o for u in s.units for o in u.outs]))
        src = {o: u.id for u in s.units for o in u.outs}
        dst = {i: u.id for u in s.units for i in u.ins}
        streams: list[dict[str, Any]] = []
        pfd_streams: list[dict[str, Any]] = []
        numbers: list[float] = []
        text = [f"流程模拟「{s.title}」已收敛（DWSIM，物性方法 {s.package}）。",
                "物流（温度 ℃、压力 MPa 表压、质量流量 kg/h、摩尔流量 kmol/h、汽相分率、摩尔组成）："]
        for sid in stream_ids:
            try:
                r = do(base_url, "dwsim_stream_get_results", {"flowsheet_id": fid, "name": sid})
            except services.DwsimError:
                continue
            if not isinstance(r, dict):
                continue
            t = _get(r, "temperature_K") - 273.15
            p = (_get(r, "pressure_Pa") - ATM) / 1e6
            m = _get(r, "mass_flow_kg_s") * 3600
            n = _get(r, "molar_flow_mol_s") * 3.6
            phases = [x for x in (r.get("phases") if isinstance(r.get("phases"), list) else []) if isinstance(x, dict)]
            mix = next((x for x in phases if _str(x.get("name")) == "Mixture"), None)
            vf = _get(next((x for x in phases if _str(x.get("name")) == "Vapor"), None), "fraction")
            mole: dict[str, float] = {}
            mass: dict[str, float] = {}
            for name, v in ((mix or {}).get("compounds") or {}).items() if isinstance((mix or {}).get("compounds"), dict) else []:
                mf, wf = _get(v, "mole_fraction"), _get(v, "mass_fraction")
                if mf > 1e-6:
                    mole[name] = round(mf, 4)
                if wf > 1e-6:
                    mass[name] = round(wf * 100, 2)
            label = next((f.label for f in s.feeds if f.id == sid), "")
            streams.append({"id": sid, "label": label, "from": src.get(sid), "to": dst.get(sid),
                            "T": round(t, 1), "P": round(p, 3), "mass": round(m, 3), "mole": round(n, 4), "vf": round(vf, 3), "comp": mole})
            phase = "气" if vf >= 0.999 else "液" if vf <= 0.001 else f"气液（汽相 {_f(vf * 100, 0)}%）"
            pfd_streams.append({"id": sid, "from": src.get(sid), "to": dst.get(sid), "label": label,
                                "T": f"{_f(t, 1)} ℃", "P": f"{_f(p, 3)} MPa", "flow": round(m, 3), "unit": "kg/h",
                                "phase": phase, "comp": mass})
            numbers += [round(t, 1), round(t, 0), round(p, 3), round(p, 2), round(m, 3), round(m, 2), round(m, 1), round(n, 4), round(n, 3)]
            text.append(f"- {sid}{f'（{label}）' if label else ''}：{_f(t, 1)} ℃，{_f(p, 3)} MPa，{_f(m, 3)} kg/h，{_f(n, 4)} kmol/h，汽相 {_f(vf, 3)}，"
                        + "、".join(f"{k} {_fmt_frac(v)}" for k, v in mole.items()))

        # 存文件（DWSIM 写到共用目录，后端从同一个路径读），顺便从文件里取能量流（热负荷、功率，kW）
        file: bytes | None = None
        duties: dict[str, float] = {}
        path = os.path.join(files_dir, f"{uuid.uuid4().hex}.dwxmz")
        try:
            do(base_url, "dwsim_flowsheet_save", {"flowsheet_id": fid, "filepath": path, "compressed": True})
            if os.path.isfile(path):
                with open(path, "rb") as fh:
                    file = fh.read()
                try:
                    os.remove(path)
                except OSError:
                    pass
                duties = energy_flows(file)
        except (services.DwsimError, OSError):
            pass

        units: list[dict[str, Any]] = []
        text.append("设备：")
        for u in s.units:
            r = None
            try:
                r = do(base_url, "dwsim_unitop_get_results", {"flowsheet_id": fid, "name": u.id})
            except services.DwsimError:
                pass
            props: list[dict[str, str]] = []
            for name, v in (r.get("properties") or {}).items() if isinstance(r, dict) and isinstance(r.get("properties"), dict) else []:
                value = _str(v.get("value")) if isinstance(v, dict) else ""
                if not value or name == "Calculation Mode":
                    continue
                try:
                    dv = float(value)
                    shown = _f(dv, 1 if abs(dv) >= 100 else 3)
                except ValueError:
                    shown = value
                props.append({"name": name, "value": shown, "units": _str(v.get("units")) if isinstance(v, dict) else ""})
            duty = round(duties[energy_id(u)], 3) if energy_id(u) in duties else None
            if duty is not None:
                numbers += [duty, round(duty, 2), round(duty, 1), round(-duty, 2), round(-duty, 1)]
            type_name = TYPES[u.type][0]
            units.append({"id": u.id, "type": u.type, "typeName": type_name, "label": u.label, "duty": duty,
                          "dutyKind": _duty_kind(u.type), "props": props})
            text.append(f"- {u.id}（{type_name}{'，' + u.label if u.label else ''}）"
                        + (f"：{_duty_kind(u.type)} {_f(duty, 3)} kW" if duty is not None else "")
                        + ("；" + "，".join(f"{x['name']} {x['value']} {x['units']}" for x in props) if props else ""))
        notes = _findings(solve, None)
        if notes:
            text.append("DWSIM 的提示：" + notes)

        image: bytes | None = None
        try:
            shot = do(base_url, "dwsim_graphic_screenshot", {"flowsheet_id": fid})
            b64 = _str(shot.get("base64_png")) if isinstance(shot, dict) else ""
            if b64:
                image = base64.b64decode(b64)
        except (services.DwsimError, ValueError):
            pass

        text.append("流程图、物流表、设备表已经显示给用户（还能下载 DWSIM 文件）。回答里写清物性方法和为什么选它、关键结果、哪些是给定条件哪些是算出来的；不要把整张物流表再写一遍。")
        card = {"kind": "sim", "title": s.title, "package": s.package, "compounds": list(s.compounds),
                "streams": streams, "units": units, "notes": notes, "seconds": round(time.monotonic() - started, 1)}
        pfd = {"units": [{"id": u.id, "type": pfd_type(u.type), "label": u.label or TYPES[u.type][0]} for u in s.units],
               "streams": pfd_streams}
        return Outcome(True, None, False, card, pfd, "".join(t + "\n" for t in text), numbers, file, image)
    except services.DwsimError as e:
        return fail(e.message, e.unavailable)
    finally:
        try:
            do(base_url, "dwsim_flowsheet_close", {"flowsheet_id": fid})
        except services.DwsimError:
            pass


def _fmt_frac(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else repr(float(v))
