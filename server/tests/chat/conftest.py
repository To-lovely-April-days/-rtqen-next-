"""对话这块的测试：不起真 goose，用一个照着录下来的线上样子演的假 goose。

- ``fake_goose``：假的 goose（``ScriptedAcp``）。问的话里有「查资料」就演「调工具要批准」那一段，
  有「慢慢说」就一直说到被喊停，有「出错」就报错，有「再说说」就不查、直接引前一轮的 [1]（「说错数」同样但数字是错的），
  有「白查」就查了资料却一条不引用，有「问用户」就演「工具停下来问用户」（结果里带 rtqen.ask，然后一直写到被喊停），
  别的演「你好」那一段。
- ``chat``：登录好、能聊天的 TestClient（开着应用的事件循环，一轮回答能跨两次请求接着做）。``chat.user`` 是账号。
- ``ask(client, 问题, 对话编号=None)`` → [(事件名, 内容)]。
"""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.goose import runner as goose_runner
from app.goose.acp import (AcpError, MessageChunk, NewSession, PermissionRequest, PromptDone, ThoughtChunk,
                           ToolCall, ToolCallUpdate, events_from_frames)
from app.goose.runner import GooseInstance, GooseRunner, GooseUnavailable
from tests.conftest import DEFAULT_PASSWORD
from tests.goose.harness import load_frames, parse_sse


ASK_CARD = {"question": "要哪一台？", "multiple": False, "more": None,
            "options": [{"label": "50L 加氢釜", "detail": "2024 年，316L"}, {"label": "100L 反应釜", "detail": None}]}


class ScriptedAcp:
    """假的 ACP 连接：和 app.goose.acp.AcpClient 同样的方法，事件照 fixtures 里录的演。"""

    connected = True

    def __init__(self) -> None:
        self.new_sessions: list[dict[str, Any]] = []
        self.loads: list[dict[str, Any]] = []
        self.prompts: list[tuple[str, list[dict[str, Any]]]] = []
        self.permission_answers: list[Any] = []
        self.cancels: list[str] = []
        self.history: list[Any] = []          # session/load 时重发的历史
        self.lost = False                     # True = goose 那边找不到这个会话了
        self.extension_ok = True
        # 思考强度：给了能选的值，新建的会话就报这一项（真 goose 的 session/new 也这么报）；None = goose 没报
        self.thinking_values: list[str] | None = None
        self.session_options: dict[str, list[dict[str, Any]]] = {}
        self.effort_sets: list[tuple[str, str]] = []
        self._permission: asyncio.Future | None = None
        self._cancel: dict[str, asyncio.Event] = {}
        self._busy: set[str] = set()

    async def new_session(self, cwd, enabled_extensions=None, mcp_servers=None, *, hidden=False):
        self.new_sessions.append({"cwd": cwd, "enabled_extensions": enabled_extensions})
        sid = f"g-{len(self.new_sessions)}"
        if self.thinking_values is not None:
            self.session_options[sid] = [self._thinking("off")]
        return NewSession(sid, {"sessionId": sid, "_meta": {"extensionResults": [
            {"name": "steward", "success": self.extension_ok}]}})

    def _thinking(self, current: str) -> dict[str, Any]:
        return {"id": "thinking_effort", "category": "thought_level", "currentValue": current,
                "options": [{"value": v, "name": v} for v in self.thinking_values or []]}

    async def set_config_option(self, session_id, option_id, value):
        self.effort_sets.append((session_id, value))
        if value in (self.thinking_values or []):          # 真 goose：不认的值原样不动
            self.session_options[session_id] = [self._thinking(value)]
        return self.session_options.get(session_id, [])

    async def load_session(self, session_id, cwd, mcp_servers=None, timeout=None):
        self.loads.append({"session_id": session_id, "cwd": cwd, "mcp_servers": mcp_servers})
        if self.lost:
            raise AcpError(-32002, "Resource not found", f"Session not found: {session_id}", "session/load")
        return list(self.history)

    def busy(self, session_id):
        return session_id in self._busy

    async def cancel(self, session_id):
        self.cancels.append(session_id)
        self._cancel.setdefault(session_id, asyncio.Event()).set()

    async def respond_permission(self, request_id, option_id):
        self.permission_answers.append(option_id)
        if self._permission is not None and not self._permission.done():
            self._permission.set_result(option_id)

    async def close(self):
        pass

    async def prompt(self, session_id, prompt):
        blocks = [{"type": "text", "text": prompt}] if isinstance(prompt, str) else prompt
        self.prompts.append((session_id, blocks))
        text = blocks[-1]["text"]
        cancel = self._cancel.setdefault(session_id, asyncio.Event())
        cancel.clear()
        self._busy.add(session_id)
        try:
            if "出错" in text:
                yield ThoughtChunk(session_id, "想一下。")
                raise AcpError(-32603, "Internal error", "model down", "session/prompt")
            if "慢慢说" in text:
                yield ThoughtChunk(session_id, "想第 1 点。")
                yield MessageChunk(session_id, "第 1 句。")
                await cancel.wait()
                yield PromptDone(session_id, "cancelled", {})
                return
            if "再说说" in text or "说错数" in text:
                # 追问：模型不再查，直接引前一轮的 [1]
                mpa = 12 if "说错数" in text else 10
                yield MessageChunk(session_id, f"按规程，压力不超过 {mpa} MPa [1]。")
                yield PromptDone(session_id, "end_turn", {"outputTokens": 9})
                return
            if "问用户" in text:
                # 工具自己停下来问用户（ask_user）：结果里带 rtqen.ask。真 goose 这时会接着让模型往下写，直到被喊停
                yield MessageChunk(session_id, "我先确认一下。")
                yield ToolCall(session_id, "call_a1", "steward: ask user", "steward__ask_user", "steward",
                               {"question": "要哪一台？"})
                yield ToolCallUpdate(session_id, "call_a1", "completed", text="问题已经交给用户",
                                     raw_output={"rtqen": {"result": "2 个选项，等你选", "ask": ASK_CARD}})
                yield MessageChunk(session_id, "（模型接着写的字，不该到用户那里）")
                await cancel.wait()
                yield PromptDone(session_id, "cancelled", {})
                return
            if "白查" in text:
                # 查了资料（不用批准），回答里一条都没引用
                yield ToolCall(session_id, "call_w1", "steward: kb search · 反应釜 夹套", "steward__kb_search", "steward",
                               {"query": "反应釜 夹套"})
                yield ToolCallUpdate(session_id, "call_w1", "completed", text="[7] 别的资料",
                                     raw_output={"rtqen": {"cards": [], "sources": [
                                         {"n": 7, "kind": "doc", "title": "别的资料.pdf", "text": "和问题无关的一段。"}]}})
                yield MessageChunk(session_id, "资料里没有找到这方面的内容。")
                yield PromptDone(session_id, "end_turn", {"outputTokens": 9})
                return
            name = "kb_approve" if "查资料" in text else "hello"
            for ev in events_from_frames(load_frames(name)):
                ev.session_id = session_id
                if isinstance(ev, PermissionRequest):
                    self._permission = asyncio.get_running_loop().create_future()
                    yield ev
                    waiter = asyncio.ensure_future(cancel.wait())
                    await asyncio.wait({self._permission, waiter}, return_when=asyncio.FIRST_COMPLETED)
                    waiter.cancel()
                    option = self._permission.result() if self._permission.done() else None
                    if cancel.is_set() or option is None:
                        yield PromptDone(session_id, "cancelled", {})
                        return
                    if str(option).startswith("reject"):
                        yield ToolCallUpdate(session_id, ev.tool_call_id, "failed",
                                             text="The user has declined to run this tool. DO NOT …")
                        yield MessageChunk(session_id, "那就不查了。")
                        yield PromptDone(session_id, "end_turn", {"outputTokens": 5})
                        return
                    continue
                await asyncio.sleep(0)
                yield ev
        finally:
            self._busy.discard(session_id)


