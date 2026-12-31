"""同事电脑连来的那根线（WebSocket）。格式、开头的先后、断开的代号都照 docs/本机助手接口.md 第 2 节。

一根线 = 那台电脑上 goose 的一次运行。线断了这里什么都不留；重新连上是新的一根、新的 goose。

- ``LocalLink``：一根线。``run()`` 从接受之后一直跑到断开；``end(代号, 话)`` 随时让它断。
- ``LocalGoose``：线那头的 goose，用法和服务器上的 ``GooseInstance`` 一样（``acp()``、``using()``、``opened``……）。
- ``links``：现在连着的线。一个人一根，一台电脑也只有一根。

都在事件循环里用，不跨线程。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import secrets
import time
import unicodedata
import uuid
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import WebSocket
from sqlalchemy import select

from app.core.audit import write_audit
from app.core.db import session_scope
from app.core.deps import CurrentUser, build_current_user
from app.core.errors import ApiError
from app.core.security import TokenError, decode_jwt
from app.goose.acp import AcpClient, AcpClosed, AcpError, AcpEvent
from app.goose.model import ModelConfig, env_model, read_model
from app.goose.runner import GooseInstance
from app.goose.settings import goose_settings
from app.goose.workdir import WorkdirError
from app.modules.local_goose.files import LinkWorkdir
from app.modules.local_goose.gate import Book

log = logging.getLogger("rtqen.local_goose")

API = 1
GOOSE_VERSION = "1.64.0"
PLATFORMS = ("win32-x64", "darwin-arm64", "darwin-x64")

MAX_FRAME = 1024 * 1024
MAX_MESSAGE = 16 * 1024 * 1024
CHUNK = 131_072
MAX_QUEUED = 32 * 1024 * 1024

HELLO_SECONDS = 10.0
READY_SECONDS = 120.0
FOLDER_SECONDS = 10.0
FILES_SECONDS = 30.0
PING_SECONDS = 20.0
SILENCE_SECONDS = 60.0
SEND_SECONDS = 60.0
CHECK_SECONDS = 30.0            # 没在答题时隔多久核对一次登录
CHECK_BUSY_SECONDS = 5.0        # 正在答时勤一点：被顶下线的要马上停
SETTLE_SECONDS = 10.0
RESTART_SECONDS = 30.0
MODEL_GRACE_SECONDS = 60.0

MSG_LOGIN = "登录已经失效，请重新登录。"
MSG_NOT_ALLOWED = "你的账号不能用本机助手。"
MSG_DEVICE = "这台电脑的钥匙和登录的客户端对不上，请退出 RTQEN 重新登录。"
MSG_VERSION = "RTQEN 的版本和公司服务器不一致，请更新 RTQEN。"
MSG_REPLACED = "本机助手在别处连上了，这里已断开。"
MSG_RESTART = "公司换了对话模型，本机助手要重新连一下。"
MSG_UNSETTLED = "本机助手上一次的事没能停下来，要重新连一下。"
MSG_PROTOCOL = "本机助手发来的内容格式不对，已断开。"
MSG_UNASKED = "发现有命令或文件改动没有经过你同意就做了，本机助手已经停用。请联系管理员。"
MSG_BYE = "公司服务器正在重启，稍后会自动连上。"


class LinkGone(AcpClosed):
    """线断了，或者现在没有连着。"""


class FolderProblem(Exception):
    """那台电脑说工作文件夹不能用。``code``：FOLDER_REQUIRED / FOLDER_GONE。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Refused(Exception):
    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def _plain(text: Any, limit: int) -> str:
    """电脑名：去掉控制字符和看不见的字符，截短。"""
    s = "".join(c for c in str(text or "") if unicodedata.category(c)[0] != "C")
    return " ".join(s.split())[:limit]


