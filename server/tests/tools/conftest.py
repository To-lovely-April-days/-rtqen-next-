"""工具测试共用的东西。

- ``live``        把测试用的后端真的起在本机一个端口上（MCP 客户端、goose 都要走真 HTTP）
- ``tool_token``  给某个账号发一张身份令牌：tool_token(user, "会话编号")
- ``mcp``         用官方库的真客户端连上去：``async with mcp(token) as client: await client.call_tool(...)``
- ``run_tool``    不走网络，直接按服务器里的路子调一次工具（认人、查权限、查参数都照走）
- ``attachments`` 假的「对话附件」那一块（``FakeAttachments``）：``attachments.add("a.docx", b"...", text="…")`` 放一个附件，
                  ``attachments.made`` 是工具交出去的文件
- ``sandbox``     假的代码解释器：``sandbox.reply(stdout="…", files={"a.xlsx": 字节})`` 排好下一次运行回什么，``sandbox.runs`` 是收到的请求
- ``services_http`` 把内网那几个服务的请求接到一个函数上：``services_http(lambda request: httpx.Response(...))``
- ``public_http`` 把出外网的请求接到一个函数上（不真的解析域名、不真的连）
"""
from __future__ import annotations

import socket
import threading
import time
from contextlib import asynccontextmanager

import httpx2
import pytest
import uvicorn

import base64
import json
import uuid
from dataclasses import dataclass

import httpx

from app.core.errors import ApiError
from app.core.identity import issue_tool_token
from app.tools import access, ask_tools, biz_tools, browser_rules, files, hazard, lookups, outbound, services
from app.tools.registry import registry


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _reset_tools() -> None:
    registry.clear()
    access.reset()
    outbound.clear_sensitive_terms()
    outbound.set_fetcher(None)
    outbound.http_transport = None
    services.http_transport = None
    files.reset()
    biz_tools.reset()
    ask_tools.install_memory(None)
    hazard.install_source(None)
    hazard._forget_module_cache()
    lookups.forget_epo_token()
    browser_rules.activity.__init__()


@pytest.fixture(autouse=True)
def _clean_tool_state():
    _reset_tools()
    yield
    _reset_tools()


# ── 假的「对话附件」那一块 ─────────────────────────────

@dataclass
class FakeAttachment:
    id: str
    name: str
    mime: str
    size: int


@dataclass
class FakeMade:
    id: str
    url: str
    name: str
    size: int


class FakeAttachments:
    """照 ``app/tools/files.py`` 里写的约定做的假实现（只认本人、存好就算提交）。"""

    def __init__(self) -> None:
        self.items: dict[str, tuple[FakeAttachment, bytes, str | None]] = {}
        self.made: list[tuple[FakeMade, bytes, str]] = []
        self.pages: dict[tuple[str, int], bytes] = {}
        self.refuse_made: str | None = None        # 设了就不收做好的文件（话是给模型看的那句）

    def add(self, name: str, data: bytes = b"x", *, text: str | None = None, mime: str = "") -> FakeAttachment:
        att = FakeAttachment(str(uuid.uuid4()), name, mime, len(data))
        self.items[att.id] = (att, data, text)
        return att

    def made_named(self, name: str) -> bytes:
        return next(data for m, data, _ in self.made if m.name == name)

    # 约定的四个函数 + 两个可选的
    def list_for_session(self, db, user, session_id):
        return [a for a, _, _ in self.items.values()]

    def read_text(self, db, user, attachment_id, max_chars=None):
        att, _, text = self.items[str(attachment_id)]
        if text is None:
            raise ApiError.rule("ATTACH_NOT_READY", f"「{att.name}」还没读出文字")
        return text if max_chars is None else text[:max_chars]

    def read_bytes(self, db, user, attachment_id):
        if str(attachment_id) not in self.items:
            raise ApiError.not_found("NOT_FOUND", "没有这个附件")
        return self.items[str(attachment_id)][1]

    def save_made_file(self, db, user, session_id, name, data, mime=None):
        if self.refuse_made is not None:
            raise ApiError.rule("MADE_FORMAT", self.refuse_made)
        mid = str(uuid.uuid4())
        m = FakeMade(mid, f"/api/chat/made-files/{mid}", name, len(data))
        self.made.append((m, data, mime or ""))
        return m

    def save_made_page(self, made_id, n, jpeg):
        self.pages[(str(made_id), n)] = jpeg

    def read_made_bytes(self, db, user, made_id):
        return next((data for m, data, _ in self.made if m.id == str(made_id)), None)


