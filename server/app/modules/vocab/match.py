"""员工填客户名称时的核对（老系统 Logic/CustomerNameMatch.cs），纯逻辑。

名单本身不给，只回答「名单里有没有这个名字」，没有的话最多提示 3 个相近的，免得写错一个字就多出一个客户。
只写「有限公司」「化工」这类谁都沾边的字，不提示——不能拿它来翻名单。
"""
from __future__ import annotations

import re
from collections.abc import Iterable

MAX_SIMILAR = 3

_ALIAS_SPLIT = re.compile(r"[、,，;；/|\n]")
_SUFFIX = re.compile("(科技股份有限公司|股份有限公司|有限责任公司|科技有限公司|集团有限公司|有限公司|集团|公司|大学|学院|研究院|研究所|化工|科技)$")


def split_aliases(aliases: str | None) -> list[str]:
    """别名一栏拆开：顿号、逗号、分号、斜杠、竖线、换行都算分隔。"""
    out: list[str] = []
    for a in _ALIAS_SPLIT.split(aliases or ""):
        a = a.strip()
        if a and a not in out:
            out.append(a)
    return out


def stem(name: str) -> str:
    """去掉「有限公司」「大学」这类后缀，剩下能认出是谁的那部分。"""
    while True:
        nxt = _SUFFIX.sub("", name)
        if nxt == name:
            return name
        name = nxt


def customer_name_match(typed: str | None, known: Iterable[tuple[str, str | None]]) -> tuple[bool, list[str]]:
    """返回（名单里有没有一模一样的，相近的名字最多 3 个）。``known`` 是（名称，别名）。"""
    name = (typed or "").strip()
    if len(name) < 2:
        return False, []
    rows = list(known)
    if any(k == name for k, _ in rows):
        return True, []
    s = stem(name)
    similar: list[str] = []
    for k, aliases in rows:
        ks = stem(k)
        if (name in split_aliases(aliases)
                or (len(s) >= 2 and k.startswith(s))
                or (len(s) >= 3 and s in k)
                or (len(ks) >= 3 and ks in name)):
            if k not in similar:
                similar.append(k)
    similar.sort(key=lambda n: abs(len(n) - len(name)))
    return False, similar[:MAX_SIMILAR]
