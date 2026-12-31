"""本机助手「每次都问」的把关：哪些直接放行、哪些要问人、哪些不问就拒绝；确认卡长什么样；有没有没问就跑了的。

判断只看工具名和参数，不看模型说了什么。只有公司自己的工具（它们自己查权限）和「加载技能」不问；
找不到是哪个工具的、对不上的、不认识的，一律问人。
"""
from __future__ import annotations

import json
import ntpath
import posixpath
from dataclasses import dataclass
from typing import Any

from app.goose.acp import AcpEvent, PermissionRequest, SessionInfo, ToolCall, ToolCallUpdate
from app.goose.translate import OPTION_LABELS, short_tool_name, tool_label

STEWARD = "steward"
RISKY = ("shell", "write", "edit")      # 会动那台电脑的三个
MAX_COMMAND = 20_000                    # 命令再长就没法让人看全了：不问，直接拒绝
MAX_CONTENT = 200_000                   # 写文件、改文件的内容最多给界面这么长

AUTO, ASK, REFUSE = "auto", "ask", "refuse"
ANSWERS = ("allow_once", "reject_once")  # 只认这两个；「一直允许」会让以后不再问

QUESTIONS = {
    "shell": "助手要在这台电脑上跑一条命令，允许吗？",
    "write": "助手要在这台电脑上写一个文件，允许吗？",
    "edit": "助手要改这台电脑上的一个文件，允许吗？",
}


@dataclass
class _Call:
    call: ToolCall
    allowed: bool = False

    @property
    def name(self) -> str:
        return short_tool_name(self.call.tool_name, self.call.extension)

    @property
    def risky(self) -> bool:
        return self.call.extension != STEWARD and self.name in RISKY