class FakeInstance(GooseInstance):
    fake: ScriptedAcp = None  # type: ignore[assignment]

    async def acp(self):
        return self.fake


class FakeRunner(GooseRunner):
    def __init__(self, tmp_path) -> None:
        self.acp = ScriptedAcp()
        self.tmp_path = tmp_path
        self.unavailable: str | None = None
        self.instances: dict[str, FakeInstance] = {}
        self.shut = False

    async def ensure(self, user_id):
        if self.unavailable:
            raise GooseUnavailable(self.unavailable)
        key = str(user_id)
        if key not in self.instances:
            inst = FakeInstance(user_key=key, ws_url="ws://fake", http_url="http://fake",
                                root_dir=self.tmp_path / key / "root", work_dir=self.tmp_path / key / "work")
            inst.fake = self.acp
            self.instances[key] = inst
        return self.instances[key]

    def get(self, user_id):
        return self.instances.get(str(user_id))

    async def stop(self, user_id):
        self.instances.pop(str(user_id), None)

    async def reap_idle(self):
        return []

    async def shutdown(self):
        self.shut = True
        self.instances.clear()


@pytest.fixture()
def fake_goose(app, tmp_path):
    from app.modules.chat.turns import manager

    fake = FakeRunner(tmp_path)
    goose_runner.set_runner(fake)
    manager.runs.clear()
    yield fake
    manager.runs.clear()
    goose_runner.set_runner(None)


def _login(client: TestClient, username: str, password: str = DEFAULT_PASSWORD) -> None:
    terminal = f"t-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/auth/login", json={"username": username, "password": password, "terminalId": terminal})
    assert r.status_code == 200, r.text
    client.headers["Authorization"] = f"Bearer {r.json()['token']}"
    client.headers["X-Terminal-Id"] = terminal


@pytest.fixture()
def chat_as(app, fake_goose, make_user):
    """chat_as(role="presales", permissions=None) → 登录好的 TestClient（应用的事件循环一直开着）。"""
    opened: list[TestClient] = []

    def _make(role: str | None = "presales", permissions: list[str] | None = None, **kwargs) -> TestClient:
        user = make_user(role=role, permissions=permissions, **kwargs)
        c = TestClient(app)
        c.__enter__()
        opened.append(c)
        _login(c, user.username)
        c.user = user                    # type: ignore[attr-defined]
        return c

    yield _make
    for c in opened:
        c.__exit__(None, None, None)


@pytest.fixture()
def chat(chat_as):
    return chat_as(permissions=["qa.internal"])


def ask(client: TestClient, question: str, session_id: str | None = None, **extra: Any) -> list[tuple[str, Any]]:
    r = client.post("/api/chat/completions", json={"sessionId": session_id, "question": question, **extra})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    return parse_sse(r.text)