class LocalGoose(GooseInstance):
    """同事电脑上的那份 goose。"""

    def __init__(self, link: "LocalLink", mcp_url: str) -> None:
        super().__init__(user_key=str(link.user_id), ws_url="", http_url="", root_dir=Path("."), work_dir=Path("."),
                         model=ModelConfig("openai", "", link.model.name))
        self.link = link
        self.mcp_url = mcp_url
        self.last_used = float("-inf")               # 还没答过题
        self.book = Book()

    @property
    def alive(self) -> bool:
        return self.link.up

    @property
    def answering(self) -> bool:
        """正在答（含等确认），或者刚答完不久。只有这时候许它用公司的模型。"""
        return self.active > 0 or time.monotonic() - self.last_used < MODEL_GRACE_SECONDS

    def session_dir(self, name: str) -> Path:
        raise WorkdirError("本机助手的文件夹在同事的电脑上，后端这边没有")

    def workdir(self, name: str) -> LinkWorkdir:  # noqa: ARG002
        return LinkWorkdir()

    async def acp(self) -> AcpClient:
        if not self.link.up or self.link.acp is None:
            raise LinkGone("和同事的电脑断开了")
        return self.link.acp

    def on_event(self, ev: AcpEvent) -> None:
        call = self.book.note(ev)
        if call is not None:
            log.error("本机助手没问过就做了：%s %s（%s）", call.tool_name, call.tool_call_id, self.link.device_id)
            self.link.unasked = {"tool": call.tool_name, "input": json.dumps(call.raw_input, ensure_ascii=False)[:20_000]}
            self.link.end("UNASKED", MSG_UNASKED)

    async def reopen(self, gid: str, cwd: str, servers: list[dict[str, Any]]) -> None:
        """重开老会话。历史用我们自己存的，goose 重放的不收；它要是自己接着做没做完的事，``settle`` 去收住。"""
        acp = await self.acp()
        self.book.loading.add(gid)
        try:
            await acp.reopen_session(gid, cwd, servers)
        finally:
            self.book.loading.discard(gid)
            if not self.book.running.get(gid):       # 自己接着做起来了的先记着：没问过就跑要认得出来
                self.book.forget(gid)                # 没有的，重放的老调用不留：编号会和新的撞上

    async def settle(self, gid: str) -> None:
        """这个会话要是还在跑（重开以后自己接着做的），先让它停。停不下来就断开重来。"""
        if not self.book.running.get(gid):
            return
        acp = await self.acp()
        await acp.cancel(gid)                        # 这期间来问的没人听，AcpClient 自己回「取消」
        deadline = time.monotonic() + SETTLE_SECONDS
        while self.book.running.get(gid):
            if not self.link.up:
                raise LinkGone("和同事的电脑断开了")
            if time.monotonic() > deadline:
                self.link.end("RESTART", MSG_UNSETTLED)
                raise LinkGone(MSG_UNSETTLED)
            await asyncio.sleep(0.02)


class _Pipe:
    """给 AcpClient 用的一头：一条 ACP 消息进、一条出，拆和拼在 ``LocalLink`` 里。"""

    def __init__(self, link: "LocalLink") -> None:
        self.link = link
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=1)      # 满了就不再读那根线，让对方慢下来

    async def send(self, text: str) -> None:
        await self.link.send_acp(text)

    async def __aiter__(self) -> AsyncIterator[str]:
        while True:
            yield await self.queue.get()

    async def close(self) -> None:
        pass


