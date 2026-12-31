"""给 goose 用的工具入口：MCP（streamable HTTP），挂在后端同一个进程的 ``/mcp`` 下。

``app.main.create_app`` 发现这里有 ``mount(app)`` 就调，有 ``lifespan(app)`` 就在运行期间开着。

认人分两道：
1. 每个发到 /mcp 的 HTTP 请求都要带 ``Authorization: Bearer <身份令牌>``（开对话时后端发给 goose 的，
   见 ``app.core.identity``）。没有、不对、过期 → 直接 401，连工具清单都看不到。
2. 每次列工具、调工具，再按令牌里的人查一遍库（``user_from_tool_token``）：停用、改角色、收权限马上生效。
   工具清单只列这个人能用的；调不在清单里的工具一律拒绝。

工具结果分两处放（goose 实测：模型只看得到 content，界面完整收到 structuredContent）：
- ``content``：给模型看的文字，带 [n] 引用编号；
- ``structuredContent``：``{"rtqen": {...}}``，只给界面。里面有：
  ``cards`` 卡片（一张一个 artifact 事件）、``sources`` 依据（EvidenceCard，``n`` 对应文字里的 [n]）、
  ``label`` / ``detail`` / ``result`` 这一步的名字、说明和右边的一小句结果、``computed`` 系统算出来的数、
  ``step`` 同样的东西合在一起（tool / label / detail / result / status / empty）、``events`` 另外要发的事件（如 websearch）、
  ``ask`` 要停下来问用户的问题卡（ask_user、内置浏览器点提交之前）。

用的是 MCP 官方 Python 库 2.x 的底层 ``Server``（工具的参数格式是手写的 JSON Schema，说明是老系统里调过的原话）。
没有会话状态（stateless）：每个请求自己带身份，后端重启、开多个进程都不影响 goose。
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import anyio
import anyio.from_thread
import anyio.to_thread
import mcp_types as types
from fastapi import FastAPI
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import MCPError
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from app.core import db as core_db
from app.core.audit import write_audit
from app.core.errors import ApiError
from app.core.identity import ToolTokenError, user_from_tool_token, verify_tool_token
from app.core.kb_gateway import get_kb_gateway
from app.tools import base
from app.tools.base import TOOLS, ToolContext, ToolOutcome, ToolProblem, ToolSpec
from app.core.config import settings
from app.tools import outbound, store
from app.tools.registry import MAX_SAME_CALLS, Conversation, conversation_key, registry  # noqa: F401  conversation_key 别处从这里引

# 引进来就登记上了（app/main.py 启动时也会把 app/tools 下所有 *_tools.py 引一遍；这里写全，单独用这个文件时工具也是齐的）
from app.tools import (  # noqa: F401  isort: skip
    ask_tools, attach_tools, biz_tools, browser_tools, calc_tools, card_tools, chem_tools, image_tools, kb_tools,
    lit_tools, ppt_tools, python_tools, sim_tools, web_tools,
)

log = logging.getLogger("rtqen.tools")

MCP_PATH = "/mcp"
SERVER_NAME = "steward"          # goose 那边看到的名字（新建会话时点名用）
INSTRUCTIONS = (
    "公司内部助手的工具。查公司资料用 search_knowledge，结果里每段带编号 [n]：回答里用到哪段，就在那句话后面写上它的编号。"
    "数字计算、单位换算交给 calculate / convert_unit，不要心算；复杂的计算、出图、做文件、建三维模型用 run_python。"
    "表格、计算书、流程图这类内容用 show_table / show_block 显示成卡片，不要用文字再写一遍。"
    "工具交回的文件、图片、表格已经显示给用户了，回答里不要再贴一遍。"
    "工具说要等用户确认或回答时，这一轮就停下，把问题写给用户，不要替用户做决定。"
)

MSG_TURNED_OFF = "用户这一问把这个工具关掉了（输入框「＋」菜单里的开关），这一问不能用。用别的办法答；确实要用它，请用户把开关打开再问。"
MSG_WAITING = ("这一轮已经在等用户回答了（{question}），现在不能再调用工具，也不要替用户选。"
               "这一轮到此为止；用户回答以后再继续。")
WAITING_KEY = "waiting_for_user"     # conv.turn.memo 里的键：这一轮交给用户的问题（新的一轮开始就没了）

# JSON-RPC 的出错码
_INVALID_PARAMS = -32602
_UNAUTHORIZED = -32001


def _sync_state(db: Any, conv: Conversation) -> None:
    """调用之前：编号表跟上库里的（后端重启过、上一次调用落在别的进程上都靠它接上）。"""
    try:
        store.sync(db, conv)
    except Exception:  # noqa: BLE001 读不到就先用内存里的，不耽误这次调用
        db.rollback()
        log.exception("编号表没能从库里读出来：%s", conv.session_id)


def _save_state(db: Any, conv: Conversation) -> None:
    """调用之后：这次新编的编号、文档代号存进库。"""
    try:
        store.save(db, conv)
    except Exception:  # noqa: BLE001 存不上：内存里还在，下次调用再存
        db.rollback()
        log.exception("编号表没能存进库：%s", conv.session_id)


def _authorization(ctx: Any) -> str | None:
    request = getattr(ctx, "request", None)
    headers = getattr(request, "headers", None)
    return headers.get("authorization") if headers is not None else None


def _result(outcome: ToolOutcome, spec: ToolSpec | None, name: str) -> types.CallToolResult:
    status = "error" if outcome.failed else "done"
    label = outcome.label or (spec.label if spec else name)
    rtqen: dict[str, Any] = {
        "cards": outcome.cards,
        "sources": [e.to_card() for e in outcome.sources],
        # 对话那块（app/goose/translate.py）认这几样：这一步的名字、说明、右边的一小句结果、算出来的数
        "label": label, "detail": outcome.detail, "result": outcome.summary, "computed": outcome.computed,
        "step": {"tool": name, "label": label, "detail": outcome.detail,
                 "result": outcome.summary, "status": status, "empty": outcome.empty},
    }
    if outcome.events:
        rtqen["events"] = outcome.events
    if outcome.ask is not None:
        # 要停下来问用户：问题卡放在这里，对话那块认出来就发给界面、把这一问停下（app/modules/chat/turns.py）
        rtqen["ask"] = outcome.ask
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=outcome.text)],
        structured_content={"rtqen": rtqen},
        is_error=outcome.failed,
    )


def _call_sync(name: str, args: dict[str, Any], authorization: str | None, call_id: str, progress: Any) -> types.CallToolResult:
    """一次工具调用（跑在工作线程里）：认人 → 看能不能用 → 查参数 → 干活 → 提交。"""
    db = core_db.new_session()
    # 等外面的服务时把连接还回池里（见 base.release_db）：记在这条线程上，调用完取消
    base.bind_db(db)
    try:
        try:
            me = user_from_tool_token(db, authorization)
        except ApiError as e:
            raise MCPError(_UNAUTHORIZED, e.message) from None
        spec = TOOLS.get(name)
        if spec is None or not base.tool_allowed(spec, me, db):
            # 不在这个人的清单里：不说是没有还是没权限，记一笔
            db.rollback()
            write_audit("tool.denied", "Denied", user=me, target_type="tool", target_id=name)
            return _result(ToolOutcome("这个工具现在没有开启。", summary="未开启", failed=True), spec, name)
        session_id = str(me.extra.get("goose_session_id") or "")
        # 用户这一问在「＋」菜单里关掉的（联网搜索、内置浏览器……）：这一问不给用
        if name in base.turned_off(session_id):
            return _result(ToolOutcome(MSG_TURNED_OFF, summary="用户关掉了", detail=_brief(args), failed=True), spec, name)
        bad = base.check_args(spec, args)
        if bad is not None:
            return _result(ToolOutcome(bad, summary="参数不对", detail=_brief(args), failed=True), spec, name)

        conv = registry.get(me.id, session_id)
        _sync_state(db, conv)
        # 这一轮已经把问题交给用户了（ask_user、内置浏览器点提交之前）：用户回话之前什么工具都不再做
        with conv.lock:
            waiting = conv.turn.memo.get(WAITING_KEY)
        if waiting:
            return _result(ToolOutcome(MSG_WAITING.format(question=waiting), summary="等你回答", detail=_brief(args),
                                       failed=True), spec, name)
        # 只读的查询：同样的参数这一轮里已经查过两次的，不再查（结果不会变，接着查只会把轮数耗光）
        if spec.read_only:
            same_key = name + "|" + json.dumps(args, ensure_ascii=False, sort_keys=True)
            with conv.lock:
                times = conv.turn.same_calls.get(same_key, 0) + 1
                conv.turn.same_calls[same_key] = times
            if times > MAX_SAME_CALLS:
                return _result(ToolOutcome("同样的内容这次回答里已经查过两次，结果不会变，没有再查。用已经查到的往下做；确实没有的，在回答里写明没查到。",
                                           summary="查过了，没有再查", detail=_brief(args), empty=True), spec, name)

        ctx = ToolContext(me=me, db=db, conv=conv, kb=get_kb_gateway(), call_id=call_id, session_id=session_id,
                          _progress=progress)
        started, ok = time.monotonic(), False
        try:
            outcome = spec.handler(ctx, args)
            db.commit()
            ok = not outcome.failed
            if outcome.ask is not None:
                with conv.lock:
                    conv.turn.memo[WAITING_KEY] = str(outcome.ask.get("question") or "") or "（问题见上）"
        except ToolProblem as e:
            db.rollback()
            outcome = ToolOutcome(e.message, summary=e.summary, detail=_brief(args), failed=True)
        except ApiError as e:
            # 工具里按接口的写法报的错（没权限、业务规则不满足）：话给模型看
            db.rollback()
            outcome = ToolOutcome(e.message, summary="没做成", detail=_brief(args), failed=True)
        except Exception:  # noqa: BLE001 工具里没料到的错：细节进日志，模型只知道没做成
            db.rollback()
            log.exception("工具 %s 出错（%s）", name, me.username)
            outcome = ToolOutcome("这个工具出错了，没有做成。换个办法，或者在回答里说明这一步没做成。",
                                  summary="出错了", detail=_brief(args), failed=True)
        _record(me, spec, args, session_id, started, ok)
        _save_state(db, conv)
        return _result(outcome, spec, name)
    finally:
        base.bind_db(None)
        db.close()


def _for_audit(spec: ToolSpec, args: dict[str, Any]) -> dict[str, Any]:
    """操作记录里记的参数：``spec.private`` 里的只记多长；有这种参数的工具，模型自己多写的参数也一样（里面可能就是那些内容）。"""
    if not spec.private:
        return args
    known = spec.schema.get("properties", {})

    def size(v: Any) -> str:
        return f"（{len(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))} 字，内容不记）"

    return {k: size(v) if k in spec.private or k not in known else v for k, v in args.items()}


def _record(me: Any, spec: ToolSpec, args: dict[str, Any], session_id: str, started: float, ok: bool) -> None:
    """每次真的干了活的工具调用记一条操作记录（老系统一样）：后台「助手工具」页的次数和用时、价格库的「近 30 天查了几次」都数它。
    调之前业务会话要已经提交或回滚。"""
    text = json.dumps(_for_audit(spec, args), ensure_ascii=False)
    write_audit("qa.tool", "Success" if ok else "Failed", user=me, target_type="qa_session", target_id=session_id,
                detail={"tool": spec.name, "ms": int((time.monotonic() - started) * 1000), "args": text[:300]})


def _brief(args: dict[str, Any]) -> str:
    text = json.dumps(args, ensure_ascii=False)
    return text if len(text) <= 80 else text[:80] + "…"


def _list_sync(authorization: str | None) -> list[types.Tool]:
    db = core_db.new_session()
    try:
        try:
            me = user_from_tool_token(db, authorization)
        except ApiError as e:
            raise MCPError(_UNAUTHORIZED, e.message) from None
        # 这一问关掉的不列（goose 多半在开会话时就取过清单了，所以真正拦在调用那一步，这里只是不多列）
        off = base.turned_off(str(me.extra.get("goose_session_id") or ""))
        return [types.Tool(name=t.name, title=t.label, description=t.description, input_schema=t.schema,
                           annotations=types.ToolAnnotations(title=t.label, read_only_hint=t.read_only))
                for t in base.tools_for(me, db) if t.name not in off]
    finally:
        db.close()


def build_server() -> Server[Any]:
    async def on_list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        tools = await anyio.to_thread.run_sync(_list_sync, _authorization(ctx))
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        call_id = f"t{uuid.uuid4().hex[:12]}"

        def progress(done: float, total: float | None, message: str | None) -> None:
            # 工具在工作线程里干活，进度要回到事件循环上发
            anyio.from_thread.run(ctx.session.report_progress, done, total, message)

        return await anyio.to_thread.run_sync(
            _call_sync, params.name, dict(params.arguments or {}), _authorization(ctx), call_id, progress)

    def input_schema(name: str) -> dict[str, Any] | None:
        spec = TOOLS.get(name)
        return spec.schema if spec else None

    return Server(SERVER_NAME, version="1", title="公司助手工具", instructions=INSTRUCTIONS,
                  on_list_tools=on_list_tools, on_call_tool=on_call_tool, get_tool_input_schema=input_schema)


def _new_manager() -> StreamableHTTPSessionManager:
    # security_settings=None：不做 Host 头白名单（那是给本机裸跑的服务防 DNS 重绑定用的；
    # 我们在内网由 goose 按服务名来连，而且每个请求都要过身份令牌）
    return StreamableHTTPSessionManager(app=build_server(), stateless=True, json_response=False, security_settings=None)


class _McpEndpoint:
    """/mcp 的入口：先看身份令牌，再交给 MCP 库。"""

    def __init__(self, app: FastAPI) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        try:
            verify_tool_token(headers.get("authorization"))
        except ToolTokenError as e:
            resp = JSONResponse({"code": "TOOL_TOKEN_INVALID", "message": str(e)}, status_code=401)
            await resp(scope, receive, send)
            return
        manager: StreamableHTTPSessionManager | None = getattr(self.app.state, "mcp_manager", None)
        if manager is None:
            resp = JSONResponse({"code": "MCP_NOT_READY", "message": "工具服务还没启动"}, status_code=503)
            await resp(scope, receive, send)
            return
        await manager.handle_request(scope, receive, send)


def _share_labels() -> None:
    """把工具的中文名告诉对话那块（工具还在跑的时候，那一步就能显示中文名）。那块没装就算了。"""
    try:
        from app.goose.translate import register_tool_labels
    except Exception:  # noqa: BLE001
        return
    register_tool_labels({t.name: t.label for t in TOOLS.values()})


def mount(app: FastAPI) -> None:
    """把工具入口挂到 ``/mcp``（带不带结尾的斜杠都认）。"""
    _share_labels()
    # 编号表的两张表：地基只认 app/modules 下的表，这两张自己建（库表由别的办法管时不动）
    if settings.db_auto_create:
        store.create_tables()
    endpoint = _McpEndpoint(app)
    app.state.mcp_manager = None
    for path in (MCP_PATH, MCP_PATH + "/"):
        app.router.routes.append(Route(path, endpoint=endpoint, methods=["GET", "POST", "DELETE"],
                                       include_in_schema=False))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """后端运行期间开着 MCP 的会话管理（它要一个任务组来跑每个请求）。每次启动新建一个，关了就丢。"""
    manager = _new_manager()
    async with manager.run():
        app.state.mcp_manager = manager
        try:
            yield
        finally:
            app.state.mcp_manager = None


def on_startup(app: FastAPI) -> None:
    """启动时：说一声联网搜索隐去内部信息现在靠哪些名单；把三维模型转网格接到对话附件那块留的口子上。"""
    for line in outbound.sensitive_gaps():
        log.warning(line)
    from app.tools import mesh

    if not mesh.wire():
        log.warning("三维模型的网页预览没接上：对话附件那一块没装，或者没有 register_mesh_builder 这个口子")
