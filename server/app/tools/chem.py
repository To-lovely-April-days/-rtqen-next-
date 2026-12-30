"""化工组件的系统核对（照搬老系统 ChemMath.cs 和 ThermalRisk.cs）。

化学式拆元素、SMILES 算分子式和分子量、反应式配平、物料衡算；反应热安全评估（绝热温升、MTSR、Stoessel 分级）。
模型只给结构化内容，这些数由系统算——算出来跟模型说的不一致，就告诉模型改。
"""
from __future__ import annotations

import re
from dataclasses import dataclass


class ChemError(ValueError):
    """SMILES 写错了（括号不配、环没闭合、不认识的元素），话里说明错在哪。"""


# 标准原子量（IUPAC 常用值，够工程计算用）
WEIGHTS: dict[str, float] = {
    "H": 1.008, "He": 4.0026, "Li": 6.94, "Be": 9.0122, "B": 10.81, "C": 12.011, "N": 14.007, "O": 15.999,
    "F": 18.998, "Ne": 20.180, "Na": 22.990, "Mg": 24.305, "Al": 26.982, "Si": 28.085, "P": 30.974, "S": 32.06,
    "Cl": 35.45, "Ar": 39.948, "K": 39.098, "Ca": 40.078, "Sc": 44.956, "Ti": 47.867, "V": 50.942, "Cr": 51.996,
    "Mn": 54.938, "Fe": 55.845, "Co": 58.933, "Ni": 58.693, "Cu": 63.546, "Zn": 65.38, "Ga": 69.723, "Ge": 72.630,
    "As": 74.922, "Se": 78.971, "Br": 79.904, "Kr": 83.798, "Rb": 85.468, "Sr": 87.62, "Y": 88.906, "Zr": 91.224,
    "Nb": 92.906, "Mo": 95.95, "Ru": 101.07, "Rh": 102.91, "Pd": 106.42, "Ag": 107.87, "Cd": 112.41, "In": 114.82,
    "Sn": 118.71, "Sb": 121.76, "Te": 127.60, "I": 126.90, "Xe": 131.29, "Cs": 132.91, "Ba": 137.33, "La": 138.91,
    "Ce": 140.12, "Nd": 144.24, "Hf": 178.49, "Ta": 180.95, "W": 183.84, "Re": 186.21, "Os": 190.23, "Ir": 192.22,
    "Pt": 195.08, "Au": 196.97, "Hg": 200.59, "Tl": 204.38, "Pb": 207.2, "Bi": 208.98, "Th": 232.04, "U": 238.03,
}

_SUBSCRIPTS = {chr(0x2080 + d): str(d) for d in range(10)}
_FORMULA_MAP = str.maketrans({**_SUBSCRIPTS, "·": ".", "•": ".", "∙": ".", "・": ".", "*": ".",
                              "（": "(", "）": ")", "［": "[", "］": "]"})


def _ascii_digit(c: str) -> bool:
    return "0" <= c <= "9"


def _upper(c: str) -> bool:
    return "A" <= c <= "Z"


def _lower(c: str) -> bool:
    return "a" <= c <= "z"


def parse_formula(formula: str) -> dict[str, int] | None:
    """化学式 → 元素个数。认括号、方括号、结晶水（CuSO4·5H2O）、末尾电荷（SO4^2-、Fe3+ 忽略电荷）。认不出返回 None。"""
    s = (formula or "").translate(_FORMULA_MAP).strip()
    if not s:
        return None
    s = re.sub(r"\^?\d*[+\-−]$", "", s)   # 末尾电荷：^2-、2+、+、-
    total: dict[str, int] = {}
    for part in s.split("."):
        p = part.strip()
        if not p:
            continue
        i = 0
        mult = 0
        while i < len(p) and _ascii_digit(p[i]):
            mult = mult * 10 + int(p[i])
            i += 1
        if mult == 0:
            mult = 1
        counts, i = _parse_group(p, i)
        if counts is None or i != len(p) or not counts:
            return None
        for k, v in counts.items():
            total[k] = total.get(k, 0) + v * mult
    return total or None


