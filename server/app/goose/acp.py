"""和 goose serve 说话：WebSocket 上的 JSON-RPC（ACP）。

线上真实的样子见 ``spike/goose/probe.mjs`` 和 ``tests/goose/fixtures/*.jsonl``。

用法::

    acp = AcpClient("ws://127.0.0.1:端口/acp?token=密钥")
    await acp.connect()                                   # 连上并握手
    s = await acp.new_session(cwd, enabled_extensions=[...])
    async for ev in acp.prompt(s.session_id, "你好"):
        ...                                               # MessageChunk / ThoughtChunk / ToolCall / PermissionRequest / PromptDone …
    await acp.cancel(s.session_id)                        # 中途喊停
    await acp.respond_permission(ev.request_id, "allow_once")
    await acp.close()

一条连接可以同时带多个会话；每个会话同一时刻只跑一轮提问。
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

log = logging.getLogger("rtqen.goose.acp")

PROTOCOL_VERSION = 1


class AcpError(Exception):
    """goose 回了一个错。``code`` 是 JSON-RPC 的错误号（-32002 = 找不到）。"""

    def __init__(self, code: int, message: str, data: Any = None, method: str = "") -> None:
        super().__init__(f"{method}: {message}" + (f"（{data}）" if data else ""))
        self.code = code
        self.message = message
        self.data = data
        self.method = method

    @property
    def not_found(self) -> bool:
        return self.code == -32002


class AcpClosed(Exception):
    """连接断了（goose 退了、被拒、网络断）。"""


# ── 事件（goose 发来的每一条，认出来变成下面这些）──────────────

@dataclass
class AcpEvent:
    session_id: str


@dataclass
class MessageChunk(AcpEvent):
    """回答的一小段字。"""
    text: str
    message_id: str | None = None


@dataclass
class ThoughtChunk(AcpEvent):
    """思考过程的一小段字。"""
    text: str
    message_id: str | None = None


@dataclass
class UserChunk(AcpEvent):
    """用户说的话（只在重开老会话、goose 重发历史时出现）。"""
    text: str
    message_id: str | None = None


@dataclass
class ToolCall(AcpEvent):
    """开始调一个工具。"""
    tool_call_id: str
    title: str = ""
    tool_name: str = ""          # goose 里的全名，如 steward__kb_search、shell
    extension: str = ""          # 哪个扩展的，如 steward、developer
    raw_input: Any = None
    status: str | None = None
    kind: str | None = None


@dataclass
class ToolCallUpdate(AcpEvent):
    """工具的后续：进度、边跑边出的输出、做完和结果。"""
    tool_call_id: str
    status: str | None = None                 # in_progress / completed / failed
    title: str | None = None
    text: str = ""                            # 给模型看的那段文字（做完时才有）
    raw_output: Any = None                    # 工具的 structuredContent（做完时才有）
    notification_type: str | None = None      # progress / live_output
    notification: dict[str, Any] = field(default_factory=dict)
    raw_input: Any = None

    @property
    def progress_message(self) -> str | None:
        if self.notification_type == "progress":
            msg = self.notification.get("message")
            return str(msg) if msg else None
        return None

    @property
    def live_output(self) -> str:
        if self.notification_type != "live_output":
            return ""
        return "".join(str(c.get("output", "")) for c in self.notification.get("chunks") or [])


@dataclass
class Usage(AcpEvent):
    used: int = 0
    size: int = 0


@dataclass
class SessionInfo(AcpEvent):
    """会话的标题变了、开始跑或跑完了。"""
    title: str | None = None
    run_id: str | None = None
    running: bool | None = None       # None = 这一条没说


@dataclass
class OtherUpdate(AcpEvent):
    """用不上的其它更新（可用命令清单之类）。"""
    kind: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class PermissionOption:
    option_id: str
    name: str
    kind: str        # allow_once / allow_always / reject_once / reject_always


@dataclass
class PermissionRequest(AcpEvent):
    """goose 停下来问：这个工具让不让用。要用 ``respond_permission(request_id, option_id)`` 回它。"""
    request_id: Any = None
    tool_call_id: str = ""
    title: str = ""
    tool_name: str = ""
    extension: str = ""
    raw_input: Any = None
    options: list[PermissionOption] = field(default_factory=list)


@dataclass
class PromptDone(AcpEvent):
    """这一轮问完了。``stop_reason``：end_turn / cancelled / max_tokens / refusal …"""
    stop_reason: str = "end_turn"
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class NewSession:
    session_id: str
    raw: dict[str, Any]

    @property
    def extension_results(self) -> list[Any]:
        return list(((self.raw.get("_meta") or {}).get("extensionResults")) or [])

    @property
    def config_options(self) -> list[dict[str, Any]]:
        """这个会话能调的几样（provider、mode、model、thinking_effort……），每样有现在的值和能选的值。"""
        return [o for o in self.raw.get("configOptions") or [] if isinstance(o, dict)]


THINKING_OPTION = "thinking_effort"           # goose 里「思考强度」这一项的编号（category = thought_level）


def option_values(options: list[dict[str, Any]], option_id: str) -> tuple[str | None, list[str]]:
    """会话的某一项设置：（现在的值, 能选的值）。没有这一项返回 (None, [])。"""
    for o in options or []:
        if isinstance(o, dict) and o.get("id") == option_id:
            values = [str(v.get("value")) for v in o.get("options") or [] if isinstance(v, dict) and v.get("value") is not None]
            cur = o.get("currentValue")
            return (str(cur) if cur is not None else None), values
    return None, []


# ── 把线上的一条认成事件 ────────────────────────────────────

def _content_text(content: Any) -> str:
    """ACP 的内容块 → 文字。认 {type:text,text}、[{type:content,content:{…}}] 两种。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text") or "")
        if "content" in content:
            return _content_text(content["content"])
        return ""
    if isinstance(content, list):
        return "\n".join(t for t in (_content_text(c) for c in content) if t)
    return ""


