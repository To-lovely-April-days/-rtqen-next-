"""文献任务的范围、进度和各段要模型做的事（老系统 Logic/LitPlan.cs）：筛选、读全文摘条件、整理结论。
只放和数据库、网络无关的部分，方便单独测。提示词是老系统里调过的原话。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.modules.chat import citation


def clip(s: str | None, limit: int) -> str:
    s = s or ""
    return s if len(s) <= limit else s[:limit] + "…"


def _uniq(items: list[str], *, casefold: bool = False) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        k = x.casefold() if casefold else x
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def _as_int(v: Any, default: int) -> int:
    if isinstance(v, bool):
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


@dataclass
class Spec:
    """范围：用户在对话里的卡片上确认过（可以改）。"""

    topic: str = ""                                   # 查什么（一句话）
    keywords: list[str] = field(default_factory=list)  # 关键词，中英文都要有（英文检索效果更好）
    papers: bool = True
    patents: bool = True
    max_papers: int = 40                              # 最多检索多少篇
    max_full: int = 15                                # 最多读多少篇全文
    minutes: int = 30                                 # 时间上限（分钟），到了就用已经读到的整理
    fields: list[str] = field(default_factory=list)   # 对比表的几列（每篇摘这几项），如「工段、温度、压力、停留时间」
    purpose: str = ""                                 # 交什么、给谁用（如「5 m³ 预缩聚釜选型参考」）

    def clamp(self) -> "Spec":
        """把范围收在能跑完的大小里；关键词、列去重去空。"""
        self.topic = clip((self.topic or "").strip(), 200)
        self.purpose = clip((self.purpose or "").strip(), 200)
        kws = [clip(str(k).strip(), 80) for k in self.keywords or [] if isinstance(k, (str, int, float))]
        self.keywords = _uniq([k for k in kws if k], casefold=True)[:6]
        fs = [clip(str(f).strip(), 16) for f in self.fields or [] if isinstance(f, (str, int, float))]
        self.fields = _uniq([f for f in fs if f and f != "page"])[:6]
        if not self.fields:
            self.fields = ["条件", "结果"]
        if not self.keywords and self.topic:
            self.keywords = [clip(self.topic, 80)]
        self.max_papers = max(10, min(60, self.max_papers))
        self.max_full = max(0, min(min(20, self.max_papers), self.max_full))
        self.minutes = max(10, min(60, self.minutes))
        self.papers, self.patents = bool(self.papers), bool(self.patents)
        if not self.papers and not self.patents:
            self.papers = True
        return self

    @classmethod
    def from_dict(cls, d: Any) -> "Spec":
        """界面、库里的那份（camelCase 的键）→ Spec。缺的用默认值。"""
        d = d if isinstance(d, dict) else {}

        def strs(key: str) -> list[str]:
            v = d.get(key)
            return [str(x) for x in v if x is not None and not isinstance(x, (dict, list))] if isinstance(v, list) else []

        return cls(topic=str(d.get("topic") or ""), keywords=strs("keywords"),
                   papers=d.get("papers") is not False, patents=d.get("patents") is not False,
                   max_papers=_as_int(d.get("maxPapers"), 40), max_full=_as_int(d.get("maxFull"), 15),
                   minutes=_as_int(d.get("minutes"), 30), fields=strs("fields"), purpose=str(d.get("purpose") or ""))

    def to_dict(self) -> dict[str, Any]:
        return {"topic": self.topic, "keywords": list(self.keywords), "papers": self.papers, "patents": self.patents,
                "maxPapers": self.max_papers, "maxFull": self.max_full, "minutes": self.minutes,
                "fields": list(self.fields), "purpose": self.purpose}


@dataclass
class Item:
    """检索到的一篇。"""

    n: int = 0
    kind: str = ""                 # 论文 / 专利
    title: str = ""
    meta: str = ""
    year: str = ""
    abstract: str = ""
    url: str = ""
    full_url: str | None = None
    relevant: bool = False
    why: str | None = None
    full: bool = False             # 读的是全文（否则只读了摘要）
    read: bool = False
    pages: int = 0
    rows: list[dict[str, str]] = field(default_factory=list)     # 摘出的条件：每行是「列名 → 值」，可带 page
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"n": self.n, "kind": self.kind, "title": self.title, "meta": self.meta, "year": self.year,
                "abstract": self.abstract, "url": self.url, "fullUrl": self.full_url, "relevant": self.relevant,
                "why": self.why, "full": self.full, "read": self.read, "pages": self.pages, "rows": self.rows,
                "note": self.note}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Item":
        return cls(n=_as_int(d.get("n"), 0), kind=str(d.get("kind") or ""), title=str(d.get("title") or ""),
                   meta=str(d.get("meta") or ""), year=str(d.get("year") or ""), abstract=str(d.get("abstract") or ""),
                   url=str(d.get("url") or ""), full_url=d.get("fullUrl") if isinstance(d.get("fullUrl"), str) else None,
                   relevant=bool(d.get("relevant")), why=d.get("why") if isinstance(d.get("why"), str) else None,
                   full=bool(d.get("full")), read=bool(d.get("read")), pages=_as_int(d.get("pages"), 0),
                   rows=[r for r in d.get("rows") or [] if isinstance(r, dict)],
                   note=d.get("note") if isinstance(d.get("note"), str) else None)


@dataclass
class Progress:
    """进度：界面上那张任务卡照着画。"""

    stage: str = "search"          # search 检索 · screen 筛选 · download 下全文 · read 读全文 · organize 整理 · done 做完
    found: int = 0
    relevant: int = 0
    full_wanted: int = 0           # 打算下全文的篇数（相关、有开放全文的，不超过上限）
    downloaded: int = 0
    read: int = 0                  # 读完全文的篇数
    bytes: int = 0
    sandbox: bool = True           # PDF 在文献沙箱里解析（在后端解析时记 false）
    notes: list[str] = field(default_factory=list)
    logs: list[dict[str, Any]] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)

    def add(self, text: str, detail: str | None = None) -> None:
        self.logs.insert(0, {"at": datetime.now(timezone.utc).isoformat(), "text": clip(text, 120),
                             "detail": None if detail is None else clip(detail, 120)})
        del self.logs[12:]

    def to_dict(self) -> dict[str, Any]:
        return {"stage": self.stage, "found": self.found, "relevant": self.relevant, "fullWanted": self.full_wanted,
                "downloaded": self.downloaded, "read": self.read, "bytes": self.bytes, "sandbox": self.sandbox,
                "notes": list(self.notes), "logs": list(self.logs), "items": [i.to_dict() for i in self.items]}

    @classmethod
    def from_dict(cls, d: Any) -> "Progress":
        d = d if isinstance(d, dict) else {}
        return cls(stage=str(d.get("stage") or "search"), found=_as_int(d.get("found"), 0),
                   relevant=_as_int(d.get("relevant"), 0), full_wanted=_as_int(d.get("fullWanted"), 0),
                   downloaded=_as_int(d.get("downloaded"), 0), read=_as_int(d.get("read"), 0),
                   bytes=_as_int(d.get("bytes"), 0), sandbox=d.get("sandbox") is not False,
                   notes=[str(x) for x in d.get("notes") or []],
                   logs=[x for x in d.get("logs") or [] if isinstance(x, dict)],
                   items=[Item.from_dict(x) for x in d.get("items") or [] if isinstance(x, dict)])


# ── 筛选 ────────────────────────────────────────────────

def screen_prompt(s: Spec) -> str:
    return (f"你在帮工程师做文献调研。调研：{s.topic}。要对比：{'、'.join(s.fields)}。\n"
            "下面是检索到的论文和专利（编号、标题、摘要）。逐篇判断和这次调研有没有关系：有没有可能给出要对比的那几项。\n"
            '只输出一个 JSON 数组，不要别的文字：[{"n":1,"relevant":true,"why":"讲连续缩聚的工艺条件"}]\n'
            "why 用中文，不超过 20 字。每篇都要判断。\n")


def screen_input(items: list[Item]) -> str:
    return "".join(f"[{it.n}] {it.kind}｜{it.title}（{it.meta}）\n{clip(it.abstract, 400)}\n\n" for it in items)


def _json_array(raw: str | None) -> list[Any] | None:
    if not raw or not raw.strip():
        return None
    a, b = raw.find("["), raw.rfind("]")
    if a < 0 or b <= a:
        return None
    try:
        v = json.loads(raw[a:b + 1])
    except ValueError:
        return None
    return v if isinstance(v, list) else None


def _str(o: Any, name: str) -> str:
    v = o.get(name) if isinstance(o, dict) else None
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return ""


def parse_screen(raw: str | None) -> dict[int, tuple[bool, str | None]]:
    """编号 → (相关不相关, 理由)。解析不了返回空。"""
    out: dict[int, tuple[bool, str | None]] = {}
    for x in _json_array(raw) or []:
        if not isinstance(x, dict) or isinstance(x.get("n"), bool) or not isinstance(x.get("n"), int):
            continue
        why = _str(x, "why")
        out[x["n"]] = (x.get("relevant") is True, clip(why, 30) if why else None)
    return out


# ── 读全文：摘条件 ────────────────────────────────────────

def extract_prompt(s: Spec) -> str:
    example = ",".join(f'"{f}":"…"' for f in s.fields)
    return (f"从这篇文献里摘出和调研有关的条件。调研：{s.topic}。\n"
            f"要摘的项：{'、'.join(s.fields)}。每项照原文写数值和单位；原文没写的写「—」。\n"
            "一篇里有几组条件（不同工段、不同实施例）就写几行，最多 6 行。只摘原文明确写了的，不推算、不换算。\n"
            "page 写这组条件在第几页（原文里有「[第 N 页]」标记；没有就空着）。\n"
            f'只输出一个 JSON 对象，不要别的文字：{{"rows":[{{{example},"page":"3"}}],"note":"一句话说这篇讲什么，不超过 40 字"}}\n'
            '和调研无关就输出 {"rows":[],"note":"…"}。\n')


def parse_extract(raw: str | None, fields: list[str], source: str) -> tuple[list[dict[str, str]], str | None]:
    """解析摘出来的条件；每个值里的数字必须在原文里出现过，对不上的值换成「—」（不让编的数进对比表）。全是「—」的行丢掉。"""
    rows: list[dict[str, str]] = []
    raw = raw or ""
    a, b = raw.find("{"), raw.rfind("}")
    if a < 0 or b <= a:
        return rows, None
    try:
        o = json.loads(raw[a:b + 1])
    except ValueError:
        return rows, None
    if not isinstance(o, dict):
        return rows, None
    note = _str(o, "note")
    note = clip(note, 60) if note else None
    arr = o.get("rows")
    if not isinstance(arr, list):
        return rows, note
    said = set(citation.numbers(source))
    for r in arr[:6]:
        if not isinstance(r, dict):
            continue
        row: dict[str, str] = {}
        has_value = False
        for f in fields:
            v = clip(_str(r, f), 40)
            if not v or v in ("—", "-"):
                row[f] = "—"
                continue
            nums = citation.numbers(v)
            if nums and not all(n in said for n in nums):
                row[f] = "—"
                continue
            row[f] = v
            has_value = True
        if not has_value:
            continue
        page = _str(r, "page")
        if 0 < len(page) <= 6:
            row["page"] = page
        rows.append(row)
    return rows, note


def row_brief(row: dict[str, str], fields: list[str]) -> str:
    """一行条件的简短说法（进度里「刚才在做」那几行用）：取前三项有值的。"""
    return " · ".join([row[f] for f in fields if row.get(f) not in (None, "—")][:3])


# ── 整理 ────────────────────────────────────────────────

def summary_prompt(s: Spec) -> str:
    purpose = f"用途：{s.purpose}。" if s.purpose else ""
    advice = (f"然后「### 对{clip(s.purpose, 30)}的意思」：两到四条建议，每条一行，写清依据。" if s.purpose
              else "然后「### 怎么用」：两到四条建议，每条一行，写清依据。")
    return (f"你在给工程师写文献调研的结论。调研：{s.topic}。{purpose}\n"
            "下面是各篇摘出的条件（编号、来源、读的是全文还是只读了摘要）。只根据这些数据写，不加数据里没有的数。\n"
            "格式（Markdown，不要表格，系统另附对比表）：\n"
            "第一行「结论：……」一到两句。\n"
            "然后「### 条件范围（读了全文的 N 篇）」：每项一行「- 名称：范围 [编号][编号]」，范围只算读了全文的；只读了摘要的另起一行说明。\n"
            f"{advice}\n"
            "最后一行「本结论根据公开文献整理，正式设计以有资质的设计单位为准。」\n"
            "引用写 [编号]，和下面的编号一致。\n")


def summary_input(s: Spec, read: list[Item]) -> str:
    lines: list[str] = []
    for it in read:
        year = f" · {it.year}" if it.year else ""
        lines.append(f"[{it.n}] {it.kind}{year}｜{it.title}｜{'读了全文' if it.full else '只读了摘要'}")
        for r in it.rows:
            page = f"（第 {r['page']} 页）" if "page" in r else ""
            lines.append("  - " + "；".join(f"{f} {r.get(f, '—')}" for f in s.fields) + page)
        if not it.rows and it.note:
            lines.append("  - " + it.note)
    return "\n".join(lines) + ("\n" if lines else "")


_YEAR = re.compile(r"\b(19|20)\d{2}\b")


def year_of(meta: str) -> str:
    """年份：从「期刊 · 2021 · 被引 12」里取。"""
    m = _YEAR.search(meta or "")
    return m.group(0) if m else ""


def title_key(title: str) -> str:
    """去重用：标题只留字母数字和汉字，转小写。"""
    return "".join(ch for ch in (title or "").lower() if ch.isalnum())