class LocalLink:
    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.id = uuid.uuid4().hex
        self.token_hash = ""                         # 只存摘要；原文只在 welcome 里发一次
        self.me: CurrentUser | None = None
        self.user_id: uuid.UUID | None = None
        self.login_id: uuid.UUID | None = None
        self.expires = 0.0
        self.device_id = ""
        self.device_name = ""
        self.platform = ""
        self.client_version = ""
        self.model: ModelConfig = env_model()
        self.goose: LocalGoose | None = None
        self.acp: AcpClient | None = None
        self.up = False                              # 能用了
        self.code: str | None = None                 # 断开的代号；None 而且 over = 没有告别就断了
        self.message = ""
        self.unasked: dict[str, Any] | None = None
        self.model_calls = 0                         # 正在转的模型请求
        self._opened = False                         # 能用过
        self._extra: dict[str, Any] = {}
        self._say = True
        self._over = asyncio.Event()
        self._ctl: deque[str] = deque()
        self._out: deque[tuple[str, int]] = deque()
        self._out_bytes = 0
        self._wake = asyncio.Event()
        self._room = asyncio.Event()
        self._pipe: _Pipe | None = None
        self._parts: list[str] = []
        self._parts_bytes = 0
        self._hello: asyncio.Future = asyncio.get_running_loop().create_future()
        self._ready: asyncio.Future = asyncio.get_running_loop().create_future()
        self._replies: dict[str, asyncio.Queue] = {}  # 问出去的编号 → 回话
        self._files_lock = asyncio.Lock()

    # 断开 ---------------------------------------------------------------

    @property
    def over(self) -> bool:
        return self._over.is_set()

    def end(self, code: str | None, message: str = "", *, say: bool = True, **extra: Any) -> None:
        """让这根线断开（第一次叫的算数）。马上就不能用了；告别的话由 ``run`` 去说。"""
        if self.over:
            return
        self.code, self.message, self._say, self._extra = code, message, say and code is not None, extra
        self.up = False
        self._over.set()
        self._room.set()
        links.drop(self)
        for q in self._replies.values():
            q.put_nowait(None)

    async def run(self) -> None:
        """接受之后一直跑到断开。"""
        tasks = [asyncio.create_task(self._guard(fn()), name=f"link-{name}") for name, fn in
                 (("read", self._read), ("write", self._write), ("ping", self._ping), ("main", self._main))]
        try:
            await self._over.wait()
        finally:
            self.end(None)                           # 这个任务自己被取消时
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.acp is not None:
                await self.acp.close()               # 正在答的那几轮马上知道断了
            with contextlib.suppress(Exception):
                async with asyncio.timeout(3):
                    if self._say:
                        await self.ws.send_text(_dump({"ch": "ctl", "t": "bye", "code": self.code,
                                                       "message": self.message, **self._extra}))
                    await self.ws.close()
            for f in (self._hello, self._ready):
                f.cancel()
            await self._record_end()

    async def _guard(self, coro: Any) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except _Refused as e:
            self.end(e.code, e.message, **e.extra)
        except (AcpError, AcpClosed, asyncio.TimeoutError) as e:
            log.warning("本机助手的线断开：%s（%s）", e or type(e).__name__, self.device_id)
            self.end("PROTOCOL", "本机助手没有及时回应，已断开。")
        except Exception:  # noqa: BLE001
            log.exception("本机助手的线出错")
            self.end("BYE", "公司服务器这边出错了，稍后会自动再连。")

    async def _record_end(self) -> None:
        detail: dict[str, Any] = {"deviceId": self.device_id, "deviceName": self.device_name,
                                  "reason": self.code or "断线"}
        if self.unasked:
            detail["unasked"] = self.unasked
        if self.message:
            detail["message"] = self.message
        if self._opened and self.goose is not None:
            detail["seconds"] = int(time.monotonic() - self.goose.started_at)
        try:
            await asyncio.to_thread(write_audit, "local.link.close" if self._opened else "local.link.refused",
                                    "Success" if self._opened and not self.unasked else "Denied",
                                    user=self.me, user_id=self.user_id, detail=detail)
        except Exception:  # noqa: BLE001
            log.exception("本机助手断开的操作记录没写进去")

    # 从头走到尾 ------------------------------------------------------------

    async def _main(self) -> None:
        self._read_login()
        await self.verify()
        try:
            hello = await asyncio.wait_for(asyncio.shield(self._hello), HELLO_SECONDS)
        except asyncio.TimeoutError:
            raise _Refused("PROTOCOL", MSG_PROTOCOL) from None
        self._take_hello(hello)
        await self.verify()                          # 这时候知道是哪台电脑了，连钥匙一起核
        self.model = await read_model() or env_model()
        links.claim(self)
        token = secrets.token_hex(32)
        self.token_hash = token_hash(token)
        self._send_ctl("welcome", linkId=self.id, linkToken=token,
                       model={"provider": "openai", "name": self.model.name,
                              "contextLimit": goose_settings.goose_context_limit})
        try:
            ready = await asyncio.wait_for(asyncio.shield(self._ready), READY_SECONDS)
        except asyncio.TimeoutError:
            raise _Refused("PROTOCOL", "你电脑上的助手程序一直没有起来。") from None
        if ready.get("t") == "failed":
            log.warning("同事电脑上的 goose 没起来（%s）：%s", self.device_id, _plain(ready.get("message"), 300))
            self.end(None, _plain(ready.get("message"), 300))
            return
        self.goose = LocalGoose(self, _mcp_url(ready.get("mcpUrl")))
        self._pipe = _Pipe(self)
        self.acp = AcpClient("", transport=self._pipe, on_event=self.goose.on_event, backlog_limit=MAX_QUEUED)
        await self.acp.connect()
        self.up = True
        self._opened = True
        self._send_ctl("up")
        await asyncio.to_thread(write_audit, "local.link.open", user=self.me, detail={
            "deviceId": self.device_id, "deviceName": self.device_name, "platform": self.platform,
            "clientVersion": self.client_version})
        while True:
            # 正在答的时候勤看一点
            for _ in range(max(1, round(CHECK_SECONDS / CHECK_BUSY_SECONDS))):
                await asyncio.sleep(CHECK_BUSY_SECONDS)
                if self.goose.active:
                    break
            try:
                await self.verify()
            except LinkGone:
                return
            except Exception:  # noqa: BLE001 数据库一时问不到：下次再核
                log.exception("核对本机助手的登录时出错")

    def _read_login(self) -> None:
        header = self.ws.headers.get("Authorization") or ""
        try:
            claims = decode_jwt(header[7:].strip() if header[:7].lower() == "bearer " else "")
            self.user_id, self.login_id = uuid.UUID(str(claims.get("sub"))), uuid.UUID(str(claims.get("sid")))
            self.expires = float(claims.get("exp") or 0)
        except (TokenError, ValueError, TypeError):
            raise _Refused("LOGIN", MSG_LOGIN) from None

    def _take_hello(self, h: dict[str, Any]) -> None:
        device = h.get("deviceId")
        if not isinstance(device, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", device):
            raise _Refused("PROTOCOL", MSG_PROTOCOL)
        self.device_id = device
        self.device_name = _plain(h.get("deviceName"), 60) or "这台电脑"
        self.client_version = _plain(h.get("clientVersion"), 40)
        if h.get("api") != API or isinstance(h.get("api"), bool):
            raise _Refused("VERSION", MSG_VERSION, need=str(API))
        if h.get("gooseVersion") != GOOSE_VERSION:
            raise _Refused("VERSION", MSG_VERSION, need=GOOSE_VERSION)
        if h.get("platform") not in PLATFORMS:
            raise _Refused("PROTOCOL", MSG_PROTOCOL)
        self.platform = h["platform"]

    # 还许不许用 -----------------------------------------------------------

    async def verify(self) -> None:
        """登录还是不是那一次、账号停没停、钥匙收没收。不行就断开并抛 ``LinkGone``。"""
        if self.over:
            raise LinkGone(self.message or "和同事的电脑断开了")
        bad = await asyncio.to_thread(self._check)
        if bad is not None:
            self.end(*bad)
            raise LinkGone(bad[1])

    def _check(self) -> tuple[str, str] | None:
        from app.modules.chat.service import can_chat

        if time.time() >= self.expires:
            return "LOGIN", MSG_LOGIN
        with session_scope() as db:
            try:
                me = build_current_user(db, self.user_id, session_id=self.login_id, check_session=True, ip=self.ip,
                                        terminal_id=self.ws.headers.get("X-Terminal-Id"))
            except ApiError as e:
                return "LOGIN", e.message
            self.me = me
            if me.is_customer or not can_chat(me):
                return "NOT_ALLOWED", MSG_NOT_ALLOWED
            if self.device_id and not self._key_ok(db):
                return "DEVICE", MSG_DEVICE
        return None

    @property
    def ip(self) -> str:
        return self.ws.client.host if self.ws.client else ""

    def _key_ok(self, db: Any) -> bool:
        """有远程钥匙的部署：来访地址是哪把钥匙的，那把钥匙就得是发给这台电脑的、没收回。只对设备，不对人。"""
        from app.modules.remote.models import RemoteKey
        from app.modules.remote.router import _header_disagrees
        from app.modules.remote.service import load_gate

        gate = load_gate(db)
        if not gate.nets:
            return True
        if not gate.from_tunnel(self.ip) or _header_disagrees(self.ws, self.ip):
            return False
        key = db.scalar(select(RemoteKey).where(RemoteKey.address == self.ip))
        return (key is not None and not key.is_door and key.user_id is not None and key.revoked_at is None
                and key.device_id == self.device_id)

    # 收 ----------------------------------------------------------------

    async def _read(self) -> None:
        while True:
            try:
                msg = await asyncio.wait_for(self.ws.receive(), SILENCE_SECONDS)
            except asyncio.TimeoutError:
                self.end(None, say=False)
                return
            if msg["type"] == "websocket.disconnect":
                self.end(None, say=False)
                return
            text = msg.get("text")
            if text is None or len(text.encode("utf-8", "replace")) > MAX_FRAME:
                raise _Refused("PROTOCOL", MSG_PROTOCOL)
            try:
                frame = json.loads(text)
            except (ValueError, RecursionError):
                raise _Refused("PROTOCOL", MSG_PROTOCOL) from None
            if not isinstance(frame, dict):
                raise _Refused("PROTOCOL", MSG_PROTOCOL)
            ch = frame.get("ch")
            if ch == "acp":
                await self._on_acp(frame)
            elif ch in ("ctl", "file"):
                self._on_note(ch, frame)
            else:
                raise _Refused("PROTOCOL", MSG_PROTOCOL)

    async def _on_acp(self, frame: dict[str, Any]) -> None:
        d = frame.get("d")
        if self._pipe is None or not isinstance(d, str) or len(d) > CHUNK:
            raise _Refused("PROTOCOL", MSG_PROTOCOL)
        self._parts.append(d)
        self._parts_bytes += len(d.encode("utf-8", "replace"))
        if self._parts_bytes > MAX_MESSAGE:
            raise _Refused("PROTOCOL", MSG_PROTOCOL)
        if frame.get("more") is True:
            return
        text, self._parts, self._parts_bytes = "".join(self._parts), [], 0
        await self._pipe.queue.put(text)

    def _on_note(self, ch: str, frame: dict[str, Any]) -> None:
        t = frame.get("t")
        if ch == "ctl":
            if t == "ping":
                return
            if t == "bye":
                self.end(_plain(frame.get("code"), 20) or "BYE", _plain(frame.get("message"), 300), say=False)
                return
            if t == "hello" and not self._hello.done():
                self._hello.set_result(frame)
                return
            if t in ("ready", "failed") and self.device_id and not self._ready.done():
                self._ready.set_result(frame)
                return
        reply = self._replies.get(str(frame.get("id")))
        if reply is not None and t in (("folder",) if ch == "ctl" else ("need", "done", "error")):
            reply.put_nowait(frame)
            return
        log.info("本机助手发来用不上的 %s %s，忽略", ch, _plain(t, 40))

    # 发 ----------------------------------------------------------------

    def _send_ctl(self, t: str, **fields: Any) -> None:
        self._ctl.append(_dump({"ch": "ctl", "t": t, **fields}))
        self._wake.set()

    async def _enqueue(self, frames: list[str]) -> None:
        """排进去等着发。排满了先等；一条消息的几段挨着放，中间不会夹别的消息。"""
        while self._out_bytes > MAX_QUEUED and not self.over:
            self._room.clear()
            await self._room.wait()
        if self.over:
            raise LinkGone(self.message or "和同事的电脑断开了")
        for f in frames:
            size = len(f.encode("utf-8", "replace"))
            self._out.append((f, size))
            self._out_bytes += size
        self._wake.set()

    async def send_acp(self, text: str) -> None:
        if len(text.encode("utf-8", "replace")) > MAX_MESSAGE:
            raise AcpError(-32000, "这一问的内容太大，送不到你的电脑上")
        parts = [text[i:i + CHUNK] for i in range(0, len(text), CHUNK)] or [""]
        await self._enqueue([_dump({"ch": "acp", "d": p, **({"more": True} if i < len(parts) - 1 else {})})
                             for i, p in enumerate(parts)])

    async def _write(self) -> None:
        while True:
            if self._ctl:
                frame, size = self._ctl.popleft(), 0
            elif self._out:
                frame, size = self._out.popleft()
            else:
                self._wake.clear()
                await self._wake.wait()
                continue
            try:
                await asyncio.wait_for(self.ws.send_text(frame), SEND_SECONDS)
            except Exception as e:  # noqa: BLE001 对方走了、一直不收：都当断了
                log.info("往同事的电脑发不出去：%s", type(e).__name__)
                self.end(None, say=False)
                return
            self._out_bytes -= size
            if self._out_bytes <= MAX_QUEUED:
                self._room.set()

    async def _ping(self) -> None:
        while True:
            await asyncio.sleep(PING_SECONDS)
            self._send_ctl("ping")

    # 问那台电脑 -----------------------------------------------------------

    @contextlib.contextmanager
    def _conversation(self):  # noqa: ANN202
        if self.over:
            raise LinkGone(self.message or "和同事的电脑断开了")
        key, q = uuid.uuid4().hex, asyncio.Queue()
        self._replies[key] = q

        async def reply() -> dict[str, Any]:
            got = await q.get()
            if got is None:
                raise LinkGone(self.message or "和同事的电脑断开了")
            return got

        try:
            yield key, reply
        finally:
            del self._replies[key]

    async def folder(self, path: str | None) -> str:
        """新对话（``None``）问现在用哪个文件夹；老对话问存着的那个还能不能用。不行抛 ``FolderProblem``。"""
        with self._conversation() as (key, reply):
            self._send_ctl("folder", id=key, path=path)
            got = await asyncio.wait_for(reply(), FOLDER_SECONDS)
        if got.get("ok") is not True:
            raise FolderProblem("FOLDER_GONE" if got.get("code") == "FOLDER_GONE" or path is not None else "FOLDER_REQUIRED")
        if path is not None:
            return path
        given = got.get("path")
        if not isinstance(given, str) or not 0 < len(given) <= 1024 or any(unicodedata.category(c) == "Cc" for c in given):
            raise FolderProblem("FOLDER_REQUIRED")
        return given

    async def put_files(self, files: dict[str, str]) -> None:
        """把规矩和技能放过去。这是全部该有的，那头多出来的会删掉。没放好抛 ``WorkdirError``。"""
        data = {p: t.encode("utf-8") for p, t in files.items()}
        async with self._files_lock:
            with self._conversation() as (key, reply):
                try:
                    async with asyncio.timeout(FILES_SECONDS):
                        await self._enqueue([_dump({"ch": "file", "t": "sync", "id": key, "files": [
                            {"path": p, "sha256": hashlib.sha256(b).hexdigest(), "size": len(b)} for p, b in data.items()]})])
                        got = await reply()
                        if got.get("t") == "need":
                            want = got.get("paths")
                            if not isinstance(want, list) or any(not isinstance(p, str) or p not in files for p in want):
                                raise WorkdirError("同事的电脑要了清单以外的文件")
                            for p in dict.fromkeys(want):
                                frame = _dump({"ch": "file", "t": "put", "id": key, "path": p, "text": files[p]})
                                if len(frame.encode("utf-8")) > MAX_FRAME:
                                    raise WorkdirError(f"{p} 太大，送不过去")
                                await self._enqueue([frame])
                            got = await reply()
                        if got.get("t") != "done":
                            raise WorkdirError(f"同事的电脑没放好规矩和技能：{_plain(got.get('message'), 300)}")
                except TimeoutError:
                    raise WorkdirError("往同事的电脑放规矩和技能，等太久了") from None


def _dump(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _mcp_url(url: Any) -> str:
    try:
        u = urlsplit(url if isinstance(url, str) else "")
        ok = url.startswith("http://127.0.0.1:") and u.hostname == "127.0.0.1" and bool(u.port) and len(url) <= 300 \
            and not u.username and url.isascii() and url.isprintable()
    except (ValueError, AttributeError):
        ok = False
    if not ok:
        raise _Refused("PROTOCOL", MSG_PROTOCOL)
    return url


class Links:
    """现在连着的线。"""

    def __init__(self) -> None:
        self._all: list[LocalLink] = []                 # 登记过的（核过登录和电脑的），最多几十根
        self._restarting: dict[uuid.UUID, float] = {}   # 刚叫它重连的人 → 等到什么时候

    def claim(self, link: LocalLink) -> None:
        """占上：同一个人的、同一台电脑的旧线都断开。"""
        for old in list(self._all):
            if old.user_id == link.user_id or old.device_id == link.device_id:
                old.end("REPLACED", MSG_REPLACED)
        self._all.append(link)

    def drop(self, link: LocalLink) -> None:
        if link in self._all:
            self._all.remove(link)

    def of_user(self, user_id: uuid.UUID) -> LocalLink | None:
        """这个人现在能用的线。"""
        return next((x for x in self._all if x.user_id == user_id and x.up), None)

    def by_token(self, token: str | None) -> LocalLink | None:
        want = token_hash(token or "")
        return next((x for x in self._all if x.token_hash and secrets.compare_digest(x.token_hash, want)), None)

    async def goose_for_turn(self, user_id: uuid.UUID, device_id: str) -> LocalGoose:
        """这一问要用的那份 goose。登录重新核一遍；配置的模型换了就让它先重连。没有连着抛 ``LinkGone``。"""
        link = self.of_user(user_id) or await self._wait(user_id)
        if link is None or link.device_id != device_id or link.goose is None:
            raise LinkGone("这个人的电脑没有连着")
        await link.verify()
        model = await read_model()
        # 别的对话正在这根线上答就先不换（模型口会把名字改成现在的，照样能答）
        if model is not None and model.name != link.model.name and link.goose.active == 0:
            self._restarting[user_id] = time.monotonic() + RESTART_SECONDS
            link.end("RESTART", MSG_RESTART)
            link = await self._wait(user_id)
            if link is None or link.device_id != device_id or link.goose is None:
                raise LinkGone("换了模型以后，这个人的电脑没有连回来")
        return link.goose

    async def _wait(self, user_id: uuid.UUID) -> LocalLink | None:
        while time.monotonic() < self._restarting.get(user_id, 0.0):
            link = self.of_user(user_id)
            if link is not None:
                self._restarting.pop(user_id, None)
                return link
            await asyncio.sleep(0.05)
        self._restarting.pop(user_id, None)
        return None

    def end_all(self) -> None:
        for link in list(self._all):
            link.end("BYE", MSG_BYE)


links = Links()
