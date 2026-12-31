"""危险工艺、危险化学品的本地目录和查找规则（照搬老系统 HazardMatch.cs / HazardCatalog.cs）。

数据是国家公布的目录，放在 ``data/`` 下三份 JSON（从老系统原样拿来）：
重点监管危险化工工艺（18 类）、危险化学品目录（2015 版）及分类信息表、易制爆和易制毒。几千条，整份放内存里查，不联网。

工艺：用户说的工艺名、反应类型、典型工艺 → 对上目录里的哪几类；
化学品：只认 CAS 号、品名、别名、英文名的精确对应（去掉 [含量] 这类限定后），不做模糊猜测——对不上就说对不上。

危化品那一块（``app/modules/hazard``）装了、库里有目录时，用库里的那份（后台改过的条目以库里为准，改了会通知这边重读）；
它没装、库里还没有，就用自带的这三份。测试或者别的来源可以用 ``install_source`` 换。
"""
from __future__ import annotations

import json
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

DATA_DIR = Path(__file__).parent / "data"

_CAS = re.compile(r"^\d{2,7}-\d{2}-\d$")
_QUAL = re.compile(r"[\[［(（].*?[\]］)）]")
_SPACE = re.compile(r"\s+")
_NAME_PAIR = re.compile(r"^(.*?)（(.*?)）$")


@dataclass
class Process:
    no: int
    name: str
    reaction_type: str = ""
    monitor_units: str = ""
    intro: str = ""
    hazards: str = ""
    typical: str = ""
    params: str = ""
    requirements: str = ""
    controls: str = ""
    source: str = ""
    edited: bool = False            # 后台改过（不是目录原文）


@dataclass
class Chemical:
    seq: int
    sub: bool
    name: str
    aliases: str = ""               # 别名，用「；」隔开
    english: str | None = None
    cas: str | None = None
    classes: str = ""               # 危险性类别，一行一个
    toxic: bool = False
    note: str | None = None
    key: str = ""                   # 这一条的编号（去重用）


@dataclass
class Controlled:
    list: str                       # yzb 易制爆 / yzd 易制毒
    no: str
    name: str
    cas: str | None = None
    category: str | None = None


@dataclass
class Catalog:
    processes: list[Process] = field(default_factory=list)
    chemicals: list[Chemical] = field(default_factory=list)
    controlled: list[Controlled] = field(default_factory=list)

    @property
    def cas_set(self) -> set[str]:
        return {c.cas for c in self.chemicals if c.cas}


def is_cas(s: str) -> bool:
    return bool(_CAS.match((s or "").strip()))


def norm(s: str) -> str:
    """去掉空白、全角半角统一、去掉方括号 / 括号里的限定（如 [无水]、[含量＞20%]）。"""
    return _QUAL.sub("", _SPACE.sub("", unicodedata.normalize("NFKC", s or ""))).lower()


def keywords(name: str) -> list[str]:
    """工艺名里能直接拿来对照的关键词：「裂解（裂化）工艺」→ 裂解、裂化；「光气及光气化工艺」→ 光气。另加几个常见说法。"""
    n = name.replace("工艺", "")
    out: list[str] = []
    m = _NAME_PAIR.match(n)
    if m:
        out += [m.group(1), m.group(2)]
    else:
        out.append(n)
    if n.startswith("光气"):
        out.append("光气")
    if "电石" in n:
        out.append("电石")
    if "煤化工" in n:
        out += ["煤化工", "煤制"]
    if n == "加氢":
        out.append("氢化")
    if n == "胺基化":
        out += ["氨基化", "胺化", "氨化"]
    if n == "合成氨":
        out.append("合成氨")
    return list(dict.fromkeys(x for x in out if len(x) >= 2))


def _bigrams(s: str) -> set[str]:
    t = norm(s)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def match_processes(query: str, rows: list[Process], take: int = 2) -> list[Process]:
    """对上重点监管工艺目录里的哪几类：工艺名关键词出现在问题里的优先（关键词越长越靠前）；
    都没有就看问题和「典型工艺」的字面重合，够多才算。"""
    q = norm(query)
    if not q:
        return []
    by_name: list[tuple[int, Process]] = []
    for r in rows:
        k = max((len(kw) for kw in keywords(r.name) if norm(kw) in q), default=0)
        if k > 0:
            by_name.append((k, r))
    if by_name:
        by_name.sort(key=lambda x: (-x[0], x[1].no))
        return [r for _, r in by_name[:take]]
    qb = _bigrams(query)
    if len(qb) < 2:
        return []
    scored = [(len(_bigrams(r.typical + r.intro) & qb) / len(qb), r) for r in rows]
    scored = [x for x in scored if x[0] >= 0.5]
    scored.sort(key=lambda x: -x[0])
    return [r for _, r in scored[:take]]


