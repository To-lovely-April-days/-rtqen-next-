"""帮助模型听懂问题的提示（老系统 Logic/QuestionHints.cs）：问题里出现的别名、客户简称、口语单位，对到公司的标准说法。

只给「可能是什么」的提示，最后怎么理解由模型结合上下文判断；拿不准的由它去问。全部来自词表数据，不针对具体业务写规则。

词表里的别名就是靠这里起作用的：每一问之前把对出来的几行附给模型（``overlay.prompt_context``），「加别名」这种改法才有效果。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.terms.models import Term, TermStatus
from app.modules.vocab.match import split_aliases
from app.modules.vocab.models import VocabTerm

CUSTOMER = "客户"
KINDS = {"customer_name": CUSTOMER, "device_type": "设备", "common_term": "常用说法"}


@dataclass(frozen=True)
class TermEntry:
    """公司词表里的一个说法：标准说法 + 别名（客户简称、内部叫法、手误、英文…）。"""

    kind: str
    value: str
    aliases: tuple[str, ...] = ()


def _n(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "").lower()


def _cjk(c: str) -> bool:
    return "\u4e00" <= c <= "\u9fff"


def alias_hits(question: str, terms: Iterable[TermEntry]) -> list[tuple[str, TermEntry]]:
    """别名命中：问题里写的是别名、没写标准说法。"""
    q = _n(question)
    hits: list[tuple[str, TermEntry]] = []
    for t in terms:
        if _n(t.value) in q:
            continue
        for a in t.aliases:
            n = _n(a)
            if len(a) < 2 or n not in q:
                continue
            # 英文、型号类别名要整词出现，免得 "PP" 命中 "PPL"
            if re.search(r"[A-Za-z]", a) and not re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", q):
                continue
            hits.append((a, t))
            break
    return hits                       # 同一个说法对到多个标准说法，都保留，让模型判断


def abbreviations(question: str, customers: Iterable[TermEntry]) -> list[tuple[str, list[str]]]:
    """客户名称的两字简称（「华东理工大学」→「华理」「华工」…）：首字 + 后面任意一字，且不是原名里连着的两个字。
    只在问题里没写全称、也没写已登记别名时才提示，可能对到多家时全列出来。"""
    q = _n(question)
    found: dict[str, list[str]] = {}
    for c in customers:
        name = c.value.strip()
        if len(name) < 4 or not _cjk(name[0]) or name[0] not in q or _n(name) in q or any(_n(a) in q for a in c.aliases):
            continue
        for ch in name[2:]:
            ab = name[0] + ch
            if not _cjk(ch) or ab in name or ab not in q:
                continue
            names = found.setdefault(ab, [])
            if name not in names:
                names.append(name)
    return list(found.items())


_KGF = re.compile(r"(\d+(?:\.\d+)?)\s*(?:个)?\s*公斤(?!重)")


def _short(v: float) -> str:
    return f"{v:.2f}".rstrip("0").rstrip(".")


def unit_hints(question: str | None) -> list[str]:
    """口语里的压力单位：「16 公斤」在说压力时一般指 16 kgf/cm²。"""
    out = []
    for m in _KGF.finditer(question or ""):
        v = float(m.group(1))
        out.append(f"「{m.group(0).strip()}」如果说的是压力，一般指 {_short(v)} kgf/cm² ≈ {_short(v * 0.0980665)} MPa（表压）；"
                   f"如果说的是重量，就是 {_short(v)} kg")
    return out


def _customers(terms: Sequence[TermEntry]) -> list[TermEntry]:
    return [t for t in terms if t.kind == CUSTOMER]


def build(question: str, terms: Sequence[TermEntry]) -> str:
    """拼成给模型看的几行提示；没有就返回空。"""
    lines = [f"「{said}」= {t.value}（{t.kind}）" for said, t in alias_hits(question, terms)[:12]]
    for said, names in abbreviations(question, _customers(terms))[:6]:
        lines.append(f"「{said}」可能是客户「{names[0]}」的简称" if len(names) == 1 else
                     f"「{said}」可能是这几家客户之一：{'、'.join(names[:5])}（从上下文判断不了就问用户）")
    lines += unit_hints(question)[:3]
    return "\n".join("- " + x for x in lines)


def expand(query: str, terms: Sequence[TermEntry]) -> str:
    """检索时把别名对到的标准说法并进搜索词，资料里写的是标准说法也能查到（搜资料的工具 search_knowledge 用）。"""
    add = [t.value for _, t in alias_hits(query, terms)]
    add += [names[0] for _, names in abbreviations(query, _customers(terms)) if len(names) == 1]
    add = list(dict.fromkeys(add))[:6]
    return query + " " + " ".join(add) if add else query


def entries(db: Session, *, customers: bool = True) -> list[TermEntry]:
    """公司词表里在用的说法，带别名。``customers=False``：不带客户名单（给外面的客户答问题时）。"""
    keys = [k for k, label in KINDS.items() if customers or label != CUSTOMER]
    rows = db.execute(select(VocabTerm.vocab_key, VocabTerm.value, VocabTerm.aliases).where(
        VocabTerm.is_active.is_(True), VocabTerm.vocab_key.in_(keys)).limit(5000)).all()
    return [TermEntry(KINDS[k], v, tuple(split_aliases(a))) for k, v, a in rows]


def term_pairs(db: Session) -> list[tuple[str, str]]:
    """已审定的中英对照（中文, 英文）。"""
    rows = db.execute(select(Term.zh, Term.en).where(Term.status == TermStatus.APPROVED)
                      .order_by(Term.created_at, Term.id).limit(2000)).all()
    return [(zh, en) for zh, en in rows]


def add_translations(query: str, pairs: Iterable[tuple[str, str]]) -> str:
    """搜索词里有审定过的术语，就把另一种语言的说法并进去，中文问也能查到英文资料（老系统 InjectTermsAsync）。最多加 8 个。"""
    low = query.lower()
    add: list[str] = []
    for zh, en in pairs:
        has_zh, has_en = zh in query, en.lower() in low
        if len(zh) >= 2 and has_zh and not has_en:
            add.append(en)
        elif len(en) >= 3 and has_en and not has_zh:
            add.append(zh)
    add = list(dict.fromkeys(add))[:8]
    return query + " " + " ".join(add) if add else query
