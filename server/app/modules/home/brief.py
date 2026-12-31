"""首页每天的内容（老系统 Logic/HomeBrief.cs）：不同时段的一句问候（只说生活）、最要紧的几件正事。
正事的候选和上面的数字由系统从资料库等取出、算好；模型只挑重点、写那一句话，不编数字。
这里是纯逻辑：拼提示词、解析模型输出、模型不可用时的兜底。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Candidate:
    """一件可能跟这个人有关的事。badge 是系统算出的数字标记，facts 是交给模型看的事实。"""
    id: str
    kind: str
    emoji: str
    badge: str
    tone: str
    facts: str
    title: str
    detail: str
    action: str
    prompt: str


@dataclass(frozen=True)
class Line:
    title: str
    sub: str


@dataclass(frozen=True)
class Work:
    id: str
    emoji: str
    title: str
    badge: str
    tone: str
    detail: str
    action: str
    prompt: str


@dataclass
class Result:
    lines: dict[str, Line]
    work: list[Work]
    generated: bool


@dataclass
class Context:
    name: str
    role: str
    department: str | None
    now: datetime
    memories: list[str] = field(default_factory=list)
    recent_questions: list[str] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    drafts: int = 0


SLOTS = ("morning", "noon", "afternoon", "evening", "late", "friday")
_WEEK = "一二三四五六日"          # datetime.weekday()：周一 0


def prompt(c: Context) -> str:
    dept = f"，{c.department}" if c.department and c.department.strip() else ""
    parts = [
        "你是公司内部助手（化工实验设备公司：反应釜、高压釜、合成装置等）的吉祥物 HTLAB，要给同事写今天首页上的内容。",
        f"同事：{c.name}，{c.role}{dept}。今天是 {c.now.month} 月 {c.now.day} 日 星期{_WEEK[c.now.weekday()]}。",
        "语气：像一个靠谱、温和的同事，口语、简短、真诚，可以用 1 个表情符号点缀；不要鸡汤，不要说「作为 AI」，不要编造没给你的事实和数字。",
        "「lines」里的问候（大标题和小字）是首页最显眼的一句，老板、客户都可能看到，要得体：",
        "- 只说生活：天气和季节、吃饭喝水、休息、身体、周末、节气节日、通勤、家人、小小的好心情；",
        "- 不提工作和行业：不说设备、反应釜、报价、客户、项目、加班、截止、「在等你」这类催促的话；",
        "- 不开任何负面的玩笑：不说爆炸、着火、泄漏、事故、出错、挨骂、背锅、扣钱、熬夜、累，不调侃人。",
    ]
    if c.drafts > 0:
        parts.append(f"他还有 {c.drafts} 份没填完的文档。")
    if c.candidates:
        parts.append("今天可能跟他有关的事（编号 + 事实，数字已由系统算好）：")
        parts += [f"- {x.id}：{x.facts}" for x in c.candidates]
    else:
        parts.append("今天没有跟他有关的新变动。")
    parts.append("""只输出一个 JSON 对象，不要别的文字：
{
  "lines": {
    "morning":   {"title": "刚上班时的大标题（≤16字）", "sub": "一句小字（≤30字），说生活，不提工作"},
    "noon":      {"title": "...", "sub": "..."},
    "afternoon": {"title": "下午犯困时", "sub": "..."},
    "evening":   {"title": "快下班时", "sub": "..."},
    "late":      {"title": "晚上还在加班时", "sub": "..."},
    "friday":    {"title": "周五下午", "sub": "..."}
  },
  "work": [{"id": "上面的编号", "title": "一句话标题（≤24字）", "detail": "对他的影响或细节（≤36字）", "action": "按钮上的 2–4 个字", "prompt": "点按钮后替他发给助手的完整问题"}]
}
work 只从上面的编号里挑最要紧的，最多 3 件，没有就给空数组。""")
    return "\n".join(parts) + "\n"


# 首页问候不该出现的：事故、负面、催促的说法，以及工作和行业的词（问候只说生活）
_TABOO = re.compile(
    "炸|爆|着火|失火|起火|泄漏|漏了|事故|出事|中毒|受伤|死|翻车|崩|挂了|背锅|挨骂|骂|扣钱|罚|熬夜|通宵|累死|加班|截止|deadline|催|在等你|等着你|别偷懒|摸鱼|"
    "反应釜|釜|设备|压力容器|报价|客户|项目|订单|合同|图纸|标准|老板|领导|KPI|绩效", re.IGNORECASE)


def unfit(text: str | None) -> bool:
    """这句问候不得体（有不该出现的词）。"""
    return bool(text) and _TABOO.search(text) is not None


def fallback(c: Context) -> Result:
    """模型连不上时：系统写的平实台词（只说生活），正事按候选顺序取前 3 件。"""
    lines = {
        "morning": Line(f"早，{c.name} ☀️", "新的一天，先喝杯水，慢慢进入状态。"),
        "noon": Line("先去吃饭 🍜", "吃好饭，下午才有精神。"),
        "afternoon": Line("下午了，喝口水 ☕", "起来走两步，活动一下肩颈。"),
        "evening": Line("快下班了", "今天辛苦了，路上注意安全。"),
        "late": Line("这么晚还在，辛苦了 🌙", "早点休息。"),
        "friday": Line("周五啦 🎉", "周末好好歇歇，陪陪家人。"),
    }
    work = [Work(x.id, x.emoji, x.title, x.badge, x.tone, x.detail, x.action, x.prompt) for x in c.candidates[:3]]
    return Result(lines, work, False)


def _clip(v: Any, n: int) -> str:
    s = (v if isinstance(v, str) else "" if v is None else str(v)).strip()
    return s[:n]


def parse(raw: str | None, c: Context) -> Result:
    """模型输出 → 结果。缺的部分用兜底补上；work 只认候选里的编号，数字一律用系统的。"""
    fb = fallback(c)
    if not raw or not raw.strip():
        return fb
    text = raw
    think = text.lower().rfind("</think>")
    if think >= 0:
        text = text[think + 8:]
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        return fb
    try:
        o = json.loads(text[a:b + 1])
    except ValueError:
        return fb
    if not isinstance(o, dict):
        return fb

    lines = dict(fb.lines)
    lo = o.get("lines")
    if isinstance(lo, dict):
        for k in SLOTS:
            item = lo.get(k)
            if isinstance(item, dict):
                title = _clip(item.get("title"), 30)
                sub = _clip(item.get("sub"), 60)
                # 模型没守住（开了事故玩笑、提了工作行业）：这一段用系统写的平实台词，不让不得体的话上首页
                if title and not unfit(title) and not unfit(sub):
                    lines[k] = Line(title, sub)
    work: list[Work] = []
    by_id = {x.id: x for x in c.candidates}
    wa = o.get("work")
    if isinstance(wa, list):
        for w in wa:
            if len(work) >= 3:
                break
            if not isinstance(w, dict):
                continue
            cand = by_id.get(str(w.get("id") or ""))
            if cand is None or any(x.id == cand.id for x in work):
                continue
            work.append(Work(cand.id, cand.emoji, _clip(w.get("title"), 40) or cand.title, cand.badge, cand.tone,
                             _clip(w.get("detail"), 60) or cand.detail, _clip(w.get("action"), 6) or cand.action,
                             _clip(w.get("prompt"), 200) or cand.prompt))
    if not work:
        work = fb.work
    return Result(lines, work, True)


def slot_of(now: datetime) -> str:
    """按当前时间挑哪一段台词：周五下午优先，其次按钟点。"""
    h = now.hour
    if now.weekday() == 4 and 14 <= h < 20:
        return "friday"
    if h < 5:
        return "late"
    if h < 11:
        return "morning"
    if h < 14:
        return "noon"
    if h < 17:
        return "afternoon"
    if h < 20:
        return "evening"
    return "late"
