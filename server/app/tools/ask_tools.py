"""和用户来回的几个小工具：请用户确认（ask_user）、询价缺项单（inquiry_form）、记住 / 删记忆（remember / forget）、记下纠正（note_correction）。

照搬老系统的说明和交回的样子。

**请用户确认怎么做的**：老系统里这个工具一调用，这一轮回答就停下来等用户。接了 goose 以后，工具调用本身没法停下来等人
（MCP 自带的问答 elicitation 要连 goose 的一方先声明支持，而且我们的工具入口是不记会话的那种，来回对不上号）。
所以分两头做：
- **工具这头**：把问题卡放进工具结果里只给界面的那一份（``rtqen.ask``），给模型的话是「问题已经交给用户，这一轮到此为止」。
  问题交出去以后，这一轮里再来的工具调用一律不做（``server._call_sync`` 看 ``conv.turn.memo`` 里的记号，新的一轮开始才放开），
  模型没法一边问用户、一边接着查、接着做、替用户选了往下走。内置浏览器点提交之前的确认也是这样。
- **对话那头**（``app/goose/translate.py`` 认 ``rtqen.ask``，``app/modules/chat/turns.py`` 接着做）：发 ``ask`` 事件（聊天页出能点的
  选项卡）、把这一段存成等回答的一轮、让 goose 把这一问停掉。用户点的选项（或自己写的话）就是下一问；goose 的会话里留着
  这次工具调用和结果，模型接着往下做（用真 goose 测过，见 tests/goose/test_chat_live.py）。

**记忆**由记忆那一块管，这里只认三个函数（放在 ``app.modules.memory.api`` 或 ``app.modules.memory`` 里）::

    add(db, user, text, kind) -> 新记忆的编号（不能记时抛 ApiError，话直接给模型看）
    forget(db, user, id_or_text) -> 删掉了没有
    list(db, user) -> 这个人的记忆，按记下的先后排；每条有 id、text
模型说的记忆编号是 M1、M2…：就是 ``list`` 里的第 1、第 2 条（那一块往提示词里列记忆时也要按这个顺序编号）。
那一块现在给的是 ``app.modules.memory.service`` 里的 ``remember`` / ``forget`` / ``numbered`` / ``active``，意思一样，
这里包一层当成上面三个函数用（``_ServiceMemory``）。
"""
from __future__ import annotations

import re
from typing import Any

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.errors import ApiError
from app.tools import files
from app.tools.base import ToolContext, ToolOutcome, arg_str, boolean, obj, string, tool
from app.tools.blocks import clip

# ── 请用户确认 ───────────────────────────────────────

_OPTION = obj({"label": string("选项，如「HT-2024-018 · 50L 加氢釜」"), "detail": string("一句区别说明，如年份、材质、参数")}, "label")