def find_chemical(query: str, rows: list[Chemical]) -> list[Chemical]:
    """名称（或 CAS）对上目录里的哪几条。CAS 一样就是同一种；名称要和品名或别名完全一样（去掉限定后）。
    「某某气」对不上时再试去掉「气」（氧气 → 氧[压缩的或液化的]）。"""
    q = (query or "").strip()
    if not q:
        return []
    if is_cas(q):
        return [r for r in rows if r.cas == q]
    candidates = [q, q[:-1]] if q.endswith("气") and len(q) > 1 else [q]
    for cand in candidates:
        n = norm(cand)
        if not n:
            continue
        hit = [r for r in rows if norm(r.name) == n or any(norm(a) == n for a in r.aliases.split("；") if a)]
        if not hit:
            hit = [r for r in rows if r.english is not None and any(norm(e) == n for e in r.english.split(";"))]
        if hit:
            # 对上主条目：带上同序号的细分条目（不同浓度、溶液），太多（类属条目）就不带；对上细分条目：带上它的主条目
            hit_ids = {id(h) for h in hit}
            mains = {h.seq for h in hit if not h.sub}
            subs_of = {h.seq for h in hit if h.sub}
            sub_count: dict[int, int] = {}
            for r in rows:
                if r.sub and r.seq in mains:
                    sub_count[r.seq] = sub_count.get(r.seq, 0) + 1
            picked = [r for r in rows if id(r) in hit_ids
                      or (r.sub and r.seq in mains and sub_count.get(r.seq, 0) <= 6)
                      or (not r.sub and r.seq in subs_of)]
            picked.sort(key=lambda r: (r.seq, r.sub))
            return picked
    return []


def suggest(query: str, rows: list[Chemical], take: int = 5) -> list[Chemical]:
    """对不上时给几个名字相近的品名，让人（或模型）换个说法再查；不当成结论。"""
    n = norm(query)
    if len(n) < 2:
        return []
    hit = [r for r in rows if not r.sub and (n in norm(r.name) or any(n in norm(a) for a in r.aliases.split("；")))]
    hit.sort(key=lambda r: len(r.name))
    return hit[:take]


def find_controlled(cas: str | None, names: list[str], rows: list[Controlled]) -> list[Controlled]:
    ns = {x for x in (norm(n) for n in names) if x}
    return [r for r in rows if (cas is not None and r.cas == cas) or norm(r.name) in ns]


# ── 数据 ─────────────────────────────────────────────

_lock = threading.Lock()
_builtin: Catalog | None = None
_source: Callable[[Any], Catalog | None] | None = None


