"""工具怎么登记、一次调用拿到什么、交回什么。

写一个工具::

    from app.tools.base import ToolContext, ToolOutcome, tool

    @tool(
        "calculate", label="计算",
        description="计算数学表达式……",
        schema=obj({"expression": string("如 (3.14*0.25^2/4)*1.2")}, "expression"),
    )
    def calculate(ctx: ToolContext, args: dict) -> ToolOutcome:
        ...
        return ToolOutcome(text="给模型看的话", summary="界面上这一步的结果")

工具函数是普通的同步函数，跑在工作线程里（查库、调知识库都是同步的）。``ctx.db`` 是这次调用专用的会话，
调用结束时自动提交；``ctx.me`` 是按当下库里的角色和权限算出来的人；``ctx.conv`` 是这条对话的引用编号表。

交回的 ``ToolOutcome``：``text`` 给模型看（带 [n] 编号）；``cards`` 和 ``sources`` 只给界面，
放在 MCP 结果的 structuredContent 里：``{"rtqen": {"cards": [...], "sources": [...], "step": {...}}}``。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.deps import CurrentUser
from app.core.kb_gateway import KbGateway
from app.tools.registry import Conversation, Evidence


# ── 等外面的服务时不占着数据库连接 ─────────────────────────
#
# 一次工具调用用一个数据库会话。做 PPT、跑代码、出图、整份翻译要等外面的服务几十秒到十几分钟，
# 这段时间要是一直占着连接（连接池默认只有 5 + 10 条），十几个人同时做文件，别的接口就都排不上了。
# 所以：调用开始时把会话记在这条线程上（``bind_db``），每次往外发请求之前叫一声 ``release_db()``——
# 把手上的改动提交掉，连接还回池里；之后再查库，会话自己会重新拿一条。
# 也就是说：工具里在调外面的服务之前写进库的东西，到那一步就提交了，后面出错不会撤回。

_bound = threading.local()


def bind_db(db: Session | None) -> None:
    """把这次调用的会话记在当前线程上（``None`` = 取消）。"""
    _bound.db = db


def release_db() -> None:
    """要等外面的服务了：提交、把连接还回池里。当前线程上没记会话（不是在工具调用里）就什么都不做。"""
    db: Session | None = getattr(_bound, "db", None)
    if db is None:
        return
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise


# ── 参数格式（JSON Schema）的小帮手 ───────────────────────

def string(description: str, **more: Any) -> dict[str, Any]:
    return {"type": "string", "description": description, **more}


def integer(description: str, **more: Any) -> dict[str, Any]:
    return {"type": "integer", "description": description, **more}


def number(description: str, **more: Any) -> dict[str, Any]:
    return {"type": "number", "description": description, **more}


def boolean(description: str, **more: Any) -> dict[str, Any]:
    return {"type": "boolean", "description": description, **more}


def obj(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        out["required"] = list(required)
    return out


# ── 一次调用 ─────────────────────────────────────────────

@dataclass
class ToolOutcome:
    """工具交回的东西。"""

    text: str                                   # 给模型看的
    summary: str = ""                           # 界面上这一步的结果（如「找到 5 段」）
    detail: str = ""                            # 界面上这一步的说明（如搜索词）
    cards: list[dict[str, Any]] = field(default_factory=list)       # 卡片，一张一个 artifact 事件
    sources: list[Evidence] = field(default_factory=list)           # 这次用到的依据（界面的参考资料）
    failed: bool = False                        # 工具自己出错了（MCP 结果里 isError）
    empty: bool = False                         # 没查到、没做（不是出错）
    events: list[dict[str, Any]] = field(default_factory=list)      # 另外要发给界面的事件 {kind, payload}
    computed: list[float] = field(default_factory=list)             # 系统算出来的数（核对回答里的数字时算有出处）
    ask: dict[str, Any] | None = None           # 要停下来问用户的问题卡（AskSpec：question / options / multiple / more）
    label: str = ""                             # 这一步换个名字显示（如运行代码做出了文件，显示成「做文件」）；空着用工具自己的名字


class ToolProblem(Exception):
    """工具里说「这样不行」：话直接给模型看，让它改了再调。不是系统出错。"""

    def __init__(self, message: str, summary: str = "参数不对") -> None:
        super().__init__(message)
        self.message = message
        self.summary = summary


@dataclass
class ToolContext:
    me: CurrentUser
    db: Session
    conv: Conversation
    kb: KbGateway
    call_id: str                                 # 这次调用的编号（卡片的 draft 用它）
    session_id: str = ""                         # 我们自己的对话编号（qa_session.id），不是 goose 的
    _progress: Callable[[float, float | None, str | None], None] | None = None

    def progress(self, done: float, total: float | None = None, message: str | None = None) -> None:
        """报进度（界面上这一步会显示这句话）。对方没要进度、或者发不出去，都不影响工具继续干。"""
        if self._progress is None:
            return
        try:
            self._progress(done, total, message)
        except Exception:  # noqa: BLE001
            pass

    def config(self, key: str, fallback: str) -> str:
        return runtime_config.get_str(self.db, key, fallback)

    def config_int(self, key: str, fallback: int) -> int:
        return runtime_config.get_int(self.db, key, fallback)


Handler = Callable[[ToolContext, dict[str, Any]], ToolOutcome]


@dataclass
class ToolSpec:
    name: str
    label: str                                   # 界面上这一步叫什么
    description: str                             # 给模型看的说明（老系统里调过的原话）
    schema: dict[str, Any]
    handler: Handler
    # 这个人能不能用（不能用的连清单里都不出现）。None = 都能用
    allowed: Callable[[CurrentUser, Session], bool] | None = None
    # 系统设置里的开关键：assistant.tool.<config_key>（on/off）和 assistant.tool.<config_key>.roles。None = 不设开关
    config_key: str | None = None
    # 外部客户账号也给（老系统：客户只给几样展示类工具）
    for_customers: bool = False
    # 只读查询：同样的参数一轮里查过两次就不再查
    read_only: bool = False
    # 干活要一会儿的（界面上显示进度）
    slow: bool = False
    # 这几个参数里是用户的话、写给别人看的内容（记忆、要问的问题、代码……）：操作记录里只记多长，不记内容
    private: tuple[str, ...] = ()


TOOLS: dict[str, ToolSpec] = {}


def tool(name: str, *, label: str, description: str, schema: dict[str, Any], **options: Any) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        TOOLS[name] = ToolSpec(name=name, label=label, description=description.strip(), schema=schema,
                               handler=fn, **options)
        return fn

    return register


def is_customer(me: CurrentUser) -> bool:
    """老系统 ToolAllowedAsync 的判断：客户角色，或者只有客户自助权限、没有内部检索权限。"""
    return me.role_code == "customer" or me.is_customer or (me.has("customer.self") and not me.has("qa.internal"))


def tool_allowed(spec: ToolSpec, me: CurrentUser, db: Session) -> bool:
    """这个工具这个人现在能不能用：系统设置里开着、角色在允许名单里、过得了工具自己的权限。"""
    customer = is_customer(me)
    if spec.config_key is not None:
        on = runtime_config.get_str(db, f"assistant.tool.{spec.config_key}", "on").strip().lower()
        if on not in ("on", "true"):
            return False
        if customer and not spec.for_customers:
            return False
        roles = [r.strip().lower() for r in
                 runtime_config.get_str(db, f"assistant.tool.{spec.config_key}.roles", "").split(",") if r.strip()]
        if roles and me.role_code.lower() not in roles:
            return False
    if spec.allowed is not None and not spec.allowed(me, db):
        return False
    return True


def tools_for(me: CurrentUser, db: Session) -> list[ToolSpec]:
    return [t for t in TOOLS.values() if tool_allowed(t, me, db)]


def turned_off(session_id: Any) -> set[str]:
    """用户这一问在「＋」菜单里关掉的工具（老系统 AssistantService.OffTools：关了联网搜索、内置浏览器……这一问就不给用）。

    按对话那块记的这一问的请求体里的 ``off`` 算；对话那块没装、这条对话现在没有在答，返回空。"""
    try:
        from app.modules.chat import service as chat
        from app.modules.chat.turns import turn_context
    except ImportError:
        return set()
    try:
        body = turn_context(session_id) or {}
        off = body.get("off")
        return set(chat.off_tools(off)) if isinstance(off, (list, tuple, set)) else set()
    except Exception:  # noqa: BLE001 取不到就当没关
        return set()


# ── 参数检查 ─────────────────────────────────────────────

_TYPE_WORDS = {"string": "文字", "integer": "整数", "number": "数字", "boolean": "true 或 false",
               "array": "数组", "object": "对象"}


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, float) and value.is_integer())
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def check_args(spec: ToolSpec, args: Any) -> str | None:
    """参数检查：必填的没填、类型明显不对，告诉模型哪里不对、该怎么填，让它改了重调。没问题返回 None。

    只查最外面一层（里面的结构各工具自己看）；数字写成了字符串这类能认出来的不算错，工具里会转。
    """
    if not isinstance(args, dict):
        return "参数要是一个 JSON 对象。"
    props: dict[str, Any] = spec.schema.get("properties", {})
    problems: list[str] = []
    for name in spec.schema.get("required", []):
        v = args.get(name)
        if v is None or (isinstance(v, str) and not v.strip()):
            hint = props.get(name, {}).get("description", "")
            problems.append(f"缺 {name}" + (f"（{hint}）" if hint else ""))
    for name, value in args.items():
        expected = props.get(name, {}).get("type")
        if value is None or expected is None or _type_ok(value, expected):
            continue
        if expected in ("integer", "number") and isinstance(value, str):
            try:
                float(value)
                continue
            except ValueError:
                pass
        if expected == "string" and isinstance(value, (int, float)) and not isinstance(value, bool):
            continue
        problems.append(f"{name} 要是{_TYPE_WORDS.get(expected, expected)}")
    if not problems:
        return None
    return "参数不对：" + "；".join(problems) + "。改好再调一次。"


# ── 取参数 ───────────────────────────────────────────────

def arg_str(args: dict[str, Any], key: str) -> str | None:
    v = args.get(key)
    if v is None or isinstance(v, (dict, list)):
        return None
    s = ("true" if v else "false") if isinstance(v, bool) else str(v)
    s = s.strip()
    return s or None


def arg_int(args: dict[str, Any], key: str) -> int | None:
    v = args.get(key)
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    try:
        f = float(str(v).strip())
    except ValueError:
        return None
    return int(f) if f.is_integer() else None


def arg_float(args: dict[str, Any], key: str) -> float | None:
    v = args.get(key)
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except ValueError:
        return None