def ask_options(node: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for o in node if isinstance(node, list) else []:
        if isinstance(o, dict):
            label = o.get("label")
            if isinstance(label, (str, int, float)) and not isinstance(label, bool) and str(label):
                detail = o.get("detail")
                out.append({"label": clip(str(label), 80),
                            "detail": clip(str(detail), 160) if isinstance(detail, (str, int, float)) and str(detail) else None})
        elif isinstance(o, (str, int, float)) and not isinstance(o, bool) and str(o):
            out.append({"label": clip(str(o), 80), "detail": None})
    return out


def ask_text(ask: dict[str, Any]) -> str:
    parts = []
    for q in [ask, *(ask.get("more") or [])]:
        parts.append(q["question"] + "\n" + "\n".join(
            f"· {o['label']}" + (f"（{o['detail']}）" if o.get("detail") else "") for o in q["options"]))
    return "\n\n".join(parts)


@tool(
    "ask_user", label="请你确认",
    description="请用户确认或选择：缺了就没法开始、或者猜错要整个返工时才用（能按常见做法假设的先假设着做）。"
                "给出问题和 2–6 个选项（每个附一句区别），用户可以点选，也可以自己补充。"
                "要问的几件事一次问完：第一个写在 question/options，其余写进 more（最多再 3 个），不要问一个、等回答、再问下一个。"
                "调用后这一轮就停下，等用户回答再继续。",
    schema=obj({
        "question": string("要问用户的话，简短明确"),
        "options": {"type": "array", "minItems": 2, "maxItems": 6, "items": _OPTION},
        "multiple": boolean("能不能多选，默认不能"),
        "more": {"type": "array", "maxItems": 3, "description": "同一张卡上一起问的其余问题（可省略）",
                 "items": obj({
                     "question": string("问题"),
                     "options": {"type": "array", "minItems": 2, "maxItems": 6,
                                 "items": obj({"label": string("选项"), "detail": string("一句区别说明")}, "label")},
                     "multiple": boolean("能不能多选"),
                 }, "question", "options")},
    }, "question", "options"),
    config_key="ask_user", for_customers=True, private=("question", "options", "more"),
)
def ask_user(ctx: ToolContext, args: dict) -> ToolOutcome:
    q = arg_str(args, "question") or "请确认一下"
    opts = ask_options(args.get("options"))
    if len(opts) < 2:
        return ToolOutcome("请用户确认至少要给 2 个选项。", summary="选项不够", detail=q)
    # 其余一起问的问题（选项不够 2 个的那条不要）
    more: list[dict[str, Any]] = []
    for m in args.get("more") if isinstance(args.get("more"), list) else []:
        if not isinstance(m, dict):
            continue
        mq = clip(str(m.get("question") or ""), 200)
        mo = ask_options(m.get("options"))[:6]
        if mq and len(mo) >= 2:
            more.append({"question": mq, "options": mo, "multiple": m.get("multiple") is True})
    more = more[:3]
    ask: dict[str, Any] = {"question": clip(q, 200), "options": opts[:6], "multiple": args.get("multiple") is True,
                           "more": more or None}
    ctx.db.commit()
    write_audit("qa.assistant.ask", user=ctx.me, target_type="qa_session", target_id=str(ctx.session_id),
                detail={"question": f"（{len(q)} 字，内容不记）", "options": len(ask["options"]), "questions": len(more) + 1})
    text = ("问题已经交给用户，这一轮到此为止：不要再调用工具，也不要替用户选。用户的回答就是下一句话，照它接着做。\n\n"
            + ask_text(ask))
    summary = f"{len(more) + 1} 个问题，等你选" if more else f"{len(ask['options'])} 个选项，等你选"
    return ToolOutcome(text, summary=summary, detail=q, ask=ask)


# ── 询价缺项单 ───────────────────────────────────────

@tool(
    "inquiry_form", label="询价缺项单",
    description="生成询价缺项单：把客户需求里已知的和还缺的信息分组列出，用户可以当场填，也可以导出发给客户。缺哪些项由你判断。",
    schema=obj({
        "title": string("如「询价缺项单 · 50L 加氢釜」"),
        "groups": {"type": "array", "items": obj({
            "name": string("分组名，如 工艺条件、设备配置、商务与现场"),
            "items": {"type": "array", "items": obj({
                "field": string("项目名，如 设计压力"),
                "value": string("已知就填已知值；未知留空或写可选项提示，如 316L / 哈氏合金"),
                "status": {"type": "string", "enum": ["known", "must", "should"]},
                "why": string("为什么要问，一句话"),
            }, "field", "status")},
        }, "name", "items")},
    }, "title", "groups"),
    config_key="inquiry_form", for_customers=True, private=("title", "groups"),
)
def inquiry_form(ctx: ToolContext, args: dict) -> ToolOutcome:
    title = arg_str(args, "title") or "询价缺项单"
    groups: list[dict[str, Any]] = []
    known = missing = 0
    for g in args.get("groups") if isinstance(args.get("groups"), list) else []:
        if not isinstance(g, dict):
            continue
        items: list[dict[str, str]] = []
        for it in g.get("items") if isinstance(g.get("items"), list) else []:
            if not isinstance(it, dict):
                continue
            field = str(it.get("field") or "")
            if not field.strip():
                continue
            status = it.get("status") if it.get("status") in ("known", "must", "should") else "should"
            if status == "known":
                known += 1
            else:
                missing += 1
            items.append({"field": clip(field, 40), "value": clip(str(it.get("value") or ""), 120), "status": status,
                          "why": clip(str(it.get("why") or ""), 80)})
        if items:
            groups.append({"name": clip(str(g.get("name") or "其他"), 20), "items": items})
    if not groups:
        return ToolOutcome("缺项单是空的，至少要有一项。", summary="空的", detail=title)
    card = {"kind": "form", "title": clip(title, 60), "groups": groups, "known": known, "missing": missing}
    return ToolOutcome(f"缺项单已显示给用户（已知 {known} 项，待确认 {missing} 项）。用户填好后会发回来；你在回答里简要说明缺了哪些关键项就行，不用把表再写一遍。",
                       summary=f"已知 {known} · 待确认 {missing}", detail=title, cards=[card])


# ── 记住 / 删记忆 ────────────────────────────────────

MEMORY_KINDS = ("偏好", "工作", "客户")
CONFIG_MEMORY = "assistant.memory"

_SENSITIVE = (
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "手机号"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "邮箱"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "身份证号"),
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "银行卡号"),
    (re.compile(r"(密码|口令|password|passwd|pwd)\s*[:：是为=]", re.IGNORECASE), "口令"),
    (re.compile(r"(?<!\d)0\d{2,3}-?\d{7,8}(?!\d)"), "电话号码"),
)