def _goose_meta(update: dict[str, Any]) -> dict[str, Any]:
    meta = update.get("_meta") or {}
    goose = meta.get("goose") if isinstance(meta, dict) else None
    return goose if isinstance(goose, dict) else {}


def _tool_identity(obj: dict[str, Any]) -> tuple[str, str]:
    tc = _goose_meta(obj).get("toolCall") or {}
    return str(tc.get("toolName") or ""), str(tc.get("extensionName") or "")


def parse_update(session_id: str, update: dict[str, Any]) -> AcpEvent:
    """``session/update`` 里的 update → 事件。"""
    kind = str(update.get("sessionUpdate") or "")
    mid = update.get("messageId")
    if kind == "agent_message_chunk":
        return MessageChunk(session_id, _content_text(update.get("content")), mid)
    if kind == "agent_thought_chunk":
        return ThoughtChunk(session_id, _content_text(update.get("content")), mid)
    if kind == "user_message_chunk":
        return UserChunk(session_id, _content_text(update.get("content")), mid)
    if kind == "tool_call":
        name, ext = _tool_identity(update)
        return ToolCall(session_id, str(update.get("toolCallId") or ""), str(update.get("title") or ""),
                        name, ext, update.get("rawInput"), update.get("status"), update.get("kind"))
    if kind == "tool_call_update":
        note = (update.get("_meta") or {}).get("toolNotification") or {}
        return ToolCallUpdate(
            session_id, str(update.get("toolCallId") or ""), update.get("status"), update.get("title"),
            _content_text(update.get("content")), update.get("rawOutput"),
            note.get("type"), dict(note.get("params") or {}), update.get("rawInput"))
    if kind == "usage_update":
        return Usage(session_id, int(update.get("used") or 0), int(update.get("size") or 0))
    if kind == "session_info_update":
        goose = _goose_meta(update)
        running = None
        run_id = None
        if "activeRunId" in goose:
            run_id = goose.get("activeRunId")
            running = run_id is not None
        return SessionInfo(session_id, update.get("title"), run_id, running)
    return OtherUpdate(session_id, kind, update)


def parse_permission(request_id: Any, params: dict[str, Any]) -> PermissionRequest:
    tc = params.get("toolCall") or {}
    name, ext = _tool_identity(tc)
    return PermissionRequest(
        str(params.get("sessionId") or ""), request_id, str(tc.get("toolCallId") or ""), str(tc.get("title") or ""),
        name, ext, tc.get("rawInput"),
        [PermissionOption(str(o.get("optionId") or ""), str(o.get("name") or ""), str(o.get("kind") or ""))
         for o in params.get("options") or []])


def parse_frame(msg: dict[str, Any]) -> AcpEvent | None:
    """线上的一条（goose 发来的）→ 事件；不是事件（是我们请求的回信）返回 None。"""
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "session/update":
        return parse_update(str(params.get("sessionId") or ""), params.get("update") or {})
    if method == "session/request_permission":
        return parse_permission(msg.get("id"), params)
    return None


