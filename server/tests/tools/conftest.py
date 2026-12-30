"""工具测试共用的东西。

- ``live``        把测试用的后端真的起在本机一个端口上（MCP 客户端、goose 都要走真 HTTP）
- ``tool_token``  给某个账号发一张身份令牌：tool_token(user, "会话编号")
- ``mcp``         用官方库的真客户端连上去：``async with mcp(token) as client: await client.call_tool(...)``
- ``run_tool``    不走网络，直接按服务器里的路子调一次工具（认人、查权限、查参数都照走）
"""
from __future__ import annotations

import socket
import threading
import time
from contextlib import asynccontextmanager

import httpx2
import pytest
import uvicorn

from app.core.identity import issue_tool_token
from app.tools import access, outbound
from app.tools.registry import registry


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _clean_tool_state():
    registry.clear()
    access.reset()
    outbound.clear_sensitive_terms()
    outbound.set_fetcher(None)
    outbound.http_transport = None
    yield
    registry.clear()
    access.reset()
    outbound.clear_sensitive_terms()
    outbound.set_fetcher(None)
    outbound.http_transport = None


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