def memory_reject(text: str | None) -> str | None:
    """记忆写入前的检查（老系统 MemoryGuard）：不存联系方式、证件号、银行卡、口令这类敏感内容；长度有上限。不能存就返回原因。"""
    t = (text or "").strip()
    if len(t) < 2:
        return "内容太短"
    if len(t) > 200:
        return "一条记忆不超过 200 字，请拆成几条或精简"
    for rx, why in _SENSITIVE:
        if rx.search(t):
            return f"含有{why}，这类敏感信息不记"
    return None


def normalize_kind(kind: str | None) -> str:
    k = (kind or "").strip()
    return k if k in MEMORY_KINDS else "偏好"


_memory_override: Any = None


def install_memory(api: Any) -> None:
    """换掉记忆那一块（测试用）；给 None 回到默认。"""
    global _memory_override
    _memory_override = api


class _ServiceMemory:
    """把记忆那一块的 ``service``（remember / forget / numbered / active）包成这里认的三个函数。"""

    def __init__(self, service: Any) -> None:
        self._s = service

    def add(self, db: Any, user: Any, text: str, kind: str | None) -> Any:
        row = self._s.remember(db, user, text, kind)
        return row.get("id") if isinstance(row, dict) else getattr(row, "id", None)

    def forget(self, db: Any, user: Any, id_or_text: Any) -> bool:
        return bool(self._s.forget(db, user, str(id_or_text)))

    def list(self, db: Any, user: Any) -> list[Any]:
        return [m for _, m in self._s.numbered(db, user)]

    def active(self, db: Any, user: Any) -> bool:
        return bool(self._s.active(db, user))


def memory_api() -> Any | None:
    if _memory_override is not None:
        return _memory_override
    for name in ("app.modules.memory.api", "app.modules.memory"):
        try:
            mod = __import__(name, fromlist=["add"])
        except ImportError:
            continue
        if all(callable(getattr(mod, f, None)) for f in ("add", "forget", "list")):
            return mod
    try:
        from app.modules.memory import service
    except ImportError:
        return None
    if all(callable(getattr(service, f, None)) for f in ("remember", "forget", "numbered")):
        return _ServiceMemory(service)
    return None


def _memory_on(me: Any, db: Any) -> bool:
    api = memory_api()
    if api is None:
        return False
    active = getattr(api, "active", None)
    if callable(active):                # 那一块自己知道开没开（系统的总开关 + 这个人自己关没关）
        try:
            return bool(active(db, me))
        except Exception:  # noqa: BLE001
            return False
    return runtime_config.get_str(db, CONFIG_MEMORY, "on").strip().lower() in ("on", "true")


def _mem_field(m: Any, key: str) -> Any:
    return m.get(key) if isinstance(m, dict) else getattr(m, key, None)


