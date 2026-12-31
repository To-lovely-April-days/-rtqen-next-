"""本机助手的接口（docs/本机助手接口.md 第 2、3 节）。都在 /api/ 下面，经公司通道来。

- ``GET /api/local-goose/link``：那根线（WebSocket），客户端主动连。
- ``POST /api/local-goose/model/v1/chat/completions``：那台电脑上的 goose 问模型，经客户端的转发口到这里，换上真密钥转给公司模型。
- ``/api/local-goose/mcp``：同一套公司工具，比 ``/mcp`` 多查一层：线、令牌、对话三样对得上。
- ``GET /api/local-goose/package/{version}/{platform}``：第一次用时下载 goose 的程序包。
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from app.core.db import session_scope
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.identity import ToolTokenError, verify_tool_token
from app.goose.acp import AcpClosed
from app.goose.docker_runner import _model_client, close_model_client
from app.goose.model import env_model, read_model
from app.goose.settings import goose_settings
from app.modules.local_goose.link import GOOSE_VERSION, PLATFORMS, LocalLink, links

log = logging.getLogger("rtqen.local_goose.http")

router = APIRouter(include_in_schema=False)

ORIGIN = "rtqen://client"
LINK_HEADER = "x-rtqen-link"
MAX_MODEL_CALLS = 4
MAX_BODY = 32 * 1024 * 1024
MAX_ERROR = 64 * 1024

MSG_INVALID = "本机助手的连接已经失效"


# ── 那根线 ───────────────────────────────────────────────

@router.websocket("/api/local-goose/link")
async def link(ws: WebSocket) -> None:
    # 网页改不了 Origin：别的网站的网页连不上。门铃钥匙、收回的钥匙由通道把关那一层先拦了
    if ws.headers.get("Origin") not in (None, ORIGIN):
        await ws.close(1008)
        return
    await ws.accept()
    await LocalLink(ws).run()


async def _link_of(headers: Any) -> LocalLink:
    """请求带的令牌是哪根线的，那次登录还作不作数。"""
    found = links.by_token(headers.get(LINK_HEADER))
    if found is None:
        raise ApiError(401, "LOCAL_LINK_INVALID", MSG_INVALID)
    try:
        await found.verify()
    except AcpClosed:
        raise ApiError(401, "LOCAL_LINK_INVALID", MSG_INVALID) from None
    return found


# ── 模型 ────────────────────────────────────────────────

class _Counted(StreamingResponse):
    """流完了、断了、还没开始就断了，都要把名额还回去、把上游关掉。"""

    def __init__(self, *args: Any, done: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._done = done

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._done()


async def _body(request: Request) -> bytes:
    parts, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            raise ApiError(413, "TOO_LARGE", "这一问的内容太大")
        parts.append(chunk)
    return b"".join(parts)


@router.post("/api/local-goose/model/v1/chat/completions")
async def model(request: Request) -> Response:
    conn = await _link_of(request.headers)
    if conn.goose is None or not conn.goose.answering:
        raise ApiError(403, "LOCAL_NO_TURN", "现在没有正在答的对话")
    if conn.model_calls >= MAX_MODEL_CALLS:
        raise ApiError(429, "LOCAL_BUSY", "同时问模型的太多，请稍后再试")
    conn.model_calls += 1
    upstream: httpx.Response | None = None

    async def done() -> None:
        conn.model_calls -= 1
        if upstream is not None:
            await asyncio.shield(upstream.aclose())

    handed = False
    try:
        try:
            body = json.loads(await _body(request))
        except (ValueError, RecursionError):
            body = None
        except ClientDisconnect:
            return Response(status_code=499)
        if not isinstance(body, dict):
            raise ApiError(400, "BAD_REQUEST", "请求的内容不对")
        cfg = await read_model() or env_model()
        if not cfg.base_url:
            raise ApiError(503, "MODEL_NOT_CONFIGURED", "还没有配置公司模型的地址")
        body["model"] = cfg.name
        # 只带内容类型：别的头都是那台电脑上的程序给的，用不着
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if request.headers.get("accept"):
            headers["Accept"] = request.headers["accept"]
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"
        client = _model_client()
        try:
            upstream = await client.send(client.build_request(
                "POST", f"{cfg.base_url}/chat/completions", headers=headers,
                content=json.dumps(body, ensure_ascii=False).encode("utf-8", "surrogatepass")), stream=True)
            back = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
            kind = upstream.headers.get("content-type") or "application/json"
            if upstream.status_code >= 300:          # 出错的话里可能写着真实地址，换掉再给
                return Response(content=await _error_text(upstream, cfg.base_url), headers=back, media_type=kind,
                                status_code=upstream.status_code if upstream.status_code >= 400 else 502)
        except httpx.HTTPError as e:
            log.warning("替 %s 的电脑问模型没成：%s", conn.user_id, e)
            raise ApiError(502, "MODEL_UNREACHABLE", "连不上模型服务") from None
        handed = True
        return _Counted(_pass(upstream, conn), status_code=upstream.status_code, headers=back, media_type=kind, done=done)
    finally:
        if not handed:
            await done()


async def _error_text(upstream: httpx.Response, base_url: str) -> bytes:
    data = b""
    async for chunk in upstream.aiter_bytes():
        data += chunk
        if len(data) > MAX_ERROR:
            break
    text = data[:MAX_ERROR].decode("utf-8", "replace")
    u = urlsplit(base_url)
    for secret in (base_url, u.netloc, u.hostname or ""):
        if secret:
            text = text.replace(secret, "模型服务")
    return text.encode("utf-8")


async def _pass(upstream: httpx.Response, conn: LocalLink) -> Any:
    """一点点转回去；线断了（退出登录、被顶下线……）就不再转。"""
    try:
        async for chunk in upstream.aiter_bytes():
            if conn.over:
                return
            yield chunk
    except httpx.HTTPError as e:
        log.warning("模型答到一半断了：%s", type(e).__name__)
        raise


@router.api_route("/api/local-goose/model/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def model_elsewhere(path: str) -> Response:  # noqa: ARG001
    raise ApiError(404, "NOT_FOUND", "没有这个地址")


# ── 公司工具 ──────────────────────────────────────────────

def _session_matches(session_id: str, user_id: uuid.UUID, device_id: str) -> bool:
    from app.modules.chat.models import QaSession

    try:
        sid = uuid.UUID(session_id)
    except ValueError:
        return False
    with session_scope() as db:
        s = db.get(QaSession, sid)
        return s is not None and s.user_id == user_id and s.local_device_id == device_id


class _LocalMcp:
    """和 ``/mcp`` 是同一套工具。先查：线有效、工具令牌有效、令牌的人就是这根线的人、令牌的对话记在这台电脑上。"""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from app.tools.server import _McpEndpoint

        headers = Request(scope).headers
        try:
            conn = await _link_of(headers)
            ident = verify_tool_token(headers.get("authorization"))
            ok = ident.user_id == conn.user_id and ident.login_id == conn.login_id and await asyncio.to_thread(
                _session_matches, ident.session_id, ident.user_id, conn.device_id)
        except (ApiError, ToolTokenError):
            ok = False
        if not ok:
            await JSONResponse({"code": "LOCAL_LINK_INVALID", "message": MSG_INVALID}, 401)(scope, receive, send)
            return
        await _McpEndpoint(scope["app"])(scope, receive, send)


router.routes.append(Route("/api/local-goose/mcp", endpoint=_LocalMcp(), methods=["GET", "POST", "DELETE"],
                           include_in_schema=False))


# ── 下载 goose ────────────────────────────────────────────

@router.get("/api/local-goose/package/{version}/{platform}")
def package(version: str, platform: str, me: CurrentUser = Depends(current_user)) -> FileResponse:
    if me.is_customer:
        raise ApiError(403, "FORBIDDEN", "客户账号不能用本机助手")
    if version != GOOSE_VERSION or platform not in PLATFORMS:
        raise ApiError(404, "NOT_FOUND", "没有这个版本")
    name = f"goose-{PLATFORMS[PLATFORMS.index(platform)]}-{GOOSE_VERSION}.tgz"
    path = Path(goose_settings.local_goose_dir) / name
    if not path.is_file():
        raise ApiError(404, "LOCAL_GOOSE_NOT_ON_SERVER", "公司服务器上还没有放本机助手的程序，请联系管理员")
    return FileResponse(path, media_type="application/octet-stream", filename=name)


async def on_shutdown(app: Any) -> None:  # noqa: ARG001
    links.end_all()
    await close_model_client()
