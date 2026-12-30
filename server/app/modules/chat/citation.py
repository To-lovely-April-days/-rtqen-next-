"""回答出来以后的通用核对（照老系统 CitationCheck 翻的）：

- 引用编号（[1]、[1][2]、[1,2]）有没有对应的依据；
- 带单位的数字是不是真出现在它引用的原文里（或者是计算工具算出来的）。只看「说的数字有没有出处」；
- 给每段被引用的原文挑出和回答最相关的一两句，右侧高亮用。
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

_CITE_GROUP = re.compile(r"\[(\d{1,3}(?:\s*[,，、]\s*\d{1,3})*)\]")
# 单位：拉丁字母/符号单位，加上常见中文单位。只核对带单位的数（「2 个项目」这类计数不核）
_UNIT = r"(?:万元|元|万|天|周|个月|小时|分钟|吨|升|毫米|摄氏度|年|[A-Za-zμ℃°%‰²³][A-Za-z0-9μ℃°%‰²³/·.]*)"
_RANGE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[-–—~～至到]\s*(\d+(?:\.\d+)?)\s*(" + _UNIT + ")")
_SINGLE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(" + _UNIT + ")")
_ANY_NUMBER = re.compile(r"(?<![\d.])\d+(?:\.\d+)?")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_LIST_MARK = re.compile(r"^\s*(?:[-*+]|\d+[.、)])\s+")
_SENT_END = re.compile(r"[。！？；;!?\n](?:\s*\[[\d,，、\s]+\])*")
_OPEN_BRACKET = re.compile(r"\s*\[")
_SEGMENT = re.compile(r"[^。！？；;\n|]+[。！？；;]?")


def cited(answer: str) -> list[int]:
    """回答里引用了哪些编号（不重复，按出现先后）。"""
    out: list[int] = []
    for m in _CITE_GROUP.finditer(answer or ""):
        for x in re.split(r"[,，、\s]+", m.group(1)):
            if x and int(x) not in out:
                out.append(int(x))
    return out


@dataclass
class Issue:
    value: str
    refs: list[int]
    sentence: str


@dataclass
class Report:
    checked: int = 0
    verified: int = 0
    issues: list[Issue] = field(default_factory=list)
    missing_refs: list[int] = field(default_factory=list)


def _normalize_digits(s: str) -> str:
    out = []
    for ch in s:
        if "０" <= ch <= "９":
            out.append(chr(ord("0") + ord(ch) - ord("０")))
        elif ch == "．":
            out.append(".")
        else:
            out.append(ch)
    return _THOUSANDS.sub("", "".join(out))


def _parse(s: str) -> float:
    return round(float(s), 6)


def numbers(text: str) -> list[float]:
    """一段原文里所有数字（全角转半角、去千分位）。"""
    return [_parse(m.group(0)) for m in _ANY_NUMBER.finditer(_normalize_digits(text or ""))]


def sentences(text: str) -> list[str]:
    """按句切：句号、问号、分号、换行；引用编号跟在句末标点后面时归前一句。"""
    text = _normalize_digits(text or "")
    parts: list[str] = []
    last = 0
    for m in _SENT_END.finditer(text):
        end = m.end()
        if _OPEN_BRACKET.match(text, end):      # 后面还跟着方括号：不在这里断
            continue
        parts.append(text[last:end])
        last = end
    parts.append(text[last:])
    return [p.strip() for p in parts if p.strip()]


def _clip(s: str) -> str:
    s = s.strip()
    return s if len(s) <= 80 else s[:80] + "…"


def verify(answer: str, evidence: Mapping[int, str], computed: Iterable[float] = ()) -> Report:
    """核对。``evidence``：编号 → 原文；``computed``：计算工具算出来的数（以及它用到的数），这些算有出处。"""
    all_cited = cited(answer)
    report = Report(missing_refs=[n for n in all_cited if n not in evidence])
    computed_pool = {round(float(c), 6) for c in computed}
    for sentence in sentences(answer):
        refs = [n for n in cited(sentence) if n in evidence]
        if not refs:
            continue                       # 没引用的句子不核（通用知识、追问清单等）
        body = _LIST_MARK.sub("", _CITE_GROUP.sub(" ", sentence))    # 列表序号不算数字
        pool = set(computed_pool)
        for n in refs:
            pool.update(numbers(evidence[n]))
        taken: list[tuple[int, int]] = []
        for m in _RANGE.finditer(body):
            taken.append((m.start(), m.end()))
            a, b = _parse(m.group(1)), _parse(m.group(2))
            report.checked += 1
            if a in pool and b in pool:
                report.verified += 1
            else:
                report.issues.append(Issue(m.group(0).strip(), refs, _clip(sentence)))
        for m in _SINGLE.finditer(body):
            if any(s <= m.start() < e for s, e in taken):
                continue
            v = _parse(m.group(1))
            if m.group(2) == "年" and (v < 1990 or v > 2100):
                continue                   # 数字 + 年：只有像年份的才核（老系统就是这样）
            report.checked += 1
            if v in pool:
                report.verified += 1
            else:
                report.issues.append(Issue(m.group(0).strip(), refs, _clip(sentence)))
    return report


def _is_punct(ch: str) -> bool:
    return unicodedata.category(ch).startswith("P")


def _bigrams(s: str) -> set[str]:
    t = re.sub(r"\s+|\[\d+\]", "", s)
    return {t[i:i + 2] for i in range(len(t) - 1) if not _is_punct(t[i]) and not _is_punct(t[i + 1])}


def sentences_citing(answer: str, n: int) -> list[str]:
    """回答里引用了 n 的句子。"""
    return [s for s in sentences(answer) if n in cited(s)]


def highlights(chunk_text: str, citing_sentences: Iterable[str], max_spans: int = 2) -> list[dict[str, int]]:
    """在一段被引用的原文里，挑出和引用它的回答句子最相关的一两句（数字吻合优先，再看字面重合）。
    返回 [{"start": 起点, "length": 长度}]，按位置先后。"""
    answer_side = "\n".join(citing_sentences)
    if not answer_side or not chunk_text:
        return []
    answer_nums = set(numbers(_CITE_GROUP.sub(" ", answer_side)))
    answer_grams = _bigrams(answer_side)
    segs: list[tuple[int, int, float]] = []
    for m in _SEGMENT.finditer(chunk_text):
        seg = m.group(0)
        if len(seg.strip()) < 4:
            continue
        nums = sum(1 for x in numbers(seg) if x in answer_nums)
        grams = _bigrams(seg)
        overlap = (sum(1 for g in grams if g in answer_grams) / len(grams)) if grams else 0.0
        if nums == 0 and overlap < 0.25:
            continue
        lead = len(seg) - len(seg.lstrip())
        segs.append((m.start() + lead, len(seg.strip()), nums * 3 + overlap * 2))
    best = sorted(segs, key=lambda s: -s[2])[:max_spans]
    return [{"start": s, "length": n} for s, n, _ in sorted(best)]
