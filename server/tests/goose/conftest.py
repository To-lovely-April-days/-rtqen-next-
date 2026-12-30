"""真连通测试用的家伙：假模型、假工具、真的 goose、真的起一个后端。

- ``fake_services``：起假模型（OpenAI 兼容）和假的管家工具（MCP），并把接 goose 的配置指过去。
  ``.log_dir`` 下有 requests.jsonl（goose 发给模型的每个请求）和 tool_calls.jsonl（工具被调的记录）。
- ``live``：用 uvicorn 真的起后端（另一个线程），返回 ``Live``：``.base`` 地址、``.login(账号)`` 拿带好令牌的 httpx 客户端。

起的进程用完都关掉；goose 由后端自己的 LocalProcessRunner 起，后端退出时关。
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.goose import runner as goose_runner
from app.goose.settings import goose_settings
from tests.conftest import DEFAULT_PASSWORD
from tests.goose.harness import free_port, parse_sse, start_script, stop_process, wait_port


@dataclass
class FakeServices:
    model_port: int
    steward_port: int
    log_dir: Path
    root: Path


@pytest.fixture()
def fake_services(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    model_port, steward_port = free_port(), free_port()
    procs = []
    try:
        procs.append(start_script("fake_model.py", model_port, log_dir))
        procs.append(start_script("fake_steward.py", steward_port, log_dir))
        monkeypatch.setattr(goose_settings, "goose_provider", "openai")
        monkeypatch.setattr(goose_settings, "openai_host", f"http://127.0.0.1:{model_port}")
        monkeypatch.setattr(goose_settings, "openai_api_key", "test-key")
        monkeypatch.setattr(goose_settings, "goose_model", "fake-model")
        monkeypatch.setattr(goose_settings, "goose_mode", "approve")        # 每个工具都问，好测批准
        monkeypatch.setattr(goose_settings, "goose_root", str(tmp_path / "goose"))
        monkeypatch.setattr(goose_settings, "goose_developer_tools", [])
        monkeypatch.setattr(goose_settings, "steward_mcp_url", f"http://127.0.0.1:{steward_port}/mcp")
        yield FakeServices(model_port, steward_port, log_dir, tmp_path / "goose")
    finally:
        for p in procs:
            stop_process(p)


class Live:
    def __init__(self, base: str) -> None:
        self.base = base
        self.clients: list[httpx.Client] = []

    def login(self, username: str, password: str = DEFAULT_PASSWORD) -> httpx.Client:
        terminal = f"t-{uuid.uuid4().hex[:8]}"
        c = httpx.Client(base_url=self.base, timeout=60.0, trust_env=False, headers={"X-Terminal-Id": terminal})
        self.clients.append(c)
        r = c.post("/api/auth/login", json={"username": username, "password": password, "terminalId": terminal})
        assert r.status_code == 200, r.text
        c.headers["Authorization"] = f"Bearer {r.json()['token']}"
        return c

    @staticmethod
    def ask(client: httpx.Client, question: str, session_id: str | None = None, **extra: Any) -> list[tuple[str, Any]]:
        """问一句，把整段 SSE 收完。"""
        with client.stream("POST", "/api/chat/completions",
                           json={"sessionId": session_id, "question": question, **extra}) as r:
            assert r.status_code == 200, r.read()
            return parse_sse("".join(r.iter_text()))


@pytest.fixture()
def live(app, fake_services):
    import uvicorn

    from app.modules.chat.turns import manager

    goose_runner.set_runner(None)
    manager.runs.clear()
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, name="test-uvicorn", daemon=True)
    thread.start()
    wait_port(port)
    handle = Live(f"http://127.0.0.1:{port}")
    try:
        yield handle
    finally:
        for c in handle.clients:
            c.close()
        server.should_exit = True                 # 正常退出：会走到后端的关闭流程，把 goose 都关掉
        thread.join(30)
        runner = goose_runner._runner
        if isinstance(runner, goose_runner.LocalProcessRunner):
            runner.kill_all_now()                 # 兜底：万一没关干净
        goose_runner.set_runner(None)
        manager.runs.clear()
        time.sleep(0.05)
