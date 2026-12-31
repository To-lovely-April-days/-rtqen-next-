"""资料夹里拖进来的文件，系统先按文件名猜好资料类型、客户、设备、年份（照搬老系统 DriveGuess.cs）。

不让人一个个填；猜错了在列表里改，主管审核时也能改。只在词表里有的取值里挑：
客户、设备按词表（含别名）在文件名里找，最长的那个算；资料类型按文件名里的字眼。
"""
from __future__ import annotations

import os
import re
from collections.abc import Collection, Iterable

# 资料类型的字眼（按顺序，先中先算）；词表里没有的类型跳过
_CATEGORY_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("技术协议", ("技术协议", "协议")),
    ("方案", ("方案",)),
    ("报价", ("报价",)),
    ("合同", ("合同", "回执")),
    ("生产任务单", ("任务单", "生产单")),
    ("图纸", ("图纸", "PID", "P&ID", "流程图", "外形图", "装配图", "布置图")),
    ("手册", ("手册", "说明书")),
    ("标准规范", ("标准", "规范", "GB", "HG/T", "NB/T", "JB/T")),
)

_YEAR_RE = re.compile(r"(?<!\d)20\d{2}(?!\d)")
_ALIAS_SPLIT = re.compile(r"[,，、;；]")


def _stem(file_name: str) -> str:
    return os.path.splitext(file_name)[0]


def _ext(file_name: str) -> str:
    return os.path.splitext(file_name)[1]


def category(file_name: str, known: Collection[str], fallback: str = "资料") -> str:
    """按文件名里的字眼猜资料类型；猜不出给「资料」（词表里没有「资料」就给词表的第一个）。"""
    name = _stem(file_name).lower()
    for cat, words in _CATEGORY_WORDS:
        if cat in known and any(w.lower() in name for w in words):
            return cat
    if _ext(file_name).lower() in (".dwg", ".dxf") and "图纸" in known:
        return "图纸"
    if fallback in known:
        return fallback
    return next(iter(known), fallback)


def pick(file_name: str, terms: Iterable[tuple[str, str | None]]) -> str | None:
    """词表取值（连同别名，别名用逗号、顿号分隔）里在文件名中出现的、最长的那个；都没有就 None。"""
    name = _stem(file_name).lower()
    best: str | None = None
    best_len = 0
    for value, aliases in terms:
        words = [value, *[w.strip() for w in _ALIAS_SPLIT.split(aliases or "") if w.strip()]]
        for w in words:
            if len(w) >= 2 and len(w) > best_len and w.lower() in name:
                best, best_len = value, len(w)
    return best


def year(file_name: str, this_year: int) -> int:
    """文件名里的年份（2000 到明年之间），没有就今年。"""
    for m in _YEAR_RE.finditer(file_name):
        y = int(m.group())
        if 2000 <= y <= this_year + 1:
            return y
    return this_year


def copy_name(file_name: str, taken: Collection[str]) -> str:
    """同一个文件夹里重名时另存一份的名字：「名字 (2).docx」「名字 (3).docx」……（不分大小写）"""
    stem, ext = _stem(file_name), _ext(file_name)
    lowered = {t.lower() for t in taken}
    i = 2
    while True:
        n = f"{stem} ({i}){ext}"
        if n.lower() not in lowered:
            return n
        i += 1