def _parse_group(s: str, i: int) -> tuple[dict[str, int] | None, int]:
    out: dict[str, int] = {}
    while i < len(s):
        c = s[i]
        if c in ")]":
            break
        if c in "([":
            close = ")" if c == "(" else "]"
            inner, i = _parse_group(s, i + 1)
            if inner is None or i >= len(s) or s[i] != close:
                return None, i
            i += 1
        elif _upper(c):
            sym = c
            i += 1
            if i < len(s) and _lower(s[i]):
                sym += s[i]
                i += 1
            if sym not in WEIGHTS:
                return None, i
            inner = {sym: 1}
        else:
            return None, i
        n, has = 0, False
        while i < len(s) and _ascii_digit(s[i]):
            n = n * 10 + int(s[i])
            i += 1
            has = True
        if not has:
            n = 1
        for k, v in inner.items():
            out[k] = out.get(k, 0) + v * n
    return out, i


def hill(counts: dict[str, int]) -> str:
    """Hill 顺序写分子式：有碳先 C 再 H，其余按字母。"""
    keys = [k for k, v in counts.items() if v > 0]
    if counts.get("C", 0) > 0:
        order = [k for k in ("C", "H") if k in keys] + sorted(k for k in keys if k not in ("C", "H"))
    else:
        order = sorted(keys)
    return "".join(k if counts[k] == 1 else f"{k}{counts[k]}" for k in order)


def mass(counts: dict[str, int]) -> float:
    return sum(WEIGHTS[k] * v for k, v in counts.items())


@dataclass
class SmilesResult:
    formula: str
    weight: float
    charge: int
    counts: dict[str, int]


_VALENCES: dict[str, tuple[int, ...]] = {
    "B": (3,), "C": (4,), "N": (3, 5), "O": (2,), "P": (3, 5), "S": (2, 4, 6),
    "F": (1,), "Cl": (1,), "Br": (1,), "I": (1,),
}


@dataclass
class _Atom:
    sym: str = ""
    aromatic: bool = False
    bracket: bool = False
    hs: int = 0
    charge: int = 0
    bond_sum: float = 0.0


def from_smiles(smiles: str) -> SmilesResult:
    """SMILES → 分子式、分子量。支持常用写法（有机子集、方括号原子、支链、环闭合、芳香小写、点号分开的盐）。
    写错了抛 ChemError，说明错在哪。"""
    s = (smiles or "").strip()
    if not s or len(s) > 500:
        raise ChemError("SMILES 为空或太长")
    atoms: list[_Atom] = []
    stack: list[int] = []
    rings: dict[int, tuple[int, float]] = {}
    prev = -1
    pending: float | None = None
    i = 0

    def bond(a: int, b: int, order: float) -> None:
        atoms[a].bond_sum += order
        atoms[b].bond_sum += order

    bonds = {"-": 1.0, "=": 2.0, "#": 3.0, "$": 4.0, ":": 1.0}
    while i < len(s):
        c = s[i]
        if c == "(":
            if prev < 0:
                raise ChemError("支链括号前面没有原子")
            stack.append(prev)
            i += 1
            continue
        if c == ")":
            if not stack:
                raise ChemError("右括号多了")
            prev = stack.pop()
            i += 1
            continue
        if c in bonds:
            pending = bonds[c]
            i += 1
            continue
        if c in "/\\":
            i += 1
            continue
        if c == ".":
            prev, pending = -1, None
            i += 1
            continue
        if _ascii_digit(c) or c == "%":
            if c == "%":
                if i + 2 >= len(s) or not _ascii_digit(s[i + 1]) or not _ascii_digit(s[i + 2]):
                    raise ChemError("% 后面要跟两位环编号")
                num = int(s[i + 1:i + 3])
                i += 3
            else:
                num = int(c)
                i += 1
            if prev < 0:
                raise ChemError("环编号前面没有原子")
            if num in rings:
                open_atom, open_order = rings.pop(num)
                order = pending if pending is not None else (open_order if open_order > 0 else 1.0)
                bond(open_atom, prev, order)
            else:
                rings[num] = (prev, pending or 0.0)
            pending = None
            continue
        if c == "[":
            end = s.find("]", i)
            if end < 0:
                raise ChemError("方括号没闭合")
            atom = _parse_bracket(s[i + 1:end])
            i = end + 1
        elif c == "C" and s[i + 1:i + 2] == "l":
            atom = _Atom(sym="Cl")
            i += 2
        elif c == "B" and s[i + 1:i + 2] == "r":
            atom = _Atom(sym="Br")
            i += 2
        elif c in "BCNOPSFI":
            atom = _Atom(sym=c)
            i += 1
        elif c in "bcnops":
            atom = _Atom(sym=c.upper(), aromatic=True)
            i += 1
        else:
            raise ChemError(f"第 {i + 1} 个字符「{c}」认不出来（不在方括号里的原子只能是 B C N O P S F Cl Br I）")
        atoms.append(atom)
        idx = len(atoms) - 1
        if prev >= 0:
            bond(prev, idx, pending if pending is not None else 1.0)
        pending = None
        prev = idx
    if stack:
        raise ChemError("左括号没有配对的右括号")
    if rings:
        raise ChemError(f"环编号 {'、'.join(str(k) for k in rings)} 没有闭合")
    if not atoms:
        raise ChemError("没有原子")

    counts: dict[str, int] = {}
    charge = 0
    for a in atoms:
        counts[a.sym] = counts.get(a.sym, 0) + 1
        charge += a.charge
        h = a.hs
        if not a.bracket and a.sym in _VALENCES:
            # 芳香的 C、N、P、B 还要分一个电子给共轭体系；芳香 O、S 用孤对电子，不算
            used = int(round(a.bond_sum)) + (1 if a.aromatic and a.sym in ("C", "N", "P", "B") else 0)
            v = next((x for x in _VALENCES[a.sym] if x >= used), -1)
            h = 0 if v < 0 else v - used
        if h > 0:
            counts["H"] = counts.get("H", 0) + h
    return SmilesResult(hill(counts), round(mass(counts), 3), charge, counts)