def events_from_frames(frames: list[dict[str, Any]], prompt_id: Any = None) -> list[AcpEvent]:
    """把录下来的一串（``{"dir": "in"|"out", ...}``）还原成事件，测试用。
    提问的回信（带 stopReason 的那条）变成 PromptDone。"""
    out: list[AcpEvent] = []
    session_id = ""
    for f in frames:
        if f.get("dir") == "out":
            if f.get("method") == "session/prompt":
                session_id = str((f.get("params") or {}).get("sessionId") or session_id)
                if prompt_id is None:
                    prompt_id = f.get("id")
            continue
        ev = parse_frame(f)
        if ev is not None:
            session_id = ev.session_id or session_id
            out.append(ev)
        elif "result" in f and isinstance(f["result"], dict) and "stopReason" in f["result"] \
                and (prompt_id is None or f.get("id") == prompt_id):
            out.append(PromptDone(session_id, str(f["result"]["stopReason"]), dict(f["result"].get("usage") or {})))
    return out


# ── 连接 ────────────────────────────────────────────────

_CLOSED = object()


class AcpClient:
    def __init__(self, url: str, *, client_name: str = "rtqen-steward", client_version: str = "0.1.0",
                 on_frame: Callable[[str, dict[str, Any]], None] | None = None,
                 request_timeout: float = 60.0, transport: Any = None,
                 on_event: Callable[[AcpEvent], None] | None = None, backlog_limit: int | None = None) -> None:
        """``transport``：现成的连接（能 ``send``、能 ``async for`` 收、能 ``close``），给了就不自己按地址去连。
        ``on_event``：goose 发来的每个事件都叫一声，不管有没有人在听那个会话。
        ``backlog_limit``：收了还没人取走的最多攒多少字节，满了先不读；不给就不限。"""
        self.transport = transport
        self.on_event = on_event
        self.backlog_limit = backlog_limit
        self._backlog = 0
        self._room = asyncio.Event()
        self.url = url
        self.client_name = client_name
        self.client_version = client_version
        self.on_frame = on_frame                  # 每条来回都叫一声（"out"/"in", 内容），录线上样子用
        self.request_timeout = request_timeout
        self.agent_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self._ws: Any = None
        self._reader: asyncio.Task | None = None
        self._next_id = 1
        self._waiting: dict[int, tuple[asyncio.Future, str]] = {}
        self._queues: dict[str, asyncio.Queue] = {}
        self._closed = False
        self._send_lock = asyncio.Lock()
        # 每个会话能调的几样设置（session/new、session/load 的回信里给的，goose 改了会再发一条更新）
        self.session_options: dict[str, list[dict[str, Any]]] = {}

    # 基本的来回 ---------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._closed

    async def connect(self) -> dict[str, Any]:
        try:
            self._ws = self.transport or await websockets.connect(self.url, max_size=None, ping_interval=20,
                                                                  ping_timeout=60, open_timeout=15)
        except InvalidStatus as e:
            raise AcpClosed(f"goose 拒绝了连接（{e.response.status_code}）") from e
        except (OSError, asyncio.TimeoutError) as e:
            raise AcpClosed(f"连不上 goose：{e}") from e
        self._closed = False
        self._reader = asyncio.create_task(self._read_loop(), name="acp-reader")
        init = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientInfo": {"name": self.client_name, "version": self.client_version},
            "clientCapabilities": {},
        })
        self.agent_info = dict(init.get("agentInfo") or {})
        self.capabilities = dict(init.get("agentCapabilities") or {})
        return init

    async def close(self) -> None:
        self._closed = True
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001 关的时候出什么错都无所谓
                pass
        if self._reader is not None and self._reader is not asyncio.current_task():
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._fail_all()

    async def _send(self, obj: dict[str, Any]) -> None:
        if self._ws is None or self._closed:
            raise AcpClosed("和 goose 的连接已经断了")
        if self.on_frame:
            self.on_frame("out", obj)
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps(obj, ensure_ascii=False))
        except ConnectionClosed as e:
            raise AcpClosed("和 goose 的连接断了") from e

    def _start_request(self, method: str, params: dict[str, Any]) -> tuple[int, asyncio.Future]:
        rid = self._next_id
        self._next_id += 1
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiting[rid] = (fut, method)
        return rid, fut

    async def request(self, method: str, params: dict[str, Any], timeout: float | None = -1) -> dict[str, Any]:
        """发一个请求等回信。``timeout=None`` 一直等；不给就用默认的。"""
        rid, fut = self._start_request(method, params)
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            limit = self.request_timeout if timeout == -1 else timeout
            return await (asyncio.wait_for(fut, limit) if limit else fut)
        except asyncio.TimeoutError:
            raise AcpError(-32000, "goose 没有及时回应", method=method) from None
        finally:
            self._waiting.pop(rid, None)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _read_loop(self) -> None:
        ws = self._ws
        try:
            async for data in ws:
                try:
                    msg = json.loads(data)
                except (ValueError, TypeError):
                    continue
                if self.on_frame:
                    self.on_frame("in", msg)
                await self._dispatch(msg, len(data))
                while self.backlog_limit is not None and self._backlog > self.backlog_limit:
                    self._room.clear()
                    await self._room.wait()
        except ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("读 goose 的消息时出错")
        finally:
            self._closed = True
            self._fail_all()

    def _taken(self, ev: Any) -> None:
        """一个事件从队列里取走了。"""
        self._backlog -= getattr(ev, "wire_size", 0)
        self._room.set()

    async def _dispatch(self, msg: dict[str, Any], size: int = 0) -> None:
        method = msg.get("method")
        if method is None and "id" in msg:                       # 我们请求的回信
            waiter = self._waiting.get(msg["id"])
            if waiter is None:
                return
            fut, name = waiter
            if fut.done():
                return
            if msg.get("error"):
                err = msg["error"]
                fut.set_exception(AcpError(int(err.get("code") or 0), str(err.get("message") or "出错了"),
                                           err.get("data"), name))
            else:
                fut.set_result(msg.get("result") or {})
            return
        ev = parse_frame(msg)
        if ev is not None:
            if isinstance(ev, OtherUpdate) and ev.kind == "config_option_update":
                self._note_options(ev.session_id, ev.raw)
            if self.on_event is not None:
                self.on_event(ev)
            q = self._queues.get(ev.session_id)
            if q is not None:
                ev.wire_size = size               # type: ignore[attr-defined]
                self._backlog += size
                q.put_nowait(ev)
            elif isinstance(ev, PermissionRequest):
                # 没人在听这个会话：不回的话 goose 会一直等，直接当取消
                await self.respond_permission(ev.request_id, None)
            return
        if "id" in msg:                                          # goose 反过来问我们别的：不支持
            try:
                await self._send({"jsonrpc": "2.0", "id": msg["id"],
                                  "error": {"code": -32601, "message": "not supported"}})
            except AcpClosed:
                pass

    def _fail_all(self) -> None:
        for fut, _ in list(self._waiting.values()):
            if not fut.done():
                fut.set_exception(AcpClosed("和 goose 的连接断了"))
        for q in list(self._queues.values()):
            q.put_nowait(_CLOSED)

    # 会话 ---------------------------------------------------------------

    async def new_session(self, cwd: str, enabled_extensions: list[dict[str, Any]] | None = None,
                          mcp_servers: list[dict[str, Any]] | None = None, *, hidden: bool = False) -> NewSession:
        """新建会话。``hidden=True``：后台自己用的临时会话，goose 记成 hidden，不出现在它的会话清单里（1.64.0 实测）。

        ``enabled_extensions`` 点名这个会话只开哪几样工具（没点名的一样不带）::

            [{"type": "platform", "name": "developer", "available_tools": ["shell", "write"]},
             {"type": "mcp", "server": {"type": "http", "name": "steward", "url": "...",
                                        "headers": [{"name": "Authorization", "value": "Bearer …"}]}}]
        """
        params: dict[str, Any] = {"cwd": cwd, "mcpServers": list(mcp_servers or [])}
        meta: dict[str, Any] = {}
        if enabled_extensions is not None:
            meta["enabledExtensions"] = enabled_extensions
        if hidden:
            meta["hidden"] = True
        if meta:
            params["_meta"] = meta
        result = await self.request("session/new", params)
        created = NewSession(str(result.get("sessionId") or ""), result)
        self._note_options(created.session_id, result)
        return created

    def _note_options(self, session_id: str, result: dict[str, Any]) -> None:
        options = result.get("configOptions") if isinstance(result, dict) else None
        if session_id and isinstance(options, list):
            self.session_options[session_id] = [o for o in options if isinstance(o, dict)]

    async def reopen_session(self, session_id: str, cwd: str, mcp_servers: list[dict[str, Any]],
                             timeout: float | None = 120.0) -> None:
        """重开一个老会话，goose 重发的历史不要（没人听的事件直接丢）。找不到抛 AcpError（.not_found）。"""
        result = await self.request("session/load", {"sessionId": session_id, "cwd": cwd, "mcpServers": mcp_servers},
                                    timeout=timeout)
        self._note_options(session_id, result)

    async def set_config_option(self, session_id: str, option_id: str, value: str) -> list[dict[str, Any]]:
        """改会话的一项设置（如思考强度 thinking_effort）。返回改完以后的全部设置。goose 不认这个值会抛 AcpError。"""
        result = await self.request("session/set_config_option",
                                    {"sessionId": session_id, "configId": option_id, "value": value})
        self._note_options(session_id, result)
        return self.session_options.get(session_id, [])

    async def load_session(self, session_id: str, cwd: str,
                           mcp_servers: list[dict[str, Any]] | None = None,
                           timeout: float | None = 120.0) -> list[AcpEvent]:
        """重开一个老会话。goose 会把历史从头发一遍，这里收齐了一起返回。找不到抛 AcpError（.not_found）。"""
        q = self._subscribe(session_id)
        try:
            result = await self.request("session/load", {"sessionId": session_id, "cwd": cwd,
                                                        "mcpServers": list(mcp_servers or [])}, timeout=timeout)
            self._note_options(session_id, result)
            await asyncio.sleep(0)       # 回信之前发的历史都已经在队列里了
            events: list[AcpEvent] = []
            while not q.empty():
                ev = q.get_nowait()
                self._taken(ev)
                if ev is not _CLOSED:
                    events.append(ev)
            return events
        finally:
            self._unsubscribe(session_id, q)

    def _subscribe(self, session_id: str) -> asyncio.Queue:
        if session_id in self._queues:
            raise AcpError(-32000, "这个会话正在忙（上一轮还没结束）", method="session/prompt")
        q: asyncio.Queue = asyncio.Queue()
        self._queues[session_id] = q
        return q

    def _unsubscribe(self, session_id: str, q: asyncio.Queue) -> None:
        if self._queues.get(session_id) is q:
            del self._queues[session_id]
        while not q.empty():                      # 没人要了的
            self._taken(q.get_nowait())

    def busy(self, session_id: str) -> bool:
        return session_id in self._queues

    async def prompt(self, session_id: str, prompt: str | list[dict[str, Any]]) -> AsyncIterator[AcpEvent]:
        """问一句。一边收一边给出事件，最后一条一定是 PromptDone（喊停的 stop_reason 是 cancelled）。
        goose 报错抛 AcpError，连接断了抛 AcpClosed。"""
        blocks = [{"type": "text", "text": prompt}] if isinstance(prompt, str) else prompt
        q = self._subscribe(session_id)
        rid, fut = self._start_request("session/prompt", {})
        getter: asyncio.Future | None = None
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": "session/prompt",
                              "params": {"sessionId": session_id, "prompt": blocks}})
            while True:
                getter = asyncio.ensure_future(q.get())
                done, _ = await asyncio.wait({getter, fut}, return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    ev = getter.result()
                    self._taken(ev)
                    if ev is _CLOSED:
                        raise AcpClosed("和 goose 的连接断了")
                    yield ev
                    continue
                getter.cancel()
                # 回信到了：它之前发的事件先交完
                while not q.empty():
                    ev = q.get_nowait()
                    self._taken(ev)
                    if ev is not _CLOSED:
                        yield ev
                result = fut.result()        # 出错在这里抛
                yield PromptDone(session_id, str(result.get("stopReason") or "end_turn"),
                                 dict(result.get("usage") or {}))
                return
        finally:
            self._waiting.pop(rid, None)
            if getter is not None and not getter.done():
                getter.cancel()
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled():
                fut.exception()              # 断线时两头都会报，这里取走，免得日志里再冒一条「没人管的错」
            self._unsubscribe(session_id, q)

    async def cancel(self, session_id: str) -> None:
        """喊停正在跑的这一轮（那一轮的 prompt 会以 cancelled 结束）。"""
        await self.notify("session/cancel", {"sessionId": session_id})

    async def respond_permission(self, request_id: Any, option_id: str | None) -> None:
        """回答「让不让用这个工具」。``option_id=None`` 表示不答了（取消）。"""
        outcome = {"outcome": "selected", "optionId": option_id} if option_id else {"outcome": "cancelled"}
        await self._send({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": outcome}})