@tool(
    "remember", label="记住",
    description="把关于提问人的一件事记进长期记忆（以后的对话都会带上）。只记用户明确交代的或反复提到的：偏好、工作范围、正在跟的客户。",
    schema=obj({"text": string("一句话，如「价格按含税价写」"), "kind": {"type": "string", "enum": list(MEMORY_KINDS)}}, "text"),
    allowed=_memory_on, config_key="remember", private=("text",),
)
def remember(ctx: ToolContext, args: dict) -> ToolOutcome:
    text = (arg_str(args, "text") or "").strip()
    why = memory_reject(text)
    if why is not None:
        return ToolOutcome(f"没记：{why}", summary="没记", detail=clip(text, 60))
    api = memory_api()
    if api is None:
        return ToolOutcome("长期记忆这一块现在用不了，没有记。", summary="没记", detail=clip(text, 60), failed=True)
    try:
        api.add(ctx.db, ctx.me, text, normalize_kind(arg_str(args, "kind")))
    except ApiError as e:
        return ToolOutcome(f"没记：{e.message}", summary="没记", detail=clip(text, 60))
    card = {"kind": "memory", "saved": [text], "removed": []}
    return ToolOutcome(f"已记住：{text}", summary="已记住", detail=clip(text, 60), cards=[card])


@tool(
    "forget", label="删记忆",
    description="删掉一条长期记忆（用户要求忘掉，或情况变了）。",
    schema=obj({"ref": string("记忆编号，如 M2")}, "ref"),
    allowed=_memory_on, config_key="remember", private=("ref",),        # 也认记忆的原文
)
def forget(ctx: ToolContext, args: dict) -> ToolOutcome:
    ref = (arg_str(args, "ref") or "").strip()
    api = memory_api()
    if api is None:
        return ToolOutcome("长期记忆这一块现在用不了，没有删。", summary="没删", detail=ref, failed=True)
    mine = list(api.list(ctx.db, ctx.me) or [])
    m = re.fullmatch(r"[Mm](\d+)", ref)
    target: Any = None
    if m and 1 <= int(m.group(1)) <= len(mine):
        target = mine[int(m.group(1)) - 1]
    elif not m:
        target = next((x for x in mine if str(_mem_field(x, "id")) == ref or str(_mem_field(x, "text") or "").strip() == ref), None)
    if target is None:
        return ToolOutcome("没有这个记忆编号。", summary="编号不对", detail=ref)
    text = str(_mem_field(target, "text") or ref)
    if not api.forget(ctx.db, ctx.me, _mem_field(target, "id")):
        return ToolOutcome("没有这个记忆编号。", summary="编号不对", detail=ref)
    card = {"kind": "memory", "saved": [], "removed": [text]}
    return ToolOutcome(f"已删掉：{text}", summary="已删掉", detail=clip(text, 60), cards=[card])


# ── 记下纠正 ─────────────────────────────────────────

@tool(
    "note_correction", label="记下纠正",
    description="用户纠正了你对问题的理解时调用，记一笔供改进（用户看不到）。记完按用户的意思重新回答。",
    schema=obj({
        "wrong": string("你之前理解成了什么"),
        "right": string("用户实际的意思"),
        "said": string("用户用的、你当时没认出来的说法（如简称、内部叫法），可不填"),
        "means": string("这个说法对应的标准说法，可不填"),
    }, "wrong", "right"),
    private=("wrong", "right", "said", "means"),                         # 要留的那几句记在 qa.correction 里
)
def note_correction(ctx: ToolContext, args: dict) -> ToolOutcome:
    ctx.db.commit()
    write_audit("qa.correction", user=ctx.me, target_type="qa_session", target_id=str(ctx.session_id),
                detail={"question": clip(files.question_of(ctx), 200), "wrong": clip(arg_str(args, "wrong") or "", 200),
                        "right": clip(arg_str(args, "right") or "", 200), "said": clip(arg_str(args, "said") or "", 40),
                        "means": clip(arg_str(args, "means") or "", 80)})
    return ToolOutcome("已记下。现在按用户的意思重新回答。", summary="已记下", detail=clip(arg_str(args, "right") or "", 40))
