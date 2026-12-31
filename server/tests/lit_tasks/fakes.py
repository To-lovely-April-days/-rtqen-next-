"""后台问模型用的假 goose：不起进程，问什么由 ``reply(问的话) -> 回答`` 决定。

``model`` fixture 给出一个 ``FakeModel``：
- ``model.reply = lambda text: "……"`` 定回答；也可以返回一个异常（当作 goose 报错）；``model.delay`` 是每问等几秒；
- ``model.prompts`` 记着问过的每一句；``model.sessions`` 是开过几个会话；``model.unavailable = "话"`` 让 goose 起不来。
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.goose import runner as goose_runner
from app.goose.acp import MessageChunk, NewSession, PromptDone
from app.goose.runner import GooseInstance, GooseRunner, GooseUnavailable


class FakeModel:
    connected = True

    def __init__(self) -> None:
        self.reply: Any = lambda text: "好的"
        self.delay = 0.0
        self.prompts: list[str] = []
        self.sessions: list[dict[str, Any]] = []
        self.cancels: list[str] = []
        self.unavailable: str | None = None
        self._cancel: dict[str, asyncio.Event] = {}

    async def new_session(self, cwd, enabled_extensions=None, mcp_servers=None, *, hidden=False):
        self.sessions.append({"cwd": cwd, "enabled_extensions": enabled_extensions, "hidden": hidden})
        sid = f"bg-{len(self.sessions)}"
        return NewSession(sid, {"sessionId": sid})

    def busy(self, session_id):
        return False

    async def cancel(self, session_id):
        self.cancels.append(session_id)
        self._cancel.setdefault(session_id, asyncio.Event()).set()

    async def respond_permission(self, request_id, option_id):
        pass

    async def close(self):
        pass

    async def prompt(self, session_id, prompt):
        text = prompt if isinstance(prompt, str) else "\n".join(b.get("text", "") for b in prompt)
        self.prompts.append(text)
        cancel = self._cancel.setdefault(session_id, asyncio.Event())
        cancel.clear()
        if self.delay:
            try:
                await asyncio.wait_for(cancel.wait(), self.delay)
                yield PromptDone(session_id, "cancelled", {})
                return
            except asyncio.TimeoutError:
                pass
        answer = self.reply(text)
        if isinstance(answer, Exception):
            raise answer
        half = len(answer) // 2
        yield MessageChunk(session_id, answer[:half])
        await asyncio.sleep(0)
        yield MessageChunk(session_id, answer[half:])
        yield PromptDone(session_id, "end_turn", {})


class _Instance(GooseInstance):
    fake: FakeModel = None  # type: ignore[assignment]

    async def acp(self):
        return self.fake


class FakeRunner(GooseRunner):
    def __init__(self, tmp_path, model: FakeModel) -> None:
        self.model = model
        self.tmp_path = tmp_path
        self.instances: dict[str, _Instance] = {}

    async def ensure(self, user_id):
        if self.model.unavailable:
            raise GooseUnavailable(self.model.unavailable)
        key = str(user_id)
        if key not in self.instances:
            inst = _Instance(user_key=key, ws_url="ws://fake", http_url="http://fake",
                             root_dir=self.tmp_path / key / "root", work_dir=self.tmp_path / key / "work")
            inst.fake = self.model
            self.instances[key] = inst
        return self.instances[key]

    def get(self, user_id):
        return self.instances.get(str(user_id))

    async def stop(self, user_id):
        self.instances.pop(str(user_id), None)

    async def reap_idle(self):
        return []

    async def shutdown(self):
        self.instances.clear()


@pytest.fixture()
def model(app, tmp_path):
    from app.modules.home.cache import cache

    fake = FakeModel()
    goose_runner.set_runner(FakeRunner(tmp_path, fake))
    cache.clear()
    yield fake
    goose_runner.set_runner(None)
    cache.clear()