def _parse_bracket(body: str) -> _Atom:
    i = 0
    while i < len(body) and _ascii_digit(body[i]):   # 同位素
        i += 1
    if i >= len(body):
        raise ChemError(f"[{body}] 里没有元素")
    a = _Atom(bracket=True)
    c = body[i]
    if _lower(c):
        # 芳香小写：c n o s p b，或 se、as
        two = body[i:i + 2] if i + 1 < len(body) and _lower(body[i + 1]) else None
        if two in ("se", "as"):
            a.sym = two[0].upper() + two[1:]
            i += 2
        else:
            a.sym = c.upper()
            i += 1
        a.aromatic = True
    else:
        sym = c
        i += 1
        if i < len(body) and _lower(body[i]) and (sym + body[i]) in WEIGHTS:
            sym += body[i]
            i += 1
        a.sym = sym
    if a.sym not in WEIGHTS:
        raise ChemError(f"不认识的元素「{a.sym}」")
    while i < len(body) and body[i] == "@":
        i += 1
    if i < len(body) and body[i] == "H":
        i += 1
        n, has = 0, False
        while i < len(body) and _ascii_digit(body[i]):
            n = n * 10 + int(body[i])
            i += 1
            has = True
        a.hs = n if has else 1
    if i < len(body) and body[i] in "+-":
        sign = 1 if body[i] == "+" else -1
        reps = 0
        while i < len(body) and body[i] in "+-":
            reps += 1
            i += 1
        n, has = 0, False
        while i < len(body) and _ascii_digit(body[i]):
            n = n * 10 + int(body[i])
            i += 1
            has = True
        a.charge = sign * (n if has else reps)
    return a


@dataclass
class Species:
    coef: float
    formula: str


def balance(left: list[Species], right: list[Species]) -> tuple[dict[str, float] | None, str | None]:
    """反应式配平核对：返回每种元素左右差多少（左 − 右），配平了就是空的。化学式认不出返回 (None, 原因)。"""
    total: dict[str, float] = {}
    for side, sign in ((left, 1.0), (right, -1.0)):
        for sp in side:
            counts = parse_formula(sp.formula)
            if counts is None:
                return None, f"化学式「{sp.formula}」认不出来"
            coef = 1.0 if sp.coef <= 0 else sp.coef
            for k, v in counts.items():
                total[k] = total.get(k, 0.0) + sign * coef * v
    return {k: round(v, 4) for k, v in total.items() if abs(v) > 1e-6}, None


@dataclass
class Stream:
    id: str
    src: str | None      # 从哪台设备来（进料留空）
    dst: str | None      # 到哪台设备去（产品留空）
    flow: float | None


@dataclass
class UnitBalance:
    unit: str
    inflow: float
    outflow: float
    ok: bool


