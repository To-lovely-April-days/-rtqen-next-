"""事件转接：goose（ACP）发来的事件 → 聊天页认的 SSE 事件。对照表见 docs/架构.md。

聊天页认的形状以 ``web/src/pages/chat/ChatPage.tsx``（那个按 ev.kind 分的 switch）和 ``web/src/lib/types.ts``
（AssistantStep / ToolArtifact / EvidenceCard / VerifyReport / AskSpec）为准。

一轮回答用一个 ``Translator``::

    t = Translator()
    outs = t.start()                    # 「思考」那一步先亮起来
    for ev in goose 的事件:
        outs += t.feed(ev)              # delta / replace / step / artifact / usage
    outs += t.finish("end_turn", usage) # 思考收尾、evidence、verify、usage
    t.payload()                         # 存进 qa_message.payload 的那份（打开历史时照着还原）

出来的每一条是 ``Out(kind, payload)``，kind 就是 SSE 的事件名。

工具结果里给界面的东西放在 ``structuredContent = {"rtqen": {...}}``（goose 原样放在 rawOutput 里交过来），认这几样：

- ``cards``：卡片列表，一张一个 ``artifact`` 事件（形状是 types.ts 的 ToolArtifact；这里只补一个 ``step`` = 是哪次调用带出来的）；
- ``sources``：依据列表（EvidenceCard，``n`` 和给模型看的文字里的 ``[n]`` 对应），回答完按引没引用分成 used / other 发 ``evidence``；
- ``result``：这一步右边显示的一小句结果（如「5 条」）；
- ``computed``：计算工具算出来的数，核对数字时算有出处；
- ``searches``：这一步搜了哪些词（可不给：名字是「……_search」的工具按参数里的 query 记）；
- ``label`` / ``detail``：改这一步显示的名字和说明（可不给）；
- ``step``：``{"status": "error"}`` 表示这一步没做成；
- ``ask``：工具要停下来问用户的问题卡（AskSpec：``question`` / ``options[{label, detail}]`` / ``multiple`` / ``more``；
  ask_user、内置浏览器点提交之前）。这里只把它整理好记在 ``Translator.tool_ask`` 上；发 ``ask`` 事件、把这一轮停下
  是对话那块（``app/modules/chat/turns.py``）看到它以后做的。形状不对的（没有问题、选项不够两个）不认；
- ``events``：另外要发给界面的事件 ``[{"kind": "websearch", "payload": {...}}]``，只认 ``TOOL_EVENT_KINDS`` 里的几种，
  形状不对的（聊天页拿到会出错的）丢掉，见 ``tool_event``：
  ``websearch {url, title?}``、``browser {url, title?, tab?}``、``ppt_live {state, …}``、``plan``（PlanState：``items`` 是列表）、
  ``agents {id, items}``（``kind`` 自动补成 agents）、``notice {message}``、``wrap``（WrapData）、``unfinished {left: [...]}``、
  ``artifact_draft`` / ``artifact_settle``（要有 ``draft``）。plan / agents / wrap / unfinished 同时记进存下来的那份，打开历史时还在。

边跑边出的输出（goose 自带的跑命令）：最新的一行放在这一步的说明后面（「echo hi（输出：hi）」），做完时说明回到原样；
整段输出的末尾存在这一步的 ``output`` 里（聊天页现在不显示，留着备查）。
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from app.goose.acp import (AcpEvent, MessageChunk, PermissionRequest, SessionInfo, ThoughtChunk, ToolCall,
                           ToolCallUpdate, Usage, UserChunk)
from app.modules.chat import citation

THINK_ID = "t0"

# 工具在「查了几步」里显示的名字。做工具的那块可以用 register_tool_labels 加自己的
TOOL_LABELS: dict[str, str] = {
    "kb_search": "搜资料",
    "shell": "跑命令",
    "write": "写文件",
    "edit": "改文件",
    "read": "读文件",
    "tree": "看文件夹",
    "load_skill": "加载技能",
    "load": "加载技能",
}

OPTION_LABELS = {
    "allow_once": ("允许这一次", None),
    "allow_always": ("一直允许", "这条对话里以后用这个工具都不再问"),
    "reject_once": ("这次不允许", None),
    "reject_always": ("一直不允许", "这条对话里以后都不让用这个工具"),
}

# 给模型的附加说明包在这对记号里（见 app/modules/chat），重放历史时要从用户的话里去掉
CONTEXT_RE = re.compile(r"<rtqen-context>.*?</rtqen-context>\s*", re.S)

DECLINED_PREFIX = "The user has declined to run this tool"

# 工具结果里的 ``events`` 只许带这几种（聊天页认的、由工具引出来的）；meta / delta / done / error 这些不许工具发
TOOL_EVENT_KINDS = frozenset({"websearch", "browser", "ppt_live", "plan", "agents", "notice", "wrap", "unfinished",
                              "artifact_draft", "artifact_settle"})


def tool_event(kind: Any, payload: Any) -> dict[str, Any] | None:
    """工具结果里另外要发的一条事件：形状对就返回整理好的内容，不对返回 None（不发）。
    只查聊天页直接拿来用、缺了会出错的那几个字段。"""
    if kind not in TOOL_EVENT_KINDS:
        return None
    p = dict(payload) if isinstance(payload, dict) else {}
    if kind == "websearch":
        return p if isinstance(p.get("url"), str) and p["url"].startswith(("http://", "https://")) else None
    if kind == "browser":
        if not isinstance(p.get("url"), str) or not p["url"]:
            return None
        p.setdefault("title", p["url"])
        return p
    if kind == "ppt_live":
        return p if isinstance(p.get("state"), str) else None
    if kind == "plan":
        if not isinstance(p.get("items"), list):
            return None
        items = []
        for it in p["items"]:
            if isinstance(it, dict) and isinstance(it.get("title"), str):
                status = it.get("status") if it.get("status") in ("todo", "now", "done", "skip") else "todo"
                items.append({**it, "status": status, "steps": it.get("steps") if isinstance(it.get("steps"), list) else []})
        p["items"] = items
        p["revisions"] = p["revisions"] if isinstance(p.get("revisions"), int) else 0
        p["reasons"] = p["reasons"] if isinstance(p.get("reasons"), list) else []
        p["finished"] = bool(p.get("finished"))
        return p
    if kind == "agents":
        if not isinstance(p.get("id"), str) or not p["id"] or not isinstance(p.get("items"), list):
            return None
        p["kind"] = "agents"
        return p
    if kind == "notice":
        return p if isinstance(p.get("message"), str) and p["message"].strip() else None
    if kind == "unfinished":
        left = p.get("left")
        return {"left": [str(x) for x in left]} if isinstance(left, list) else None
    if kind in ("artifact_draft", "artifact_settle"):
        return p if isinstance(p.get("draft"), str) and p["draft"] else None
    return p                                    # wrap：字段都是可有可无的


def register_tool_labels(labels: dict[str, str]) -> None:
    """登记工具显示的名字：``register_tool_labels({"price_search": "查价格"})``。"""
    TOOL_LABELS.update(labels)


@dataclass
class Out:
    kind: str
    payload: Any


def _clip(s: Any, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n] + "…"


def short_tool_name(tool_name: str, extension: str = "") -> str:
    """steward__kb_search → kb_search。"""
    if extension and tool_name.startswith(extension + "__"):
        return tool_name[len(extension) + 2:]
    return tool_name.split("__", 1)[1] if "__" in tool_name else tool_name


def tool_label(short: str, title: str = "") -> str:
    if short in TOOL_LABELS:
        return TOOL_LABELS[short]
    head = (title or "").split("·", 1)[0].strip()         # goose 起的标题：「steward: kb search · 高压釜 密封」
    if ":" in head:
        head = head.split(":", 1)[1].strip()
    return head or short.replace("_", " ") or "调用工具"


_DETAIL_KEYS = ("query", "question", "q", "keyword", "command", "path", "file", "url", "title", "name", "code", "text")


def describe_input(raw_input: Any, title: str = "") -> str:
    """这一步在做什么的一句话：优先用参数里最像「查什么」的那个。"""
    if isinstance(raw_input, dict):
        for k in _DETAIL_KEYS:
            v = raw_input.get(k)
            if isinstance(v, (str, int, float)) and str(v).strip():
                return _clip(v, 120)
        for v in raw_input.values():
            if isinstance(v, str) and v.strip():
                return _clip(v, 120)
    elif isinstance(raw_input, str) and raw_input.strip():
        return _clip(raw_input, 120)
    if "·" in (title or ""):
        return _clip(title.split("·", 1)[1], 120)
    return ""


def rtqen_of(raw_output: Any) -> dict[str, Any]:
    """工具结果里给界面的那部分；没有就是空的。"""
    if isinstance(raw_output, dict) and isinstance(raw_output.get("rtqen"), dict):
        return raw_output["rtqen"]
    return {}


_EVIDENCE_KINDS = {"doc", "ledger", "attachment", "web", "price", "reg", "mcp"}


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def _int_or_none(v: Any) -> int | None:
    try:
        return int(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def normalize_source(src: dict[str, Any], fallback_n: int) -> dict[str, Any]:
    """工具给的一条依据 → 聊天页的 EvidenceCard（缺的字段补上空值；几种常见的别名也认）。"""
    n = _int_or_none(_first(src, "n", "index")) or fallback_n
    kind = str(src.get("kind") or "doc")
    title = _first(src, "title", "docTitle", "doc_name", "docName", "doc", "fileName", "file_name") or ""
    card: dict[str, Any] = {
        "n": n,
        "kind": kind if kind in _EVIDENCE_KINDS else "doc",
        "title": str(title),
        "docId": (str(v) if (v := _first(src, "docId", "doc_id")) is not None else None),
        "chunkId": _int_or_none(_first(src, "chunkId", "chunk_id")),
        "section": src.get("section"),
        "pageNo": _int_or_none(_first(src, "pageNo", "page_no", "page")),
        "docCategory": _first(src, "docCategory", "doc_category"),
        "fileName": _first(src, "fileName", "file_name") or (str(title) if kind in ("doc", "attachment") else None),
        "projectNo": _first(src, "projectNo", "project_no"),
        "classification": src.get("classification"),
        "url": src.get("url"),
        "priceId": _int_or_none(_first(src, "priceId", "price_id")),
        "text": str(_first(src, "text", "excerpt", "snippet", "content") or ""),
        "highlights": [],
    }
    if src.get("score") is not None:
        card["score"] = src["score"]
    return card


# ── 「让不让用这个工具」→ 聊天页的确认卡 ─────────────────────

def ask_from_permission(req: PermissionRequest, tool_name: str = "", extension: str = "") -> dict[str, Any]:
    """goose 的 session/request_permission → 聊天页的 ``ask``（AskSpec）。"""
    short = short_tool_name(tool_name or req.tool_name, extension or req.extension)
    label = tool_label(short, req.title)
    detail = describe_input(req.raw_input, req.title)
    question = f"助手要用「{label}」" + (f"：{detail}" if detail else "") + "。允许吗？"
    options = []
    for o in req.options:
        text, note = OPTION_LABELS.get(o.kind, (o.name or o.option_id, None))
        options.append({"label": text, "detail": note})
    return {"question": question, "options": options, "multiple": False, "more": None}


def _ask_question(node: Any) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None
    question = node.get("question")
    if not isinstance(question, str) or not question.strip():
        return None
    options: list[dict[str, Any]] = []
    for o in node.get("options") if isinstance(node.get("options"), list) else []:
        if isinstance(o, dict) and isinstance(o.get("label"), str) and o["label"].strip():
            detail = o.get("detail")
            options.append({"label": o["label"], "detail": detail if isinstance(detail, str) and detail else None})
    if len(options) < 2:
        return None
    return {"question": question, "options": options, "multiple": node.get("multiple") is True}


def ask_from_tool(node: Any) -> dict[str, Any] | None:
    """工具结果里的 ``rtqen.ask`` → 聊天页的 ``ask``（AskSpec）。形状不对返回 None（聊天页拿到会出错）。"""
    first = _ask_question(node)
    if first is None:
        return None
    more = [q for q in (_ask_question(m) for m in (node.get("more") if isinstance(node.get("more"), list) else []))
            if q is not None]
    return {**first, "more": more or None}


def match_option(answer: str, req: PermissionRequest) -> str | None:
    """用户回的话对上了哪个选项（聊天页点选项时发来的就是选项上的字）；对不上返回 None。"""
    text = (answer or "").strip()
    if not text:
        return None
    for o in req.options:
        label = OPTION_LABELS.get(o.kind, (o.name or o.option_id, None))[0]
        if text == label or text == o.option_id or text == o.name:
            return o.option_id
    return None


# ── 一轮回答 ─────────────────────────────────────────────

class Translator:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic, replay: bool = False) -> None:
        self.clock = clock
        self.replay = replay                    # 重放历史：不算用时，没有「正在做」
        self.started = clock()
        self.answer = ""                        # 回答正文（只算最后一段：调工具之前说的客套话不算）
        self.thought = ""                       # 思考原文
        self.think_seconds = 0.0
        self._think_since: float | None = None
        self.steps: dict[str, dict[str, Any]] = {}
        self.artifacts: list[dict[str, Any]] = []
        self.evidence: dict[int, dict[str, Any]] = {}       # 这一轮工具查到的依据
        # 这条对话前几轮查到的依据。编号是整条对话连着编的，模型手里还留着前几轮的工具结果，
        # 追问时会直接引前面的号：这些号也要认（算引用、能点开、数字照样核对）。
        self.prior: dict[int, dict[str, Any]] = {}
        self._prior_cut: set[int] = set()       # 前几轮的依据里，原文只剩开头一段的（核对不了数字）
        self.searches: list[str] = []           # 这一轮搜过什么（搜资料、联网搜索的搜索词）
        self.computed: list[float] = []
        self.tokens: int | None = None
        self.context_used: int | None = None
        self.context_size: int | None = None
        self.title: str | None = None           # goose 给会话起的标题
        self.stop_reason: str | None = None
        self.final_evidence: dict[str, Any] | None = None
        self.final_verify: dict[str, Any] | None = None
        self.plan: dict[str, Any] | None = None             # 工具发来的任务清单（最新的一份）
        self.agents: dict[str, dict[str, Any]] = {}         # 工具发来的「分头查」卡片，按 id
        self.wrap: dict[str, Any] | None = None
        self.unfinished: list[str] | None = None
        self.level_head: str | None = None      # 思考那一行开头的档位说明，如「标准（自动：问题里有「选型」）」
        self._tools: dict[str, dict[str, Any]] = {}
        self._after_tool = False                # 上一段话之后调过工具了
        self._after_thought_break = False       # 上一段思考之后说过话、调过工具了（再想就另起一段）
        self._started_out = False
        self.tool_ask: dict[str, Any] | None = None         # 工具要停下来问用户的问题卡（见 ask_from_tool）

    # 小工具 -------------------------------------------------------------

    def _step(self, step: dict[str, Any]) -> Out:
        self.steps[step["id"]] = {**self.steps.get(step["id"], {}), **step}
        return Out("step", dict(step))

    def _think_step(self, status: str) -> dict[str, Any]:
        if status == "running":
            return {"id": THINK_ID, "tool": "think", "label": "思考", "detail": "正在想", "status": "running"}
        secs = round(self.think_seconds, 1)
        detail = (f"想了 {secs:g} 秒" if secs >= 0.1 else "想过了") if self.thought else "直接回答，没有单独的思考过程"
        if self.level_head:                      # 带上这次用的档位（照老系统 ThinkLevels.Describe 的样子）
            detail = f"{self.level_head} · " + (detail if self.thought else "不思考，直接答")
        return {"id": THINK_ID, "tool": "think", "label": "思考", "detail": detail, "result": None,
                "status": "done", "seconds": secs, "more": self.thought or None}

    def _stop_thinking(self) -> None:
        if self._think_since is not None:
            self.think_seconds += max(0.0, self.clock() - self._think_since)
            self._think_since = None

    def _tool(self, tool_call_id: str) -> dict[str, Any]:
        info = self._tools.get(tool_call_id)
        if info is None:
            info = {"short": "tool", "label": "调用工具", "detail": "", "since": self.clock()}
            self._tools[tool_call_id] = info
        return info

    def known_tool(self, tool_call_id: str) -> dict[str, Any] | None:
        return self._tools.get(tool_call_id)

    def seed_evidence(self, cards: Iterable[dict[str, Any]], cut: Iterable[int] = ()) -> None:
        """这一轮开始之前，把这条对话前几轮的依据交进来（EvidenceCard 的样子，``n`` 是编号）。
        ``cut``：哪几条的原文不全（只剩开头）——引用照认，带单位的数字不拿它核对。"""
        for card in cards:
            if isinstance(card, dict) and (n := _int_or_none(card.get("n"))) is not None:
                self.prior[n] = normalize_source(card, fallback_n=n)
        self._prior_cut = {int(n) for n in cut if int(n) in self.prior}

    def known_evidence(self) -> dict[int, dict[str, Any]]:
        """回答能引的全部依据：前几轮的 + 这一轮的（同一个号以这一轮的为准）。"""
        return {**self.prior, **self.evidence}

    @property
    def searched(self) -> bool:
        return bool(self.searches)

    def cited_numbers(self) -> list[int]:
        """回答里引了、而且确实有这条依据的编号。"""
        known = self.known_evidence()
        return [n for n in citation.cited(self.answer) if n in known]

    # 进来的事件 ----------------------------------------------------------

    def start(self) -> list[Out]:
        """一轮开始：「思考」那一步先亮起来。"""
        if self._started_out:
            return []
        self._started_out = True
        return [self._step(self._think_step("running"))]

    def feed(self, ev: AcpEvent) -> list[Out]:
        if isinstance(ev, ThoughtChunk):
            if self._think_since is None and not self.replay:
                self._think_since = self.clock()
            if self.thought and self._after_thought_break:
                self.thought += "\n\n"
            self._after_thought_break = False
            self.thought += ev.text
            return self.start()
        if isinstance(ev, MessageChunk):
            return self._on_message(ev)
        if isinstance(ev, ToolCall):
            return self._on_tool_call(ev)
        if isinstance(ev, ToolCallUpdate):
            return self._on_tool_update(ev)
        if isinstance(ev, Usage):
            self.context_used, self.context_size = ev.used, ev.size
            return []
        if isinstance(ev, SessionInfo):
            if ev.title:
                self.title = ev.title
            return []
        return []          # UserChunk、可用命令清单之类：这一轮用不上

    def _on_message(self, ev: MessageChunk) -> list[Out]:
        if not ev.text:
            return []
        outs = self.start()
        self._stop_thinking()
        self._after_thought_break = True
        if self._after_tool:
            # 模型说了一句「我先查一下」又去查了：那句不算答案，清掉（留在思路里备查）
            self._after_tool = False
            if self.answer.strip():
                self.thought += ("\n\n" if self.thought else "") + "（过程中说的）" + self.answer.strip()
                self.answer = ""
                outs.append(Out("replace", {"text": ""}))
        self.answer += ev.text
        outs.append(Out("delta", {"text": ev.text}))
        return outs

    def _on_tool_call(self, ev: ToolCall) -> list[Out]:
        outs = self.start()
        self._stop_thinking()
        self._after_thought_break = True
        self._after_tool = True
        short = short_tool_name(ev.tool_name, ev.extension) or "tool"
        info = self._tool(ev.tool_call_id)
        info.update(short=short, label=tool_label(short, ev.title), detail=describe_input(ev.raw_input, ev.title),
                    since=self.clock(), extension=ev.extension)
        if isinstance(ev.raw_input, dict):
            q = _first(ev.raw_input, "query", "q", "keyword")
            if isinstance(q, str) and q.strip():
                info["query"] = " ".join(q.split())[:200]
        status = "running"
        if ev.status == "completed":
            status = "done"
        elif ev.status == "failed":
            status = "error"
        outs.append(self._step({"id": ev.tool_call_id, "tool": short, "label": info["label"],
                                "detail": info["detail"], "status": status}))
        return outs

    def _on_tool_update(self, ev: ToolCallUpdate) -> list[Out]:
        info = self._tool(ev.tool_call_id)
        self._after_tool = True
        base = {"id": ev.tool_call_id, "tool": info["short"], "label": info["label"]}
        if ev.status in ("completed", "failed"):
            rt = rtqen_of(ev.raw_output)
            if isinstance(rt.get("label"), str) and rt["label"]:
                info["label"] = base["label"] = rt["label"]
            if isinstance(rt.get("detail"), str) and rt["detail"]:
                info["detail"] = rt["detail"]
            seconds = 0.0 if self.replay else round(max(0.0, self.clock() - info["since"]), 1)
            step_note = rt.get("step") if isinstance(rt.get("step"), dict) else {}
            failed = (ev.status == "failed" or step_note.get("status") == "error"
                      or (isinstance(ev.raw_output, dict) and ev.raw_output.get("isError") is True))
            done = {**base, "detail": info["detail"], "result": self._result_text(ev, rt, failed),
                    "status": "error" if failed else "done", "seconds": seconds}
            if info.get("live"):
                done["output"] = info["live"][-2000:]
            outs = [self._step(done)]
            if not failed:
                self._note_search(info, rt)
                outs += self._take_rtqen(ev.tool_call_id, rt)
            elif isinstance(rt.get("sources"), list):     # 没做成也可能带着依据（比如只查到一部分）
                outs += self._take_rtqen(ev.tool_call_id, {"sources": rt["sources"]})
            return outs
        msg = ev.progress_message
        if msg:                                  # 工具中途报的进度：放进这一步的说明里
            detail = f"{info['detail']}（{_clip(msg, 60)}）" if info["detail"] else _clip(msg, 60)
            return [self._step({**base, "detail": detail, "status": "running"})]
        live = ev.live_output
        if live:                                 # 边跑边出的输出：最新的一行放在这一步的说明后面
            info["live"] = (info.get("live", "") + live)[-20000:]
            lines = [ln.strip() for ln in info["live"].splitlines() if ln.strip()]
            last = _clip(lines[-1], 80) if lines else ""
            if last and last != info.get("live_last"):
                info["live_last"] = last
                detail = f"{info['detail']}（输出：{last}）" if info["detail"] else f"输出：{last}"
                return [self._step({**base, "detail": detail, "status": "running"})]
        return []

    def _note_search(self, info: dict[str, Any], rt: dict[str, Any]) -> None:
        """记下这一步搜了什么（回答完看「查了资料却一条没用上」用）。工具自己在 ``searches`` 里报了就用它报的；
        没报的，名字是「……_search」的工具按它的搜索词记。"""
        given = rt.get("searches")
        if isinstance(given, list):
            found = [str(q).strip() for q in given if isinstance(q, (str, int, float)) and str(q).strip()]
        elif str(info.get("short") or "").endswith("_search") and info.get("query"):
            found = [info["query"]]
        else:
            found = []
        self.searches += found

    def _result_text(self, ev: ToolCallUpdate, rt: dict[str, Any], failed: bool) -> str:
        if failed:
            if ev.text.startswith(DECLINED_PREFIX):
                return "没有同意"
            if isinstance(rt.get("result"), str) and rt["result"]:
                return _clip(rt["result"], 40)
            return _clip(ev.text, 60) or "没做成"
        if isinstance(rt.get("result"), str):
            return _clip(rt["result"], 40)
        sources = rt.get("sources")
        if isinstance(sources, list):
            return f"{len(sources)} 条" if sources else "没查到"
        raw = ev.raw_output
        if isinstance(raw, dict) and "exit_code" in raw:
            return "完成" if raw.get("exit_code") in (0, None) else f"退出码 {raw.get('exit_code')}"
        return ""

    def _take_rtqen(self, tool_call_id: str, rt: dict[str, Any]) -> list[Out]:
        outs: list[Out] = []
        for card in rt.get("cards") or []:
            if not isinstance(card, dict) or not card.get("kind"):
                continue
            art = {**card, "step": tool_call_id}
            replaces = art.get("replaces")
            if isinstance(replaces, str):            # 改过重画的：换掉它替的那一张，回答里只留一张
                self.artifacts = [a for a in self.artifacts if a.get("draft") != replaces]
            self.artifacts.append(art)
            outs.append(Out("artifact", art))
        for i, src in enumerate(rt.get("sources") or []):
            if isinstance(src, dict):
                card = normalize_source(src, fallback_n=max([*self.evidence, *self.prior], default=0) + 1)
                self.evidence[card["n"]] = card
        for v in rt.get("computed") or []:
            try:
                self.computed.append(float(v))
            except (TypeError, ValueError):
                continue
        if self.tool_ask is None and not self.replay and rt.get("ask") is not None:
            self.tool_ask = ask_from_tool(rt["ask"])  # 只记下；发卡、停这一轮由对话那块做
        for extra in rt.get("events") or []:         # 工具另外要发给界面的事件（如联网搜索后右侧打开网页）
            if not isinstance(extra, dict):
                continue
            kind = extra.get("kind")
            payload = tool_event(kind, extra.get("payload"))
            if payload is None:
                continue
            if kind == "plan":
                self.plan = payload
            elif kind == "agents":
                self.agents[payload["id"]] = payload
            elif kind == "wrap":
                self.wrap = payload
            elif kind == "unfinished":
                self.unfinished = payload["left"]
            outs.append(Out(str(kind), payload))
        return outs

    def resume_after_ask(self) -> list[Out]:
        """用户答了「让不让用」之后接着做：新的一段回答从这里开始（依据、工具的对应关系留着）。"""
        pending = [dict(s) for s in self.steps.values() if s.get("status") == "running" and s["id"] != THINK_ID]
        self.started = self.clock()
        self.answer = ""
        self.thought = ""
        self.think_seconds = 0.0
        self._think_since = None
        self.steps = {}
        self.artifacts = []
        self.tokens = None
        self.final_evidence = self.final_verify = None
        self.plan, self.agents, self.wrap, self.unfinished = None, {}, None, None
        self._started_out = False
        self.tool_ask = None
        self._after_tool = bool(pending)
        outs = self.start()
        for s in pending:                        # 等着批准的那一步接着显示
            outs.append(self._step(s))
        return outs

    # 收尾 ---------------------------------------------------------------

    def evidence_event(self) -> dict[str, Any]:
        """按回答里引没引用分成「用到的 / 没用上的」。用到的带全文和高亮，没用上的只留开头。"""
        known = self.known_evidence()
        used_ns = self.cited_numbers()
        used, other = [], []
        # 前几轮的依据只有被这一轮引到了才列出来；这一轮查到没用上的照旧列在「没用上的」里
        for n in sorted(set(self.evidence) | set(used_ns)):
            card = dict(known[n])
            if n in used_ns:
                card["text"] = card["text"][:2400]
                card["highlights"] = citation.highlights(card["text"], citation.sentences_citing(self.answer, n))
                used.append(card)
            else:
                card["text"] = card["text"][:160]
                card["highlights"] = []
                other.append(card)
        return {"used": used, "other": other}

    def verify_event(self) -> dict[str, Any]:
        texts = {n: c["text"] for n, c in self.known_evidence().items()}
        report = citation.verify(self.answer, texts, self.computed)
        # 引的是前几轮的依据、而手上只有它开头一段原文：数字对不上不能算问题（不是没出处，是没法核）
        cut = self._prior_cut - set(self.evidence)
        issues = [i for i in report.issues if not (cut and any(n in cut for n in i.refs))]
        checked = report.checked - (len(report.issues) - len(issues))
        return {"cited": len(self.cited_numbers()), "checked": checked, "verified": report.verified,
                "issues": [{"value": i.value, "refs": i.refs, "sentence": i.sentence} for i in issues],
                "missingRefs": report.missing_refs}

    def finish(self, stop_reason: str = "end_turn", usage: dict[str, Any] | None = None) -> list[Out]:
        """这一轮结束（goose 的 stopReason）。``cancelled``（喊停）也算正常结束。"""
        self.stop_reason = stop_reason
        self._stop_thinking()
        outs: list[Out] = []
        if not self._started_out:
            self._started_out = True
        # 没收到结束信号的步骤：这一轮都结束了，不再转圈
        for sid, s in list(self.steps.items()):
            if sid != THINK_ID and s.get("status") == "running":
                done = {"id": sid, "tool": s.get("tool"), "label": s.get("label"), "detail": s.get("detail", ""),
                        "result": "没做完", "status": "error"}
                outs.append(self._step(done))
        outs.append(self._step(self._think_step("done")))
        # ``ask``：工具停下来问用户了，这一轮没有答完，不核对
        ok = stop_reason not in ("cancelled", "error", "ask")
        if self.evidence or ok:
            self.final_evidence = self.evidence_event()
            outs.append(Out("evidence", self.final_evidence))
        if ok:
            self.final_verify = self.verify_event()
            outs.append(Out("verify", self.final_verify))
        usage = usage or {}
        out_tokens = usage.get("outputTokens")
        if isinstance(out_tokens, (int, float)):
            self.tokens = int(out_tokens)
            payload: dict[str, Any] = {"output": self.tokens}
            for src, dst in (("inputTokens", "input"), ("totalTokens", "total")):
                if isinstance(usage.get(src), (int, float)):
                    payload[dst] = int(usage[src])
            if self.context_size:
                payload["used"], payload["size"] = self.context_used or 0, self.context_size
            outs.append(Out("usage", payload))
        if stop_reason == "max_tokens":
            outs.append(Out("truncated", {"level": None}))
        elif stop_reason == "refusal":
            outs.append(Out("notice", {"message": "模型没有回答这个问题。"}))
        return outs

    # 存下来的样子 ----------------------------------------------------------

    def step_rows(self) -> list[dict[str, Any]]:
        return [dict(s) for s in self.steps.values()]

    def payload(self, *, interrupted: bool = False, ask: dict[str, Any] | None = None,
                seconds: float | None = None, level: str | None = None,
                extra: dict[str, Any] | None = None) -> dict[str, Any]:
        """存进 qa_message.payload 的那份，聊天页打开历史时照着还原（restore() 里 kind = assistant 那一支）。"""
        if seconds is None and not self.replay:
            seconds = round(max(0.0, self.clock() - self.started), 1)
        p: dict[str, Any] = {
            "kind": "assistant",
            "seconds": seconds,
            "tokens": self.tokens,
            "steps": self.step_rows(),
            "artifacts": [dict(a) for a in self.artifacts],
            "level": level,
        }
        evidence = self.final_evidence if self.final_evidence is not None else (
            self.evidence_event() if self.evidence else None)
        if evidence is not None:
            p["evidence"] = evidence
        if self.final_verify is not None:
            p["verify"] = self.final_verify
        if self.stop_reason == "max_tokens":
            p["truncated"] = True
        if self.plan is not None:
            p["plan"] = self.plan
        if self.agents:
            p["agents"] = list(self.agents.values())
        if self.wrap is not None:
            p["wrap"] = self.wrap
        if self.unfinished is not None:
            p["unfinished"] = self.unfinished
        if interrupted:
            p["interrupted"] = True
        if ask is not None:
            p["ask"] = ask
        if extra:
            p.update(extra)
        return p


# ── 重放历史（session/load 时 goose 把老对话从头发一遍）────────────

@dataclass
class ReplayTurn:
    """老对话里的一问一答。"""
    question: str
    answer: str
    payload: dict[str, Any]


def strip_context(text: str) -> str:
    """用户的话里去掉我们附给模型的说明。"""
    return CONTEXT_RE.sub("", text or "").strip()


def replay_turns(events: Iterable[AcpEvent]) -> list[ReplayTurn]:
    """goose 重发的历史 → 一问一答的列表，每个回答带着和当时存的一样形状的 payload。"""
    turns: list[ReplayTurn] = []
    question: list[str] | None = None
    tr: Translator | None = None
    last_user_id: Any = object()
    known: dict[int, dict[str, Any]] = {}       # 前面几问查到的依据：后面的回答引前面的号也要认

    def new_translator() -> Translator:
        t = Translator(replay=True)
        t.seed_evidence(known.values())
        return t

    def close() -> None:
        nonlocal question, tr
        if question is None and tr is None:
            return
        t = tr or new_translator()
        t.finish("end_turn")
        known.update(t.evidence)
        turns.append(ReplayTurn(strip_context("".join(question or [])), t.answer, t.payload(seconds=None)))
        question, tr = None, None

    for ev in events:
        if isinstance(ev, UserChunk):
            # 同一句话的几块（附加说明 + 正文）编号相同，算一句；换了编号、或者中间已经有回答了，就是新的一问
            if question is None or tr is not None or (ev.message_id is not None and ev.message_id != last_user_id):
                close()
                question = []
            last_user_id = ev.message_id
            question.append(ev.text)
            continue
        if isinstance(ev, (ThoughtChunk, MessageChunk, ToolCall, ToolCallUpdate)):
            if tr is None:
                tr = new_translator()
            tr.feed(ev)
    close()
    return turns