@pytest.fixture()
def attachments():
    fake = FakeAttachments()
    files.install(fake)
    return fake


# ── 假的内网服务 ──────────────────────────────────────

@pytest.fixture()
def services_http():
    """services_http(handler)：内网那几个服务（沙箱、office、模型、图像、DWSIM、浏览器）的请求都交给 handler。"""
    def _install(handler):
        services.http_transport = httpx.MockTransport(handler)

    return _install


class FakeSandbox:
    """假的代码解释器（只认 POST /run）。别的地址的请求交给 ``other``（没给就回 404）。"""

    def __init__(self) -> None:
        self.runs: list[dict] = []
        self.replies: list[dict] = []
        self.other = None
        self.down = False

    def reply(self, stdout: str = "", error: str | None = None, files: dict[str, bytes] | None = None,
              images: list[str] | None = None, skipped: list[str] | None = None, seconds: float = 0.5) -> None:
        self.replies.append({
            "stdout": stdout, "error": error, "images": images or [], "seconds": seconds, "skipped": skipped or [],
            "files": [{"name": n, "size": len(d), "data": base64.b64encode(d).decode()} for n, d in (files or {}).items()]})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/run" and request.url.host == "sandbox":
            if self.down:
                raise httpx.ConnectError("refused")
            assert request.headers.get("content-length") == str(len(request.content))   # 对面的小服务读不了分块发的
            assert "chunked" not in request.headers.get("transfer-encoding", "")
            self.runs.append(json.loads(request.content))
            body = self.replies.pop(0) if self.replies else {"stdout": "", "error": None, "images": [], "files": [], "skipped": [], "seconds": 0.1}
            return httpx.Response(200, json=body)
        if self.other is not None:
            return self.other(request)
        return httpx.Response(404, json={"error": "not found"})


@pytest.fixture()
def sandbox(services_http):
    fake = FakeSandbox()
    services_http(fake)
    return fake


@pytest.fixture()
def public_http():
    """public_http(handler)：出外网的请求（PubChem、OpenAlex、欧洲专利局、读网页）都交给 handler，域名一律当成公网地址。"""
    def _install(handler):
        outbound.set_fetcher(outbound.WebFetcher(transport=httpx.MockTransport(handler), resolver=lambda host, port: ["93.184.216.34"]))

    return _install


@pytest.fixture()
def live(app):
    """起一个真的 uvicorn（另一条线程），返回地址，如 http://127.0.0.1:53124。"""
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started, "后端没起来"
    # 后端启动时资料那块会把查资料的范围换成它自己的；这里测的是工具这块自己的默认规矩和换实现的口，所以换回默认
    access.reset()
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture()
def tool_token():
    def _issue(user, session_id: str = "s1", ttl_minutes: int | None = None) -> str:
        return issue_tool_token(user, session_id, ttl_minutes)

    return _issue


@pytest.fixture()
def mcp(live):
    """``async with mcp(token) as client``：官方库的客户端，带着身份令牌连 /mcp。"""
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    @asynccontextmanager
    async def _connect(token: str | None, **client_options):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with httpx2.AsyncClient(headers=headers, timeout=30) as http:
            transport = streamable_http_client(f"{live}/mcp", http_client=http)
            async with Client(transport, **client_options) as client:
                yield client

    return _connect


@pytest.fixture()
def run_tool(app):
    """run_tool(user, "calculate", {"expression": "1+1"}, session="s1") → MCP 的 CallToolResult。"""
    from app.tools import server

    def _run(user, name: str, args: dict | None = None, session: str = "s1", progress=None):
        token = issue_tool_token(user, session)
        return server._call_sync(name, dict(args or {}), f"Bearer {token}", f"t-{time.monotonic_ns()}", progress)

    return _run


def text_of(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


def rtqen(result) -> dict:
    return result.structured_content["rtqen"]
