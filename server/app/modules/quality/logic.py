"""回答质量的纯逻辑（老系统 Logic/QualityLogic.cs）：测试题打分、「系统看出来的」事实、两次跑分之间改了什么。"""
from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# ── 测试题打分 ───────────────────────────────────────────
# 查得准 = 题目要求查到的资料/项目都出现在这次的依据里；
# 答得全 = 每条要点（| 隔开的几种说法任一）都在回答里，且该问的问了。

_PUNCT = re.compile(r"[\s，,。．.、；;：:（）()\[\]「」“”\"'·\-—_/]+")


def norm(s: str | None) -> str:
    return _PUNCT.sub("", unicodedata.normalize("NFKC", s or "").lower())


@dataclass(frozen=True)
class Card:
    title: str | None = None
    file_name: str | None = None
    project_no: str | None = None
    used: bool = False


@dataclass
class Score:
    retrieval_ok: bool | None
    answer_ok: bool | None
    ask_ok: bool
    missing_points: list[str] = field(default_factory=list)
    found_docs: list[str] = field(default_factory=list)


def grade(expect_docs: Sequence[str], expect_projects: Sequence[str], expect_points: Sequence[str], expect_ask: bool,
          answer: str, cards: Sequence[Card], asked: bool) -> Score:
    def found(needle: str) -> bool:
        n = norm(needle)
        return bool(n) and any(n in norm(c.title) or n in norm(c.file_name) or norm(c.project_no) == n for c in cards)

    targets = [t for t in [*expect_docs, *expect_projects] if t and t.strip()]
    retrieval = None if not targets else all(found(t) for t in targets)

    a = norm(answer)
    points = [p for p in expect_points if p and p.strip()]
    missing = [p for p in points if not any(norm(x) in a for x in (y.strip() for y in p.split("|")) if x)]
    ask_ok = asked == expect_ask
    answer_ok: bool | None = (not missing and ask_ok) if points else (ask_ok if expect_ask else None)

    found_docs: list[str] = []
    for c in cards:
        t = c.title or c.file_name or c.project_no
        if t and t.strip() and t not in found_docs:
            found_docs.append(t)
    return Score(retrieval, answer_ok, ask_ok, missing, found_docs[:12])


# ── 「系统看出来的」：按一条回答存下的记录核对出来的事实，不让模型猜原因 ──────

# 「0 个项目」「没有相关规范」「没读到内容」「代号不对」这类步骤结果都算没查到（和前端小人冒汗的判断一致）
_EMPTY = re.compile(r"^(0\s|没|无|空)|不对")
# 搜资料的步骤不在这里重复说（按分数、按「搜到没引用」另说）
_SEARCH_DOC_TOOLS = ("search_documents", "search_standards", "search_knowledge")


def _s(obj: Any, key: str) -> str | None:
    v = obj.get(key) if isinstance(obj, dict) else None
    return v if isinstance(v, str) else None