def _read(name: str) -> dict[str, Any]:
    return json.loads((DATA_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _s(d: dict[str, Any], k: str) -> str:
    v = d.get(k)
    return v if isinstance(v, str) else ""


def builtin() -> Catalog:
    """自带的那份目录（第一次用时读进来）。"""
    global _builtin
    if _builtin is not None:
        return _builtin
    with _lock:
        if _builtin is not None:
            return _builtin
        pj = _read("processes")
        src = _s(pj, "source") or "重点监管危险化工工艺目录"
        processes = [Process(int(it["no"]), _s(it, "name"), _s(it, "reactionType"), _s(it, "monitorUnits"), _s(it, "intro"),
                             _s(it, "hazards"), _s(it, "typical"), _s(it, "params"), _s(it, "requirements"), _s(it, "controls"), src)
                     for it in pj.get("items") or []]
        chemicals: list[Chemical] = []
        for i, it in enumerate(_read("chemicals").get("items") or []):
            aliases = it.get("aliases") if isinstance(it.get("aliases"), list) else []
            classes = it.get("classes") if isinstance(it.get("classes"), list) else []
            chemicals.append(Chemical(int(it["seq"]), it.get("sub") is True, _s(it, "name"), "；".join(str(a) for a in aliases if a),
                                      _s(it, "en") or None, _s(it, "cas") or None, "\n".join(str(c) for c in classes if c),
                                      it.get("toxic") is True, _s(it, "note") or None, f"b{i}"))
        chemicals.sort(key=lambda c: (c.seq, c.sub, c.name))
        controlled = [Controlled(_s(it, "list"), _s(it, "no"), _s(it, "name"), _s(it, "cas") or None, _s(it, "cls") or None)
                      for it in _read("precursors").get("items") or []]
        controlled.sort(key=lambda c: (c.list, c.no))
        processes.sort(key=lambda p: p.no)
        _builtin = Catalog(processes, chemicals, controlled)
        return _builtin


def install_source(fn: Callable[[Any], Catalog | None] | None) -> None:
    """换一个数据来源：``fn(db) -> Catalog``（返回 None 就接着往下找）。给 None 去掉。"""
    global _source
    _source = fn


_module_cache: Catalog | None = None
_module_cache_bind: Any = None          # 这份是从哪个库读的（换了库就重读；测试里每个用例一个库）
_module_hooked = False


def _forget_module_cache() -> None:
    global _module_cache
    _module_cache = None


def from_module(db: Any) -> Catalog | None:
    """危化品那一块库里的目录（读一次放内存里，后台改了它会通知这边重读）。那一块没装、库里是空的，返回 None。"""
    global _module_cache, _module_cache_bind, _module_hooked
    if db is None:
        return None
    bind = db.get_bind() if hasattr(db, "get_bind") else None
    if _module_cache is not None and _module_cache_bind is bind:
        return _module_cache
    try:
        from app.modules.hazard import service as hz_service
        from app.modules.hazard.models import ControlledChemical, HazardChemical, HazardProcess
    except ImportError:
        return None
    from sqlalchemy import select

    with _lock:
        if not _module_hooked and callable(getattr(hz_service, "on_change", None)):
            hz_service.on_change(_forget_module_cache)
            _module_hooked = True
    processes = [Process(p.no, p.name, p.reaction_type or "", p.monitor_units or "", p.intro or "", p.hazards or "", p.typical or "",
                         p.params or "", p.requirements or "", p.controls or "", p.source or "", p.updated_by_id is not None)
                 for p in db.scalars(select(HazardProcess).order_by(HazardProcess.no))]
    chemicals = [Chemical(c.seq, bool(c.sub), c.name, c.aliases or "", c.english, c.cas, c.classes or "", bool(c.toxic), c.note, str(c.id))
                 for c in db.scalars(select(HazardChemical).order_by(HazardChemical.seq, HazardChemical.sub, HazardChemical.name))]
    controlled = [Controlled(k.list, k.no, k.name, k.cas, k.category)
                  for k in db.scalars(select(ControlledChemical).order_by(ControlledChemical.list, ControlledChemical.no))]
    if not processes and not chemicals:
        return None                     # 库里还没放进目录：先用自带的
    _module_cache, _module_cache_bind = Catalog(processes, chemicals, controlled), bind
    return _module_cache


def catalog(db: Any = None) -> Catalog:
    for source in (_source, from_module):
        if source is None:
            continue
        try:
            got = source(db)
        except Exception:  # noqa: BLE001 那一块出错就用自带的目录，查还是能查
            got = None
        if got is not None:
            return got
    return builtin()


def listed(db: Any, cas: str) -> bool | None:
    """这个 CAS 号在不在《危险化学品目录》里。目录是空的返回 None。"""
    cat = catalog(db)
    return None if not cat.chemicals else cas in cat.cas_set


@dataclass
class ChemResult:
    query: str
    rows: list[Chemical]
    controlled: list[Controlled]
    suggest: list[Chemical]


def lookup_chemical(db: Any, query: str) -> ChemResult:
    cat = catalog(db)
    rows = find_chemical(query, cat.chemicals)
    main = next((r for r in rows if not r.sub), rows[0] if rows else None)
    names = [query]
    if main is not None:
        names += [main.name, *[a for a in main.aliases.split("；") if a]]
    cas = query.strip() if is_cas(query) else (main.cas if main is not None else None)
    ctl = find_controlled(cas, names, cat.controlled)
    sug = suggest(query, cat.chemicals) if not rows else []
    return ChemResult(query, rows, ctl, sug)