def mass_balance(streams: list[Stream], tolerance: float = 0.01) -> tuple[list[UnitBalance], UnitBalance | None]:
    """物料衡算：每台设备进 = 出，整个系统进料 = 产品。差超过 tolerance（默认 1%）算不平。物流没写流量的设备不判断。"""

    def edge(x: str | None) -> bool:
        return x is None or not x.strip()

    def ok(a: float, b: float) -> bool:
        return abs(a - b) <= max(1e-9, max(abs(a), abs(b)) * tolerance)

    units: list[str] = []
    for st in streams:
        for x in (st.src, st.dst):
            if not edge(x) and x not in units:
                units.append(x)  # type: ignore[arg-type]
    per: list[UnitBalance] = []
    for u in units:
        ins = [x for x in streams if x.dst == u]
        outs = [x for x in streams if x.src == u]
        if not ins or not outs or any(x.flow is None for x in ins + outs):
            continue
        a, b = sum(x.flow for x in ins), sum(x.flow for x in outs)  # type: ignore[misc]
        per.append(UnitBalance(u, a, b, ok(a, b)))
    feeds = [x for x in streams if edge(x.src) and not edge(x.dst)]
    prods = [x for x in streams if edge(x.dst) and not edge(x.src)]
    overall = None
    if feeds and prods and all(x.flow is not None for x in feeds + prods):
        a, b = sum(x.flow for x in feeds), sum(x.flow for x in prods)  # type: ignore[misc]
        overall = UnitBalance("全系统", a, b, ok(a, b))
    return per, overall


# ── 反应热安全评估 ─────────────────────────────────────
# Tp 工艺温度；MTSR 冷却失效后反应能到的最高温度 = Tp + 累积度 × 绝热温升；
# MTT 技术上的最高温度（敞口体系是沸点，密闭体系是设备允许的最高温度、或泄放设定对应的温度）；
# TD24 物料分解反应 24 小时达到最大速率的温度（要 DSC / ARC 实测）。

def adiabatic_rise(dh_kj_mol: float | None, conc_mol_l: float | None, density_kg_l: float | None,
                   cp_kj_kg_k: float | None, q_kj_kg: float | None = None) -> float | None:
    """绝热温升（K）。给了单位质量反应热 q（kJ/kg）就直接 q / cp；否则 |ΔH| × c / (ρ × cp)。"""
    if cp_kj_kg_k is None or not cp_kj_kg_k > 0:
        return None
    if q_kj_kg is not None:
        return abs(q_kj_kg) / cp_kj_kg_k
    if dh_kj_mol is None or conc_mol_l is None or not conc_mol_l > 0 or density_kg_l is None or not density_kg_l > 0:
        return None
    return abs(dh_kj_mol) * conc_mol_l / (density_kg_l * cp_kj_kg_k)


def mtsr(tp: float, dtad: float, accumulation: float = 1.0) -> float:
    """MTSR：累积度取 0–1（一次全投就是 1）。"""
    return tp + min(1.0, max(0.0, accumulation)) * dtad


def stoessel_class(mtsr_value: float, mtt: float | None, td24: float | None) -> int | None:
    """Stoessel 危险度 1–5 级；MTT 或 TD24 不知道就给不出（None）。
    1：MTSR < MTT < TD24　2：MTSR < TD24 < MTT　3：MTT < MTSR < TD24　4：MTT < TD24 < MTSR　5：TD24 < MTSR，且 TD24 < MTT。"""
    if mtt is None or td24 is None:
        return None
    if mtsr_value < mtt:
        if mtsr_value < td24:
            return 1 if mtt < td24 else 2
        return 5
    if mtsr_value < td24:
        return 3
    return 4 if mtt < td24 else 5


_CLASS_TEXT = {
    1: "1 级：冷却失效也到不了 MTT，MTT 又低于分解温度，风险低；常规温度控制和超温报警即可",
    2: "2 级：冷却失效到不了分解温度；但 MTT 高于 TD24，物料在高温下久留（如反应停了还在加热）会引发分解，要避免高温久留",
    3: "3 级：冷却失效会超过 MTT（溶剂沸腾或到泄放压力），靠沸腾冷却或泄放兜住，到不了分解温度；要核算冷凝和泄放能力",
    4: "4 级：冷却失效会超过 MTT，沸腾冷却或泄放兜不住就会引发分解；要可靠的紧急冷却、泄放，温度与加料联锁",
    5: "5 级：冷却失效会在到 MTT 之前就引发分解，沸腾冷却和泄放都兜不住；要改工艺（滴加、降低累积度、稀释）再评估",
}


def describe_class(cls: int | None) -> str:
    return _CLASS_TEXT.get(cls, "缺 MTT 或 TD24，分不了级")  # type: ignore[arg-type]
