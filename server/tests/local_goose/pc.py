"""替身客户端：用 Python 照 docs/本机助手接口.md 说那根线的话，起真的 goose。只给测试用。

``Pc(...)`` 是一台电脑；``pc.connect()`` 连一次（起一份新的 goose），等到能用或者被拒。
``pc.drop()`` 不打招呼就断；``pc.quit()`` 正常关。断了以后照约定把 goose 和它起的命令都关掉。
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import signal
import threading
from pathlib import Path
from typing import Any

import httpx
import websockets

from app.goose.runner import block_model_catalog
from app.goose.settings import resolve_goose_bin
from tests.goose.harness import free_port

CHUNK = 131072


class Pc:
    def __init__(self, base: str, headers: dict[str, str], home: Path, *, device_id: str = "pc-1",
                 device_name: str = "小王的电脑", folder: str | None = None, goose: bool = True,
                 hello: dict[str, Any] | None = None, origin: str | None = "rtqen://client") -> None:
        self.base, self.headers, self.home = base, headers, home
        self.device_id, self.device_name = device_id, device_name
        self.folder = folder
        self.gone: set[str] = set()              # 说「不在了」的文件夹
        self.with_goose = goose                  # False：不起 goose，由 ``script`` 说 ACP
        self.hello, self.origin = hello or {}, origin
        self.file_answer: dict[str, Any] | None = None     # 放规矩和技能时硬回这个
        self.files: dict[str, str] = {}
        self.sent: list[dict[str, Any]] = []     # 收到的 ctl / file（后端发来的）
        self.bye: dict[str, Any] | None = None
        self.status: int | None = None
        self.token = ""
        self.mcp_url = ""
        self.up = threading.Event()
        self.over = threading.Event()
        self.runs = 0
        self.proc: asyncio.subprocess.Process | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws: Any = None
        self._thread: threading.Thread | None = None

    # 从测试里（别的线程）叫的 ------------------------------------------------

    def connect(self, wait: float = 40.0) -> "Pc":
        self.up, self.over = threading.Event(), threading.Event()
        self.bye, self.status = None, None
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()), daemon=True, name="stand-in-pc")
        self._thread.start()
        for _ in range(int(wait / 0.05)):
            if self.up.wait(0.05) or self.over.is_set():
                break
        return self

    def drop(self) -> None:
        """网断了：一句话不说。"""
        self._call(self._abort())

    def quit(self) -> None:
        self._call(self._leave())

    def send_raw(self, text: str | bytes) -> None:
        self._call(self._ws.send(text))

    def _call(self, coro: Any) -> None:
        if self._loop is None or self.over.is_set():
            coro.close()
            return
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(coro, self._loop).result(10)
        if coro.__name__ in ("_abort", "_leave"):
            assert self.over.wait(20)

    async def _abort(self) -> None:
        self._ws.transport.abort()

    async def _leave(self) -> None:
        await self._ws.send(json.dumps({"ch": "ctl", "t": "bye", "code": "BYE", "message": "关了"}))
        await self._ws.close()

    # 那根线 ---------------------------------------------------------------

    async def _run(self) -> None:
        self._loop = asyncio.get_running_loop()
        tasks: list[asyncio.Task] = []
        server = None
        try:
            try:
                self._ws = await websockets.connect(
                    self.base.replace("http", "ws", 1) + "/api/local-goose/link", origin=self.origin, max_size=None,
                    additional_headers=self.headers, proxy=None)
            except websockets.InvalidStatus as e:
                self.status = e.response.status_code
                return
            await self._send(ch="ctl", t="hello", **{"api": 1, "deviceId": self.device_id, "deviceName": self.device_name,
                                                     "platform": "darwin-arm64", "clientVersion": "test",
                                                     "gooseVersion": "1.64.0", **self.hello})
            goose = None
            parts: list[str] = []
            async for raw in self._ws:
                f = json.loads(raw)
                if f["ch"] == "acp":
                    assert len(raw.encode()) <= 1024 * 1024
                    parts.append(f["d"])
                    if not f.get("more"):
                        whole, parts = "".join(parts), []
                        await (goose.send(whole) if goose is not None else self.script(json.loads(whole)))
                    continue
                self.sent.append(f)
                if f["t"] == "welcome":
                    self.token = f["linkToken"]
                    if self.with_goose:
                        server, goose = await self._start_goose(f["model"])
                        tasks.append(asyncio.create_task(self._from_goose(goose)))
                    await self._send(ch="ctl", t="ready", mcpUrl=self.mcp_url or "http://127.0.0.1:9/x/mcp")
                elif f["t"] == "up":
                    self.up.set()
                elif f["t"] == "bye":
                    self.bye = f
                elif f["t"] == "folder":
                    path = f["path"] if f["path"] is not None else self.folder
                    ok = path is not None and path not in self.gone
                    await self._send(ch="ctl", t="folder", id=f["id"], ok=ok, **(
                        {"path": path} if ok else {"code": "FOLDER_GONE" if path else "FOLDER_REQUIRED"}))
                elif f["ch"] == "file":
                    await self._on_file(f)
        except websockets.ConnectionClosed:
            pass
        finally:
            for t in tasks:
                t.cancel()
            await self._stop_goose()
            if server is not None:
                server.should_exit = True
                await asyncio.sleep(0.15)
            self.over.set()

    async def script(self, msg: dict[str, Any]) -> None:
        """不起 goose 时怎么回 ACP：只回握手。"""
        if msg.get("method") == "initialize":
            await self.say({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1, "agentCapabilities": {}}})

    async def say(self, msg: dict[str, Any]) -> None:
        await self._send(ch="acp", d=json.dumps(msg, ensure_ascii=False))

    async def _send(self, **frame: Any) -> None:
        await self._ws.send(json.dumps(frame, ensure_ascii=False))

    async def _from_goose(self, goose: Any) -> None:
        with contextlib.suppress(websockets.ConnectionClosed):
            async for raw in goose:
                for i in range(0, len(raw), CHUNK):
                    more = {"more": True} if i + CHUNK < len(raw) else {}
                    await self._send(ch="acp", d=raw[i:i + CHUNK], **more)

    async def _on_file(self, f: dict[str, Any]) -> None:
        if self.file_answer is not None:
            await self._send(ch="file", id=f["id"], **self.file_answer)
            return
        if f["t"] == "sync":
            self._want = {x["path"]: x["sha256"] for x in f["files"]}
            for name in [n for n in self.files if n not in self._want]:
                del self.files[name]
            need = [n for n, h in self._want.items()
                    if n not in self.files or hashlib.sha256(self.files[n].encode()).hexdigest() != h]
            await self._send(ch="file", t="need", id=f["id"], paths=need)
            self._left = set(need)
        elif f["t"] == "put":
            assert hashlib.sha256(f["text"].encode()).hexdigest() == self._want[f["path"]]
            self.files[f["path"]] = f["text"]
            self._left.discard(f["path"])
        if not self._left:
            if self.with_goose:
                self._write_files()
            await self._send(ch="file", t="done", id=f["id"])

    def _write_files(self) -> None:
        config = self.home / "root" / "config"
        shutil.rmtree(config / "skills", ignore_errors=True)
        for name, text in self.files.items():
            path = config / (self.rules_name if name == "rules.md" else name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    # goose 和转发口 ----------------------------------------------------------

    async def _start_goose(self, model: dict[str, Any]) -> tuple[Any, Any]:
        import uvicorn

        self.runs += 1
        self.files = {}
        root, work = self.home / "root", self.home / "work"
        shutil.rmtree(root / "config", ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        root.mkdir(parents=True, exist_ok=True)
        block_model_catalog(root)
        path, local, key = secrets.token_hex(16), secrets.token_hex(16), secrets.token_hex(16)
        forward_port, port = free_port(), free_port()
        self.mcp_url = f"http://127.0.0.1:{forward_port}/{path}/mcp"
        server = uvicorn.Server(uvicorn.Config(self._forwarder(path), host="127.0.0.1", port=forward_port,
                                               log_level="error", lifespan="off"))
        server.install_signal_handlers = lambda: None
        asyncio.create_task(server.serve())
        self.rules_name = f"rtqen-{secrets.token_hex(8)}.md"
        env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ}
        env |= {"GOOSE_PATH_ROOT": str(root), "GOOSE_SERVER__SECRET_KEY": key, "GOOSE_DISABLE_KEYRING": "1",
                "GOOSE_MODE": "approve", "GOOSE_PROVIDER": model["provider"], "GOOSE_MODEL": model["name"],
                "GOOSE_CONTEXT_LIMIT": str(model["contextLimit"]), "CONTEXT_FILE_NAMES": json.dumps([self.rules_name]),
                "OPENAI_HOST": f"http://127.0.0.1:{forward_port}",
                "OPENAI_BASE_PATH": f"{path}/model/v1/chat/completions", "OPENAI_API_KEY": local, "NO_PROXY": "127.0.0.1"}
        goose = resolve_goose_bin()
        assert goose
        log = open(self.home / "goose.log", "ab")  # noqa: SIM115
        self.proc = await asyncio.create_subprocess_exec(
            goose, "serve", "--host", "127.0.0.1", "--port", str(port), env=env, cwd=str(work), start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log)
        log.close()
        for _ in range(300):
            try:
                ws = await websockets.connect(f"ws://127.0.0.1:{port}/acp?token={key}", max_size=None, proxy=None)
                return server, ws
            except (OSError, websockets.InvalidStatus):
                await asyncio.sleep(0.1)
        raise RuntimeError("goose 没起来")

    async def _stop_goose(self) -> None:
        """连 goose 起的命令一起关（命令在自己的进程组里）。只关自己起的那一份和它的后代。"""
        if self.proc is None or self.proc.returncode is not None:
            return
        ps = await asyncio.create_subprocess_exec("ps", "-axo", "pid=,ppid=", stdout=asyncio.subprocess.PIPE)
        out, _ = await ps.communicate()
        pairs = [tuple(map(int, line.split())) for line in out.decode().splitlines()]
        family, grew = {self.proc.pid}, True
        while grew:
            more = {p for p, parent in pairs if parent in family} - family
            grew = bool(more)
            family |= more
        for pid in family:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        await self.proc.wait()

    def _forwarder(self, path: str) -> Any:
        """转发口：只有工具和模型两条，出去时加上线的令牌。"""
        async def app(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http":
                return
            got = {k.decode(): v.decode() for k, v in scope["headers"]}
            to = {f"/{path}/mcp": "mcp", f"/{path}/model/v1/chat/completions": "model/v1/chat/completions"}.get(scope["path"])
            body = b""
            while True:
                m = await receive()
                body += m.get("body", b"")
                if not m.get("more_body"):
                    break
            if to is None:
                await send({"type": "http.response.start", "status": 404, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
            headers = {k: v for k, v in got.items() if k not in ("host", "content-length", "connection", "x-rtqen-link")
                       and not (k == "authorization" and to != "mcp")}
            headers["X-Rtqen-Link"] = self.token
            try:
                async with httpx.AsyncClient(timeout=None, trust_env=False) as c, c.stream(
                        scope["method"], f"{self.base}/api/local-goose/{to}", headers=headers, content=body) as r:
                    await send({"type": "http.response.start", "status": r.status_code, "headers": [
                        (k.encode(), v.encode()) for k, v in r.headers.items()
                        if k in ("content-type", "mcp-session-id", "mcp-protocol-version")]})
                    async for chunk in r.aiter_raw():
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b""})
            except httpx.HTTPError:
                pass
        return app