class Book:
    """一根线上（一份 goose）没做完的工具调用。每来一个事件记一次（``note``），不管有没有人在听那个会话。"""

    def __init__(self) -> None:
        self.running: dict[str, bool] = {}                      # goose 会话 → 是不是正在跑
        self.loading: set[str] = set()                          # 正在重开、goose 在重放历史的会话
        self._calls: dict[str, dict[str, list[_Call]]] = {}     # goose 会话 → 调用编号 → 还没做完的
        self._asks: dict[str, set[str]] = {}                    # goose 会话 → 问到人、还没答的
        self._matched: dict[str, _Call | None] = {}             # 还没答的问题 → 问的是哪次调用（来的那一刻对好，以后不变）

    def note(self, ev: AcpEvent) -> ToolCall | None:
        """记下一个事件。发现没同意过的命令、写文件已经做了，返回那次调用。"""
        calls = self._calls.setdefault(ev.session_id, {})
        if isinstance(ev, SessionInfo) and ev.running is not None:
            self.running[ev.session_id] = ev.running
            if not ev.running:                                  # 这一轮结束了：编号以后可能重用，清掉
                calls.clear()
                self._asks.pop(ev.session_id, None)
        elif isinstance(ev, ToolCall):
            calls.setdefault(ev.tool_call_id, []).append(_Call(ev))
        elif isinstance(ev, PermissionRequest):
            same = calls.get(ev.tool_call_id) or []
            ok = len(same) == 1 and same[0].call.raw_input == ev.raw_input
            self._matched[str(ev.request_id)] = same[0] if ok else None
            if self.judge(ev) == ASK:
                self._asks.setdefault(ev.session_id, set()).add(str(ev.request_id))
        elif isinstance(ev, ToolCallUpdate):
            same = calls.get(ev.tool_call_id) or []
            bad = None
            if ev.status in ("in_progress", "completed") and ev.session_id not in self.loading:
                risky = [c for c in same if c.risky]
                if risky and not any(c.allowed for c in same):
                    bad = risky[0].call
            if ev.status in ("completed", "failed"):
                calls.pop(ev.tool_call_id, None)
            return bad
        return None

    def forget(self, session_id: str) -> None:
        """这个会话没做完的都不记了（重开老对话以后）。"""
        self._calls.pop(session_id, None)
        self._asks.pop(session_id, None)

    def _match(self, req: PermissionRequest) -> _Call | None:
        """问的是哪一次调用：没做完的里面这个编号只有一个，而且参数一样，才算对上。"""
        return self._matched.get(str(req.request_id))

    def judge(self, req: PermissionRequest) -> str:
        call = self._match(req)
        if call is not None and (call.call.extension == STEWARD or call.name == "load_skill"):
            return AUTO
        return REFUSE if len(describe(req, call)[1].get("command") or "") > MAX_COMMAND else ASK

    def waiting(self, session_id: str) -> int:
        """问到人、还没答的有几件。"""
        return len(self._asks.get(session_id, ()))

    def answered(self, req: PermissionRequest, allow: bool) -> None:
        """这一问答过了。同意的记下来，后面看到它做了才不算「没问就跑」。"""
        self._asks.get(req.session_id, set()).discard(str(req.request_id))
        self._matched.pop(str(req.request_id), None)
        if allow:
            for c in self._calls.get(req.session_id, {}).get(req.tool_call_id) or []:
                if not c.allowed and c.call.raw_input == req.raw_input:
                    c.allowed = True
                    return

    def card(self, req: PermissionRequest, *, ask_id: str, device_name: str, folder: str, platform: str) -> dict[str, Any]:
        """确认卡（AskSpec，多一个 ``action``）。命令和路径永远完整，内容太长的截断并写明。"""
        kind, what = describe(req, self._match(req))
        action: dict[str, Any] = {"askId": ask_id, "kind": kind, "deviceName": device_name, "folder": folder,
                                  "command": what.get("command"), "path": what.get("path"), "content": None,
                                  "before": None, "after": None, "outside": None, "truncated": False,
                                  "waiting": max(0, self.waiting(req.session_id) - 1)}
        for key in ("content", "before", "after"):
            text = what.get(key)
            if text is not None:
                action[key] = text[:MAX_CONTENT]
                action["truncated"] = action["truncated"] or len(text) > MAX_CONTENT
        if action["path"] is not None:
            action["outside"] = outside(folder, action["path"], platform)
        question = QUESTIONS.get(kind) or f"助手要在这台电脑上用「{self._label(req)}」，允许吗？"
        return {"question": question, "options": [{"label": OPTION_LABELS[k][0], "detail": None} for k in ANSWERS],
                "multiple": False, "more": None, "action": action}

    def _label(self, req: PermissionRequest) -> str:
        call = self._match(req)
        return tool_label(call.name, call.call.title) if call else "一个没认出来的工具"


def describe(req: PermissionRequest, call: _Call | None) -> tuple[str, dict[str, str]]:
    """（哪一类, 要给人看的内容）。工具认得、参数也是那几样，才按命令、写、改显示；别的把参数原样给出来。"""
    raw = req.raw_input
    fields = {"shell": ("command",), "write": ("path", "content"), "edit": ("path", "before", "after")}
    if call is not None and call.risky and isinstance(raw, dict):
        want = fields[call.name]
        # 多出来的参数也要让人看到：不是正好这几样的按「其它」显示
        if set(raw) == set(want) and all(isinstance(raw[k], str) for k in want):
            return call.name, {k: raw[k] for k in want}
    return "other", {"command": json.dumps(raw, ensure_ascii=False, indent=1)}


def outside(folder: str, path: str, platform: str) -> bool:
    """按字面看，这个路径在不在工作文件夹外面。只是提醒：软链接看不出来。"""
    if path.startswith("~"):
        return True
    p = ntpath if platform.startswith("win32") else posixpath
    root = p.normcase(p.normpath(folder))
    full = p.normcase(p.normpath(p.join(folder, path)))
    return full != root and not full.startswith(root.rstrip(p.sep) + p.sep)
