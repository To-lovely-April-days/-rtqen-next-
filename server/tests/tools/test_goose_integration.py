"""真 goose 调我们的工具：本机装好的 goose（spike/goose/node_modules/.bin/goose）+ 假模型 + 真起来的后端。

验四件事：goose 带着我们给的身份令牌来调；模型拿到的工具清单是这个人能用的那些；
工具中途报的进度到得了界面这边；卡片数据（依据）只到界面，模型只看到那段文字。
没装 goose 自动跳过。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.tools.conftest import free_port

from app.goose.settings import resolve_goose_bin

# 和后端自己找 goose 用同一个办法：npm 装的那个壳要 node 才能跑，这里直接拿旁边的真程序
GOOSE = Path(resolve_goose_bin(os.environ.get("GOOSE_BIN") or None) or
             Path(__file__).resolve().parents[3] / "spike" / "goose" / "node_modules" / ".bin" / "goose")
SECRET = "tools-test-secret"

pytestmark = pytest.mark.goose


def _wait_port(port: int, timeout: float = 20.0) -> None:
    import socket

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"端口 {port} 一直没起来")


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture()
def goose(tmp_path):
    """起假模型和一份 goose serve。返回 (goose 端口, 工作文件夹, 假模型的日志目录)。"""
    model_port, goose_port = free_port(), free_port()
    logs = tmp_path / "logs"
    work = tmp_path / "work"
    for d in (logs, work, tmp_path / "goose"):
        d.mkdir()
    model = subprocess.Popen([sys.executable, str(Path(__file__).with_name("fake_model.py")), str(model_port), str(logs)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    env = {**os.environ, "GOOSE_PATH_ROOT": str(tmp_path / "goose"), "GOOSE_DISABLE_KEYRING": "1",
           "GOOSE_PROVIDER": "openai", "OPENAI_HOST": f"http://127.0.0.1:{model_port}", "OPENAI_API_KEY": "x",
           "GOOSE_MODEL": "fake-model", "GOOSE_MODE": "auto", "GOOSE_SERVER__SECRET_KEY": SECRET,
           "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    with open(logs / "goose.log", "wb") as log:
        server = subprocess.Popen([str(GOOSE), "serve", "--port", str(goose_port)], env=env, cwd=str(work),
                                  stdout=log, stderr=subprocess.STDOUT)
    try:
        _wait_port(model_port)
        _wait_port(goose_port)
        yield goose_port, work, logs
    finally:
        _stop(server)
        _stop(model)


async def _ask(goose_port: int, cwd: Path, mcp_url: str, token: str, text: str) -> tuple[dict, list[dict], dict]:
    """连上 goose（ACP），新建一个只开我们工具的会话，问一句。返回（新建会话的结果, 收到的事件, 这一轮的结果）。"""
    import websockets

    updates: list[dict] = []
    async with websockets.connect(f"ws://127.0.0.1:{goose_port}/acp?token={SECRET}", max_size=None) as ws:
        next_id = 0

        async def call(method: str, params: dict) -> dict:
            nonlocal next_id
            next_id += 1
            mine = next_id
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": mine, "method": method, "params": params}))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=60))
                if msg.get("id") == mine and "method" not in msg:
                    if "error" in msg:
                        raise RuntimeError(f"{method}: {msg['error']}")
                    return msg["result"]
                if msg.get("method") == "session/update":
                    updates.append(msg["params"]["update"])
                elif msg.get("method") == "session/request_permission":
                    options = msg["params"].get("options") or []
                    allow = next((o for o in options if o.get("kind") == "allow_once"), options[0])
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                              "result": {"outcome": {"outcome": "selected", "optionId": allow["optionId"]}}}))
                elif "id" in msg and "method" in msg:
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                                              "error": {"code": -32601, "message": "not supported"}}))

        await call("initialize", {"protocolVersion": 1, "clientInfo": {"name": "rtqen-tools-test", "version": "0"},
                                  "clientCapabilities": {}})
        steward = {"type": "http", "name": "steward", "url": mcp_url,
                   "headers": [{"name": "Authorization", "value": f"Bearer {token}"}]}
        session = await call("session/new", {"cwd": str(cwd), "mcpServers": [],
                                             "_meta": {"enabledExtensions": [{"type": "mcp", "server": steward}]}})
        result = await call("session/prompt", {"sessionId": session["sessionId"], "prompt": [{"type": "text", "text": text}]})
        return session, updates, result


@pytest.mark.skipif(not GOOSE.exists(), reason="本机没有 goose")
async def test_real_goose_calls_our_tools(live, goose, make_user, tool_token, kb, audit_rows):
    goose_port, work, logs = goose
    ds = kb.ensure_dataset("tech", "技术资料")
    kb.add_text(ds, "高压釜操作规程.txt", "密封面每次开釜后检查，发现划痕要研磨。")
    user = make_user(permissions=["qa.internal"])

    session, updates, result = await _ask(goose_port, work, f"{live}/mcp", tool_token(user, "conv-1"), "请查资料：高压釜密封")
    assert result.get("stopReason") == "end_turn", (result, (logs / "goose.log").read_text(errors="replace")[-2000:])

    # 模型拿到的工具：我们的工具（goose 加了前缀），都是这个人能用的
    requests = [json.loads(line) for line in (logs / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
    with_tools = [r for r in requests if r.get("tools")]
    offered = {t["function"]["name"] for t in with_tools[0]["tools"]}
    ours = {n.split("__", 1)[1] for n in offered if n.startswith("steward__")}
    assert {"search_knowledge", "read_document", "calculate", "convert_unit", "show_block", "show_table",
            "web_search", "open_webpage"} <= ours, offered
    described = next(t["function"] for t in with_tools[0]["tools"] if t["function"]["name"].endswith("search_knowledge"))
    assert "公司资料库" in described["description"] and described["parameters"]["required"] == ["query"]

    # 工具开始 → 中途的进度 → 做完，结果里的卡片数据原样到界面这边
    calls = [u for u in updates if u.get("sessionUpdate") == "tool_call"]
    assert calls and calls[0]["_meta"]["goose"]["toolCall"]["toolName"].endswith("search_knowledge")
    progress = [u["_meta"]["toolNotification"]["params"].get("message", "") for u in updates
                if u.get("sessionUpdate") == "tool_call_update" and "toolNotification" in (u.get("_meta") or {})]
    assert any("资料库" in m for m in progress), updates
    done = next(u for u in updates if u.get("sessionUpdate") == "tool_call_update" and u.get("status") == "completed")
    rt = done["rawOutput"]["rtqen"]
    assert rt["sources"][0]["n"] == 1 and rt["sources"][0]["title"] == "高压釜操作规程.txt"
    assert rt["step"]["label"] == "搜索资料" and rt["result"].startswith("找到")
    assert "密封面每次开釜后检查" in json.dumps(done["content"], ensure_ascii=False)

    # 模型只看到给它的那段文字（带 [1]），看不到给界面的卡片数据
    tool_msgs = [m for r in requests for m in r.get("messages", []) if m.get("role") == "tool"]
    assert tool_msgs
    seen_by_model = json.dumps(tool_msgs[-1], ensure_ascii=False)
    assert "[1] 《高压釜操作规程.txt》" in seen_by_model and "密封面每次开釜后检查" in seen_by_model
    assert "rtqen" not in seen_by_model and "chunkKey" not in seen_by_model and "docRef" not in seen_by_model

    # 模型的回答流过来了
    answer = "".join(u["content"].get("text", "") for u in updates if u.get("sessionUpdate") == "agent_message_chunk")
    assert "[1]" in answer


@pytest.mark.skipif(not GOOSE.exists(), reason="本机没有 goose")
async def test_real_goose_without_a_valid_token_gets_no_tools(live, goose, make_user, tool_token):
    goose_port, work, logs = goose
    user = make_user(permissions=["qa.internal"])
    expired = tool_token(user, "conv-1", ttl_minutes=-1)
    session, updates, result = await _ask(goose_port, work, f"{live}/mcp", expired, "请查资料：高压釜密封")
    # goose 1.64：会话照开，但这份工具没接上，原因里是我们回的 401
    ext = next(e for e in session["_meta"]["extensionResults"] if e["name"] == "steward")
    assert ext["success"] is False and "401" in ext["error"] and "TOOL_TOKEN_INVALID" in ext["error"]
    requests = [json.loads(line) for line in (logs / "requests.jsonl").read_text(encoding="utf-8").splitlines()]
    offered = {t["function"]["name"] for r in requests for t in (r.get("tools") or [])}
    assert not any(n.startswith("steward__") for n in offered), offered
    assert not [u for u in updates if u.get("sessionUpdate") == "tool_call"]
