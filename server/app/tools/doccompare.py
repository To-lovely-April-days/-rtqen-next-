"""文件对比（照搬老系统 DocCompare）：把 A（如需求书）切成一条条，每条在 B（如我们的方案）里找最像的那段，配成对交给模型判断。

只做「找对应」，满足不满足由模型看原文判断——不写任何业务规则。
"""
from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

# 按换行、句末标点切；段内的「（1）（2）」也切开。不按句中数字切——「不低于 2.5 MPa」里的 2.5 不是条款号
_SPLIT = re.compile(r"\n+|(?<=[。；;])\s*|(?=[（(]\d{1,2}[)）])")
_WS = re.compile(r"\s+")


@dataclass
class Item:
    index: int
    text: str
    where: str | None


@dataclass
class Pair:
    a: Item
    b: Item | None
    score: float


def split_clauses(blocks: list[tuple[str, str | None]], max_len: int = 220) -> list[Item]:
    """按条款编号、换行、句号切条；太短的并到前一条。"""
    items: list[Item] = []
    for text, where in blocks:
        for raw in _SPLIT.split(text or ""):
            t = (raw or "").strip()
            if not t:
                continue
            if len(t) < 8 and items:
                items[-1].text += t
                continue
            items.append(Item(len(items) + 1, t[:max_len] + "…" if len(t) > max_len else t, where))
    return items


def _is_punct(ch: str) -> bool:
    return unicodedata.category(ch).startswith("P")


def _grams(s: str) -> set[str]:
    t = _WS.sub("", (s or "").lower())
    return {t[i:i + 2] for i in range(len(t) - 1) if not _is_punct(t[i]) and not _is_punct(t[i + 1])}


def match(a: list[Item], b: list[Item]) -> list[Pair]:
    b_grams = [_grams(x.text) for x in b]
    out: list[Pair] = []
    for x in a:
        g = _grams(x.text)
        best, score = -1, 0.0
        for i, bg in enumerate(b_grams):
            if not g or not bg:
                continue
            sc = len(g & bg) / math.sqrt(len(g) * len(bg))
            if sc > score:
                score, best = sc, i
        out.append(Pair(x, b[best] if best >= 0 and score >= 0.08 else None, round(score, 3)))
    return out