def _num(obj: Any, key: str) -> float | None:
    v = obj.get(key) if isinstance(obj, dict) else None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def issue_facts(payload: Any, threshold: float) -> list[str]:
    facts: list[str] = []
    if isinstance(payload, str):
        if not payload.strip():
            return facts
        try:
            payload = json.loads(payload)
        except ValueError:
            return facts
    if not isinstance(payload, dict):
        return facts

    if payload.get("interrupted") is True:
        facts.append("这条回答中途断了，没有答完。")

    searches = payload.get("searches")
    if isinstance(searches, list):
        for s in searches:
            if not isinstance(s, dict):
                continue                          # 新系统这里存的可能只是搜索词，没有分数：不说
            q = _s(s, "query")
            found = int(_num(s, "found") or 0)
            top = _num(s, "top")
            if found == 0 and top is not None and top > 0:
                if threshold - top <= 0.1:
                    facts.append(f"搜「{q}」时最相关的一段 {top:.2f}，比「没找到」的门槛 {threshold:.2f} 只低一点，被挡在外面了。")
                else:
                    facts.append(f"搜「{q}」时最相关的一段只有 {top:.2f}，门槛是 {threshold:.2f}，资料里可能确实没有，或者叫法不一样。")
            elif found == 0:
                facts.append(f"搜「{q}」一段都没搜到。")

    steps = payload.get("steps")
    if isinstance(steps, list):
        for st in steps:
            if not isinstance(st, dict):
                continue
            label = _s(st, "label") or _s(st, "tool") or "一步"
            result = _s(st, "result") or ""
            detail = _s(st, "detail")
            if _s(st, "status") == "error":
                facts.append(f"「{label}」这一步出错了{'：' + result if result else ''}。")
            elif _EMPTY.search(result) and _s(st, "tool") not in _SEARCH_DOC_TOOLS:
                facts.append(f"「{label}」{'（' + detail + '）' if detail and detail.strip() else ''}返回「{result}」。")

    ev = payload.get("evidence")
    if isinstance(ev, dict):
        used = len(ev["used"]) if isinstance(ev.get("used"), list) else 0
        other = len(ev["other"]) if isinstance(ev.get("other"), list) else 0
        if used == 0 and other > 0:
            facts.append(f"搜到了 {other} 段资料，但回答一段都没引用。")

    vf = payload.get("verify")
    if isinstance(vf, dict) and isinstance(vf.get("issues"), list):
        for i in vf["issues"][:3]:
            facts.append(f"回答里的「{_s(i, 'value')}」在引用的原文里核对不上。")
    return facts


# ── 两次跑分之间改了什么：比两份配置快照，写成人话，一行一项 ──────────────

# 快照里的键 → 界面上的叫法。数字类的写增减，其余写「旧 → 新」
CONFIG_ITEMS: tuple[tuple[str, str, bool], ...] = (
    ("retrieval.score_threshold", "「没找到」门槛", False),
    ("retrieval.recall_top_k", "召回条数", False),
    ("retrieval.rerank_top_n", "重排保留", False),
    ("assistant.search_top_k", "每次给模型几段", False),
    ("assistant.context_chars", "上下文字数", False),
    ("eval.level", "按哪一档跑", False),
    ("assistant.level.default", "默认档位", False),
    ("assistant.level.fast.effort", "快速档思考强度", False),
    ("assistant.level.standard.effort", "标准档思考强度", False),
    ("assistant.level.deep.effort", "深度档思考强度", False),
    ("assistant.level.standard.rounds", "标准档最多查几轮", False),
    ("assistant.level.standard.temperature", "标准档温度", False),
    ("model.chat.context_tokens", "上下文长度", False),
    ("model.chat.name", "对话模型", False),
    ("model.embedding.name", "向量模型", False),
    ("model.rerank.name", "重排模型", False),
    ("parser.backend", "解析方式", False),
    ("count.docs", "资料", True),
    ("count.aliases", "别名", True),
    ("count.terms", "术语", True),
    ("count.questions", "测试题", True),
)


def _int(s: str | None) -> int | None:
    try:
        return int(s) if s is not None else None
    except ValueError:
        return None


def describe_changes(prev: Mapping[str, str] | None, cur: Mapping[str, str]) -> list[str]:
    lines: list[str] = []
    if prev is None:
        return lines
    for key, label, count in CONFIG_ITEMS:
        a, b = prev.get(key), cur.get(key)
        if (a or "") == (b or ""):
            continue
        x, y = _int(a), _int(b)
        if count and x is not None and y is not None:
            lines.append(f"{label} {'+' if y >= x else ''}{y - x}")
        else:
            lines.append(f"{label} {a or '（默认）'} → {b or '（默认）'}")
    return lines


LEVELS = ("auto", "fast", "standard", "deep")


def parse_level(level: str | None) -> str:
    """按哪一档跑：auto / fast / standard / deep；别的、没给的都当 auto（和员工一样按默认）。"""
    v = (level or "").strip().lower()
    return v if v in LEVELS else "auto"
