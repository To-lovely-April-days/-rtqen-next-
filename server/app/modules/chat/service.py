"""对话这块的库操作和业务规则（同步的；流式那边用 ``in_thread`` 放到线程里跑）。

别的块要接进来的几个口子：

- ``register_prompt_context(fn)``：每一问发给 goose 之前，附几句给模型看的说明（附件清单、项目资料、记忆……）。
  ``fn(db, me, session, body) -> str | None``，body 是这一问请求体的字典（camelCase 的键）。
- ``register_project_check(fn)``：``fn(db, me, project_id) -> bool``，这个项目是不是本人的、还没归档。
  没人登记时不核对（照存）。
- ``register_feedback_listener(fn)``：``fn(db, me, message, helpful, reason, comment, notify)``，
  有人点了「有帮助 / 没帮上」时叫一声（回答质量那块用它建、撤问题单），和反馈在同一个事务里。
- ``register_turn_listener(fn)``：``fn(me, 对话编号)``，用户每发一句新的话、交给 goose 之前叫一声。
  （工具那块的 ``registry.begin_turn`` 已经内置叫了，不用再登记。）
- ``register_answer_listener(fn)``：``fn(db, me, message, info)``，一轮回答 **答完存好的时候** 叫一声（和存回答在同一个事务里；
  喊停的、出错的、停下来问用户的不叫）。``info`` 是 ``AnswerInfo``：核对结果、依据、这一轮搜过什么、
  ``no_evidence``（查了资料却一条没引用）、``unverified``（有数字在原文里核对不上）。
  回答质量那块用它建「系统自己发现的问题」（老系统的 NoEvidence / Unverified）。
- ``register_turn_end_listener(fn)``：``fn(对话编号)``，一轮 **不管怎么结束的**（答完、喊停、出错、工具停下来问用户）都叫一声。
  goose 停下来问「让不让用这个工具」不算结束。内置浏览器用它把网页上的小人熄掉。要快、不要查库。
- ``register_workdir_prep(fn)``：``fn(db, me, session, body, cwd)``，每一问交给 goose 之前叫一声，往这条对话的工作文件夹
  （goose 会话的 cwd）里放东西。技能那块用它写这个人能用的技能（``.agents/skills``）和要守的规矩（``.goosehints``）。
  ``cwd`` 是 ``app.goose.workdir`` 的工作文件夹对象，不是本机路径（goose 在容器里跑时文件要送进容器）；抛错这一问就不答。
- ``session_for_tool(db, me)``：工具里拿到「现在是在哪条对话里」。
- ``app.modules.chat.turns.turn_context(session_id)``：这一问带的设置（查哪些库、关了哪些插件……），工具里按它办。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.config import settings
from app.core.db import session_scope, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.identity import issue_tool_token
from app.goose.settings import goose_settings
from app.goose.translate import ReplayTurn
from app.modules.chat.models import QaMessage, QaSession

log = logging.getLogger("rtqen.chat")

T = TypeVar("T")

# 聊天页断了自动接着做时发的那句话（web/src/pages/chat/ChatPage.tsx 的 AUTO_RESUME）
AUTO_RESUME_PREFIX = "接着做："

FEEDBACK_REASONS = ("no_docs", "wrong_docs", "wrong", "incomplete", "other")

# ── 别的块接进来的口子 ─────────────────────────────────────

_prompt_context: list[Callable[[Session, CurrentUser, QaSession, dict[str, Any]], str | None]] = []
_project_checks: list[Callable[[Session, CurrentUser, uuid.UUID], bool]] = []
_feedback_listeners: list[Callable[..., None]] = []
_turn_listeners: list[Callable[[CurrentUser, uuid.UUID], None]] = []
_answer_listeners: list[Callable[..., None]] = []
_turn_end_listeners: list[Callable[[uuid.UUID], None]] = []
_workdir_preps: list[Callable[..., None]] = []


@dataclass
class AnswerInfo:
    """一轮答完时交给各块的情况（``register_answer_listener``）。"""

    verify: dict[str, Any] = field(default_factory=dict)       # 聊天页的 VerifyReport（cited / checked / issues / missingRefs）
    evidence: dict[str, Any] = field(default_factory=dict)     # {"used": [...], "other": [...]}
    searches: list[str] = field(default_factory=list)          # 这一轮搜过的词（不重复，最多 10 个）
    cited: int = 0                                             # 回答引了几条依据

    @property
    def searched(self) -> bool:
        return bool(self.searches)

    @property
    def no_evidence(self) -> bool:
        """查过资料却一条都没用上（老系统的 IssueSource.NoEvidence，也进语料缺口清单）。"""
        return self.searched and self.cited == 0

    @property
    def unverified(self) -> bool:
        """回答里有数字在原文里核对不上（老系统的 IssueSource.Unverified）。"""
        return bool(self.verify.get("issues"))


def register_prompt_context(fn: Callable[[Session, CurrentUser, QaSession, dict[str, Any]], str | None]) -> None:
    if fn not in _prompt_context:
        _prompt_context.append(fn)


def register_project_check(fn: Callable[[Session, CurrentUser, uuid.UUID], bool]) -> None:
    if fn not in _project_checks:
        _project_checks.append(fn)


def register_feedback_listener(fn: Callable[..., None]) -> None:
    if fn not in _feedback_listeners:
        _feedback_listeners.append(fn)


def register_turn_listener(fn: Callable[[CurrentUser, uuid.UUID], None]) -> None:
    """用户发了新的一句、交给 goose 之前叫一声：``fn(me, 对话编号)``。"""
    if fn not in _turn_listeners:
        _turn_listeners.append(fn)


def register_answer_listener(fn: Callable[..., None]) -> None:
    """一轮答完存好的时候叫一声：``fn(db, me, message, info)``（info 是 ``AnswerInfo``）。"""
    if fn not in _answer_listeners:
        _answer_listeners.append(fn)


def register_turn_end_listener(fn: Callable[[uuid.UUID], None]) -> None:
    """一轮结束时叫一声（不管是答完、喊停、出错还是停下来问用户）：``fn(对话编号)``。在事件循环里直接叫，要快。"""
    if fn not in _turn_end_listeners:
        _turn_end_listeners.append(fn)


def notify_turn_end(session_id: uuid.UUID) -> None:
    for fn in _turn_end_listeners:
        try:
            fn(session_id)
        except Exception:  # noqa: BLE001 一块出错不耽误别的
            log.exception("通知「这一轮结束了」时出错：%s", getattr(fn, "__name__", fn))


def register_workdir_prep(fn: Callable[..., None]) -> None:
    """每一问交给 goose 之前叫一声：``fn(db, me, session, body, cwd)``，往这条对话的工作文件夹里放东西。

    ``cwd`` 是 ``app.goose.workdir`` 的工作文件夹对象（``write_files`` / ``marked_dirs`` / ``remove_dirs``），不是本机路径：
    goose 在容器里跑时那个文件夹不在后端的磁盘上。抛错这一问就不答了。"""
    if fn not in _workdir_preps:
        _workdir_preps.append(fn)


class WorkdirNotReady(Exception):
    """这条对话的工作文件夹没备好（技能、规矩没放进去）：这一问不能交给 goose。"""


def prepare_workdir(me: CurrentUser, session_id: uuid.UUID, body: dict[str, Any], inst: Any) -> Any:
    """让登记过的各块把这条对话的工作文件夹备好（技能、规矩）。``inst`` 是这个人的那份 goose。

    工作文件夹可能在后端这台机器上，也可能在这个人的容器里，所以给各块的是 ``app.goose.workdir`` 的工作文件夹对象。
    有一块没办成就抛 ``WorkdirNotReady``：没带上公司规矩的助手不作答。返回那个对象（没有要放的返回 None）：
    本机助手的只是收在内存里，还要调的人送过去。"""
    if not _workdir_preps:
        return None
    from app.goose.workdir import workdir_of

    try:
        wd = workdir_of(inst, str(session_id))
    except Exception as e:  # noqa: BLE001
        log.exception("拿不到对话 %s 的工作文件夹", session_id)
        raise WorkdirNotReady(str(e)) from e
    with session_scope() as db:
        s = db.get(QaSession, session_id)
        if s is None:
            return None
        for fn in _workdir_preps:
            try:
                fn(db, me, s, body, wd)
            except Exception as e:  # noqa: BLE001
                log.exception("备工作文件夹时出错：%s（%r）", getattr(fn, "__name__", fn), wd)
                raise WorkdirNotReady(str(e)) from e
    return wd


def _tools_registry() -> Any | None:
    """工具那块（app/tools）的编号表；那块还没装上就是 None。"""
    import importlib
    import importlib.util

    try:
        if importlib.util.find_spec("app.tools.registry") is None:
            return None
    except ModuleNotFoundError:
        return None
    return importlib.import_module("app.tools.registry")


def _tools_key(user_id: Any, session_id: uuid.UUID) -> str:
    """工具那块给这条对话起的键（「人 + 对话编号」）。"""
    mod = _tools_registry()
    make_key = getattr(mod, "conversation_key", None) if mod is not None else None
    return make_key(user_id, str(session_id)) if callable(make_key) else f"{user_id}:{session_id}"


def _tools_begin_turn(me: CurrentUser, session_id: uuid.UUID) -> None:
    """工具那块（app/tools）按对话记「这一轮」里画过哪些卡片、同样的查询查过几次：新的一轮开始时告诉它清掉。
    工具那块还没装上就什么都不做。"""
    mod = _tools_registry()
    if mod is not None:
        mod.registry.begin_turn(_tools_key(me.id, session_id))


# 存回答时，用到的依据原文最多留这么长、没用上的只留开头这么长（见 translate.evidence_event）
_USED_TEXT_MAX, _OTHER_TEXT_MAX = 2400, 160


def prior_evidence(me: CurrentUser, session_id: uuid.UUID) -> tuple[list[dict[str, Any]], set[int]]:
    """这条对话前几轮查到的依据（新的一轮开始前交给 ``Translator.seed_evidence``）。

    依据的编号是整条对话连着编的，模型手里又留着前几轮的工具结果，追问时会直接引前面的号。
    两个来处：我们存的每一轮回答里的依据（没用上的只存了开头）；工具那块的编号表（有全文，以它为准）。
    返回（依据列表, 原文不全的编号）。"""
    cards: dict[int, dict[str, Any]] = {}
    cut: set[int] = set()
    with session_scope() as db:
        s = db.get(QaSession, session_id)
        if s is None or s.user_id != me.id:
            return [], set()
        for (payload,) in db.execute(select(QaMessage.payload).where(QaMessage.session_id == session_id)
                                     .order_by(QaMessage.at, QaMessage.id)):
            ev = payload.get("evidence") if isinstance(payload, dict) else None
            if not isinstance(ev, dict):
                continue
            for part, limit in (("other", _OTHER_TEXT_MAX), ("used", _USED_TEXT_MAX)):
                for card in ev.get(part) or []:
                    if not isinstance(card, dict) or not isinstance(card.get("n"), int):
                        continue
                    n, text = card["n"], str(card.get("text") or "")
                    old = cards.get(n)
                    if old is not None and len(str(old.get("text") or "")) > len(text):
                        continue                              # 留原文长的那份
                    cards[n] = {**card, "highlights": []}
                    if len(text) >= limit:
                        cut.add(n)
                    else:
                        cut.discard(n)
    try:
        for n, card in _tools_evidence(_tools_key(me.id, session_id)).items():
            cards[n] = card
            cut.discard(n)
    except Exception:  # noqa: BLE001 工具那块的表读不了：用我们自己存的
        log.exception("读工具那块的编号表没成（对话 %s）", session_id)
    return [cards[n] for n in sorted(cards)], cut


def _tools_evidence(key: str) -> dict[int, dict[str, Any]]:
    """工具那块编号表里这条对话的依据（全文）。那块没装上就是空的。"""
    import importlib
    import importlib.util

    mod = _tools_registry()
    if mod is None or importlib.util.find_spec("app.tools.models") is None:
        return {}
    item = importlib.import_module("app.tools.models").ToolConvItem
    out: dict[int, dict[str, Any]] = {}

    def take(data: Any) -> None:
        if isinstance(data, dict) and isinstance(data.get("n"), int):
            fields = {f for f in getattr(mod.Evidence, "__dataclass_fields__", {})}
            out[data["n"]] = mod.Evidence(**{k: v for k, v in data.items() if k in fields}).to_card()

    with session_scope() as db:
        for (data,) in db.execute(select(item.data).where(item.conv_key == key, item.kind == "e")):
            take(data)
    conv = mod.registry.peek(key)                 # 内存里还没来得及存的
    if conv is not None:
        with conv.lock:
            for n, e in conv.evidence.items():
                out[n] = e.to_card()
    return out


def begin_turn(me: CurrentUser, session_id: uuid.UUID) -> None:
    """新的一轮开始（用户发了话）：通知登记过的各块。一块出错不耽误这一问。"""
    for fn in [_tools_begin_turn, *_turn_listeners]:
        try:
            fn(me, session_id)
        except Exception:  # noqa: BLE001
            log.exception("通知「新的一轮」时出错：%s", getattr(fn, "__name__", fn))


def project_allowed(db: Session, me: CurrentUser, project_id: uuid.UUID) -> bool:
    return all(check(db, me, project_id) for check in _project_checks)


# ── 放到线程里跑 ─────────────────────────────────────────

def _retry_locked(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """SQLite（测试、本机）同一时刻只让一个连接写，撞上了等一下再来；PostgreSQL 上不会走到重试。"""
    for attempt in range(6):
        try:
            return fn(*args, **kwargs)
        except OperationalError as e:
            if "locked" not in str(e).lower() or attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise AssertionError("到不了这里")


async def in_thread(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """流式接口里调同步的库操作：``await in_thread(service.xxx, ...)``。"""
    return await asyncio.to_thread(_retry_locked, fn, *args, **kwargs)


# ── 对话 ────────────────────────────────────────────────

def title_of(question: str) -> str:
    q = " ".join((question or "").split())
    return (q if len(q) <= 40 else q[:40]) or "新对话"


def plugins_for(db: Session, me: CurrentUser) -> list[dict[str, str]]:
    """聊天页「＋ → 插件」里的开关：这个人能用的联网搜索、内置浏览器这类替员工去外面办事的（照老系统 ChatController.Plugins）。
    关掉的随提问带上 off，那一问不给助手。助手答题时自己用的本事（查物性、看图片……）不摆出来。"""
    try:
        from app.tools import base
    except Exception:  # noqa: BLE001 工具那块没装上
        return []

    def can(*names: str) -> bool:
        return any((spec := base.TOOLS.get(n)) is not None and base.tool_allowed(spec, me, db) for n in names)

    out: list[dict[str, str]] = []
    if can("web_search"):
        out.append({"code": "web", "label": "联网搜索", "summary": "公司资料里没有、或问的是外面的公开信息时上网查，读网页"})
    for code, label, summary, tools in PLUGIN_GROUPS:
        if can(*tools):
            out.append({"code": code, "label": label, "summary": summary})
    return out


# 能让员工自己开关的几组工具（老系统 ToolCatalog.UserSwitches）：代号、名字、说明、这一组里的工具
PLUGIN_GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("browser", "内置浏览器", "内置浏览器：打开要登录、要点按钮、要翻页或要填表的网页，在上面点、填、截图",
     ("browser_open", "browser_read", "browser_act", "browser_look")),
    ("dingtalk", "钉钉（MCP）", "通过 MCP 读钉钉通讯录：公司有哪些岗位、在哪个部门、各有几人", ("dingtalk_org",)),
    ("erp", "ERP（MCP · 演示数据）", "通过 MCP 查 ERP 的物料价格和库存；现在接的是演示数据，只在用户明说要查 ERP 时用",
     ("erp_materials",)),
)


def off_tools(off: Any) -> set[str]:
    """「插件」开关的代号换成工具名（老系统 AssistantService.OffTools）：web 是联网搜索和读网页，其余是专用工具组。
    工具那块按 ``turn_context(...)["off"]`` 办事时用。"""
    names: set[str] = set()
    for code in off or []:
        if code == "web":
            names |= {"web_search", "open_webpage"}
        for group, _, _, tools in PLUGIN_GROUPS:
            if code == group:
                names |= set(tools)
    return names


def can_chat(me: CurrentUser) -> bool:
    return me.has("qa.internal") or me.has("qa.public")


def owned_session(db: Session, me: CurrentUser, session_id: uuid.UUID) -> QaSession | None:
    s = db.get(QaSession, session_id)
    return s if s is not None and s.user_id == me.id else None


def require_session(db: Session, me: CurrentUser, session_id: uuid.UUID) -> QaSession:
    s = owned_session(db, me, session_id)
    if s is None:
        raise ApiError.not_found("NOT_FOUND", "没有这条对话")
    return s


def local_of(s: QaSession | None) -> dict[str, str] | None:
    """这条对话在哪台同事电脑上跑；在服务器上跑的是 None。"""
    if s is None or not s.local_device_id:
        return None
    return {"deviceId": s.local_device_id, "deviceName": s.local_device_name or "", "folder": s.local_folder or ""}


def session_row(s: QaSession) -> dict[str, Any]:
    return {"id": str(s.id), "title": s.title, "createdAt": s.created_at.isoformat(),
            "updatedAt": s.updated_at.isoformat(), "projectId": str(s.project_id) if s.project_id else None,
            "local": local_of(s)}


def list_sessions(db: Session, me: CurrentUser) -> list[dict[str, Any]]:
    rows = db.scalars(select(QaSession).where(QaSession.user_id == me.id, QaSession.hidden_at.is_(None))
                      .order_by(QaSession.updated_at.desc()).limit(100)).all()
    return [session_row(s) for s in rows]


def hide_sessions(db: Session, me: CurrentUser, ids: list[uuid.UUID]) -> int:
    mine = list(db.scalars(select(QaSession.id).where(
        QaSession.user_id == me.id, QaSession.hidden_at.is_(None), QaSession.id.in_(ids))).all())
    if not mine:
        return 0
    result = db.execute(update(QaSession).where(QaSession.id.in_(mine)).values(hidden_at=utcnow()))
    db.commit()
    for sid in mine:                    # 对话删了：工具那块给它记的引用编号表也不用留了
        _tools_drop(me, sid)
    return int(result.rowcount or 0)


def _tools_drop(me: CurrentUser, session_id: uuid.UUID) -> None:
    try:
        mod = _tools_registry()
        if mod is not None:
            mod.registry.drop(_tools_key(me.id, session_id))
    except Exception:  # noqa: BLE001 清不掉不耽误删对话
        log.exception("清工具那块的编号表没成（对话 %s）", session_id)


def rename_session(db: Session, me: CurrentUser, session_id: uuid.UUID, title: str) -> QaSession:
    s = require_session(db, me, session_id)
    title = " ".join((title or "").split())
    if not title:
        raise ApiError.rule("TITLE_REQUIRED", "标题不能空着")
    s.title = title[:80]
    db.commit()
    return s


def set_project(db: Session, me: CurrentUser, session_id: uuid.UUID, project_id: uuid.UUID | None) -> None:
    s = require_session(db, me, session_id)
    if project_id is not None and not project_allowed(db, me, project_id):
        raise ApiError.not_found("NOT_FOUND", "没有这个项目")
    s.project_id = project_id
    db.commit()


def open_session(me: CurrentUser, session_id: uuid.UUID | None, question: str, *,
                 project_id: uuid.UUID | None = None, agent: str | None = None,
                 skill: str | None = None, local: dict[str, str] | None = None) -> dict[str, Any]:
    """这一问落在哪条对话上：给了自己的老对话就接着用，否则新建一条（标题取问题的前 40 个字）。
    ``local``：新建的在哪台同事电脑上跑（老对话以存着的为准）。返回 {id, goose_session_id, created, local}。"""
    with session_scope() as db:
        s = owned_session(db, me, session_id) if session_id else None
        created = s is None
        if s is None:
            s = QaSession(user_id=me.id, company_id=me.company_id, title=title_of(question))
            # 在项目首页里开的新对话：归进那个项目（只认自己的项目）
            if project_id is not None and project_allowed(db, me, project_id):
                s.project_id = project_id
            if local is not None:
                s.local_device_id, s.local_device_name = local["deviceId"], local["deviceName"]
                s.local_folder = local["folder"]
            db.add(s)
        if agent:
            s.agent_code = agent[:80]
        if skill:
            s.skill_code = skill[:80]
        s.updated_at = utcnow()
        db.flush()
        return {"id": s.id, "goose_session_id": s.goose_session_id, "created": created, "local": local_of(s)}


def stored_local(me: CurrentUser, session_id: uuid.UUID | None) -> tuple[bool, dict[str, str] | None]:
    """（这是不是本人的老对话, 它在哪台同事电脑上跑）。"""
    with session_scope() as db:
        s = owned_session(db, me, session_id) if session_id else None
        return s is not None, local_of(s)


def turn_start(session_id: uuid.UUID) -> tuple[int, str | None]:
    """新的一轮开始前取：这一问在这条对话里排第几（从 0 起，对应 goose 那边的第几问）、goose 会话编号。
    要在上一轮存好之后取。"""
    with session_scope() as db:
        s = db.get(QaSession, session_id)
        n = 0
        for (payload,) in db.execute(select(QaMessage.payload).where(QaMessage.session_id == session_id)):
            k = payload.get("prompt") if isinstance(payload, dict) else None
            if isinstance(k, int):
                n = max(n, k + 1)
        return n, (s.goose_session_id if s is not None else None)


def set_goose_session(session_id: uuid.UUID, goose_session_id: str) -> None:
    with session_scope() as db:
        s = db.get(QaSession, session_id)
        if s is not None:
            s.goose_session_id = goose_session_id


def prompt_context(me: CurrentUser, session_id: uuid.UUID, body: dict[str, Any]) -> str:
    """发给 goose 之前附给模型的说明（各块登记的，加上点名的技能）。没有就是空字符串。"""
    parts: list[str] = []
    skill = body.get("skill")
    # 技能那块接上以后由它来说（它知道技能的名字、这个人能不能用）；没接上时这里说一句
    if isinstance(skill, str) and skill.strip() and not _workdir_preps:
        parts.append(f"用户这一问点名要用技能「{skill.strip()}」：先加载这个技能，按它的步骤做。")
    if _prompt_context:
        with session_scope() as db:
            s = db.get(QaSession, session_id)
            if s is not None:
                for fn in _prompt_context:
                    try:
                        text = fn(db, me, s, body)
                    except Exception:  # noqa: BLE001 一块的说明出错不耽误这一问
                        log.exception("取附加说明时出错：%s", getattr(fn, "__name__", fn))
                        continue
                    if text and text.strip():
                        parts.append(text.strip())
    return "\n\n".join(parts)


_EARLIER_TURNS, _EARLIER_QUESTION, _EARLIER_ANSWER = 6, 800, 1500
_CITE = re.compile(r"\s?\[\d+(?:\s*[,，、]\s*\d+)*\]")


def earlier_turns(session_id: uuid.UUID) -> str:
    """goose 那边是新开的会话、这条对话以前聊过（老系统搬过来的、goose 的记录丢了的）：把最近几轮写给它看。

    以前的引用编号去掉：那些依据它手里没有，不能接着引。"""
    with session_scope() as db:
        rows = db.execute(select(QaMessage.question, QaMessage.answer).where(QaMessage.session_id == session_id)
                          .order_by(QaMessage.at.desc(), QaMessage.id.desc()).limit(_EARLIER_TURNS)).all()

    def cut(text: str | None, limit: int) -> str:
        t = _CITE.sub("", (text or "").replace("rtqen-context>", "")).strip()
        return t if len(t) <= limit else t[:limit] + "……"

    parts = [f"用户：{cut(q, _EARLIER_QUESTION) or '（后台任务做完了，下面是结果）'}\n助手：{cut(a, _EARLIER_ANSWER) or '（没有答完）'}"
             for q, a in reversed(rows)]
    return "这条对话前面聊过的（最近几轮，太长的截短了；要用到具体数据时重新查）：\n\n" + "\n\n".join(parts) if parts else ""


def prompt_blocks(question: str, context: str) -> list[dict[str, Any]]:
    """发给 goose 的内容：附加说明（有的话，包在记号里，重放历史时能认出来去掉）+ 用户的原话。"""
    blocks: list[dict[str, Any]] = []
    if context:
        blocks.append({"type": "text", "text": f"<rtqen-context>\n{context}\n</rtqen-context>\n"})
    blocks.append({"type": "text", "text": question})
    return blocks


# ── goose 会话开哪些工具 ────────────────────────────────────

def steward_server(user: CurrentUser | uuid.UUID, session_id: uuid.UUID,
                   url: str | None = None) -> tuple[dict[str, Any] | None, float]:
    """我们自己的工具在 goose 里的登记，带着这个人的身份令牌。返回（登记, 令牌到期的时间）。

    令牌里记的会话编号是 **我们这边的对话编号**（qa_session.id）：新建 goose 会话之前还不知道 goose 的编号，
    工具要找的也是「哪条对话」。工具里用 ``session_for_tool`` 取。
    给登录着的 CurrentUser 时，令牌跟着那次登录走：退出、被顶下线以后就不能再用工具（见 core/identity.py）。

    ``_meta.timeout``：goose 重开老会话（session/load）时只从这里认工具一次最多跑几秒，不写就退回它自己的 300 秒
    （1.64.0 实测）；新建会话时不看这里，看 ``enabled_extensions`` 里那一份。
    ``url``：本机助手的工具地址是那台电脑上的转发口，由它报上来；不给就用配置的。"""
    url = (url or goose_settings.steward_mcp_url or "").strip()
    if not url:
        return None, 0.0
    token = issue_tool_token(user, str(session_id))
    expires = time.time() + settings.tool_token_minutes * 60
    return ({"type": "http", "name": "steward", "url": url,
             "headers": [{"name": "Authorization", "value": f"Bearer {token}"}],
             "_meta": {"timeout": goose_settings.goose_tool_timeout}}, expires)


def enabled_extensions(user: CurrentUser | uuid.UUID, session_id: uuid.UUID, *,
                       developer: bool = True, tools: list[str] | None = None,
                       url: str | None = None) -> tuple[list[dict[str, Any]], float]:
    """新建 goose 会话时点名的工具：我们的工具；配置允许时再加 goose 自带的「跑命令、写文件」里点名的那几个。
    没点名的 goose 一样都不带（「加载技能」除外，它关不掉）。``tools``、``url`` 给了就盖过配置（本机助手用）。"""
    exts: list[dict[str, Any]] = []
    if tools is None:
        tools = goose_settings.developer_tools if developer else []
    if tools:
        exts.append({"type": "platform", "name": "developer", "available_tools": tools})
    server, expires = steward_server(user, session_id, url)
    if server is not None:
        exts.append({"type": "mcp", "server": server, "timeout": goose_settings.goose_tool_timeout})
    return exts, expires


def session_for_tool(db: Session, me: CurrentUser) -> QaSession | None:
    """工具里用：这次调用是在哪条对话里（按身份令牌里记的会话编号找，只认本人的）。"""
    sid = str(me.extra.get("goose_session_id") or "")
    if not sid:
        return None
    try:
        s = db.get(QaSession, uuid.UUID(sid))
    except ValueError:
        s = db.scalar(select(QaSession).where(QaSession.goose_session_id == sid, QaSession.user_id == me.id))
    return s if s is not None and s.user_id == me.id else None


# ── 存回答 ───────────────────────────────────────────────

def ask_text(ask: dict[str, Any]) -> str:
    """停下来问用户时，存成回答正文的那段字（和老系统一样：问题 + 每个选项一行）。"""
    parts = []
    for q in [ask, *(ask.get("more") or [])]:
        parts.append(q.get("question", "") + "\n" + "\n".join(f"· {o.get('label', '')}" for o in q.get("options") or []))
    return "\n\n".join(parts)


def save_message(*, session_id: uuid.UUID, message_id: uuid.UUID, question: str, answer: str,
                 payload: dict[str, Any], me: CurrentUser | None = None, audit: str | None = None,
                 audit_detail: dict[str, Any] | None = None, completed: AnswerInfo | None = None) -> None:
    """存（或更新）一轮回答。``audit`` 给了就在提交之后记一条操作记录。

    ``completed``：这一轮正常答完了（给了才算）。查了资料却一条没引用的，把搜过的词记进 no_result_hints
    （语料缺口清单按它找）；再叫登记过的各块（回答质量那块建问题单），和存回答在同一个事务里。"""
    with session_scope() as db:
        s = db.get(QaSession, session_id)
        if s is None:
            return
        m = db.get(QaMessage, message_id)
        if m is None:
            m = QaMessage(id=message_id, session_id=session_id, question=question, intent="assistant", at=utcnow())
            db.add(m)
        m.answer = answer
        m.payload = payload
        s.updated_at = utcnow()
        if completed is not None:
            m.no_result_hints = (json.dumps(completed.searches, ensure_ascii=False)
                                 if completed.no_evidence else None)
            db.flush()
            for fn in _answer_listeners:
                try:
                    with db.begin_nested():          # 一块出错只撤它自己写的，回答照存
                        fn(db, me, m, completed)
                except Exception:  # noqa: BLE001
                    log.exception("通知「答完了」时出错：%s", getattr(fn, "__name__", fn))
    if audit and me is not None:
        write_audit(audit, user=me, target_type="qa_message", target_id=str(message_id), detail=audit_detail)


def mark_answered(message_id: uuid.UUID, text: str) -> None:
    """那张确认卡用户答了什么（打开历史时卡片显示「已回答」）。"""
    with session_scope() as db:
        m = db.get(QaMessage, message_id)
        if m is not None and isinstance(m.payload, dict):
            m.payload = {**m.payload, "answered": text}


MSG_NOT_AGREED = "（没有点同意，这一步没有做）"


def answer_open_ask(session_id: uuid.UUID, text: str) -> bool:
    """这条对话最后一轮是一张还没答的问题卡（工具停下来问用户的那种）：记下用户答了什么。返回记了没有。"""
    with session_scope() as db:
        m = db.scalar(select(QaMessage).where(QaMessage.session_id == session_id)
                      .order_by(QaMessage.at.desc()).limit(1))
        if m is None or not isinstance(m.payload, dict) or "ask" not in m.payload or m.payload.get("answered"):
            return False
        # 本机助手的确认卡只认点按钮：后来发的话不是对它的回答，哪怕正好写的是「允许这一次」
        action = isinstance(m.payload["ask"], dict) and m.payload["ask"].get("action")
        m.payload = {**m.payload, "answered": MSG_NOT_AGREED if action else text}
        return True


def save_steps(message_id: uuid.UUID, steps: list[dict[str, Any]]) -> None:
    """只换掉一条回答里的步骤（等确认的时候别的步骤做完了，后来又没有下一段可放）。"""
    with session_scope() as db:
        m = db.get(QaMessage, message_id)
        if m is not None and isinstance(m.payload, dict):
            m.payload = {**m.payload, "steps": steps}


# ── 历史 ────────────────────────────────────────────────

def for_client(payload: Any) -> str | None:
    """存下来的 payload → 发给界面的 JSON 文字。老数据里给助手自己用的现场（pending、checkpoint）
    和卡片的旧版本（history）不发：又大又用不上。"""
    if payload is None:
        return None
    if isinstance(payload, dict) and ("pending" in payload or "checkpoint" in payload or any(
            isinstance(a, dict) and "history" in a for a in payload.get("artifacts") or [])):
        payload = copy.deepcopy(payload)
        if payload.pop("pending", None) is not None:
            payload["waiting"] = True
        payload.pop("checkpoint", None)
        for a in payload.get("artifacts") or []:
            if isinstance(a, dict):
                a.pop("history", None)
    return json.dumps(payload, ensure_ascii=False)


def _json_text(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False)


def message_rows(db: Session, session_id: uuid.UUID) -> list[QaMessage]:
    return list(db.scalars(select(QaMessage).where(QaMessage.session_id == session_id)
                           .order_by(QaMessage.at, QaMessage.id)).all())


def messages_view(db: Session, me: CurrentUser, session_id: uuid.UUID) -> list[dict[str, Any]]:
    """老的 GET /api/qa-sessions/{id}：一轮一行。"""
    require_session(db, me, session_id)
    return [{"id": str(m.id), "question": m.question, "rewrittenQuery": m.rewritten_query, "answer": m.answer,
             "sources": _json_text(m.sources), "payload": for_client(m.payload), "intent": m.intent,
             "noResultHints": m.no_result_hints, "helpful": m.helpful, "at": m.at.isoformat()}
            for m in message_rows(db, session_id)]


def _turn(kind: str, id_: str, role: str, text: str, at: str, *, sources: str | None = None,
          payload: str | None = None, intent: str | None = None, message_id: str | None = None,
          helpful: bool | None = None, feedback_reason: str | None = None) -> dict[str, Any]:
    return {"kind": kind, "id": id_, "role": role, "text": text, "sources": sources, "payload": payload,
            "genSessionId": None, "templateName": None, "at": at, "intent": intent, "messageId": message_id,
            "helpful": helpful, "feedbackReason": feedback_reason}


def _saved_turns(m: QaMessage, *, text: str | None = None, payload: Any = None) -> list[dict[str, Any]]:
    at = m.at.isoformat()
    out = []
    if m.question:          # 后台任务做完加的那条回答没有问题（不画用户的那一句）
        out.append(_turn("qa", f"q{m.id}", "user", m.question, at))
    out.append(_turn("qa", f"a{m.id}", "assistant", (m.answer or "") if text is None else text, at,
                     sources=_json_text(m.sources), payload=for_client(m.payload if payload is None else payload),
                     intent=m.intent, message_id=str(m.id), helpful=m.helpful, feedback_reason=m.feedback_reason))
    return out


def _groups(rows: list[QaMessage]) -> list[list[QaMessage]]:
    """把存下来的回答按「goose 那边的第几问」分组（停下来问用户、答了接着做的几段算同一问）。"""
    groups: list[list[QaMessage]] = []
    last: Any = object()
    for m in rows:
        n = m.payload.get("prompt") if isinstance(m.payload, dict) else None
        if isinstance(n, int) and n == last:
            groups[-1].append(m)
        else:
            groups.append([m])
        last = n if isinstance(n, int) else object()
    return groups


def _merge_cards(replayed: Any, saved: Any) -> list[Any]:
    """一轮回答的卡片：goose 重发的和我们存的合起来。

    goose 重发的是工具当时交出来的原样；用户后来在画图栏里改过的图只存在我们这边（data / rev / savedAt）。
    所以同一张卡（``draft`` 相同）以我们存的为准；goose 那边一张都没有就全用我们存的。"""
    replayed = [a for a in replayed or [] if isinstance(a, dict)]
    saved = [a for a in saved or [] if isinstance(a, dict)]
    if not replayed:
        return saved
    ours = {a["draft"]: a for a in saved if isinstance(a.get("draft"), str) and a["draft"]}
    return [ours.get(a.get("draft"), a) if isinstance(a.get("draft"), str) else a for a in replayed]


# 我们这边才有的（goose 不存）：从存下来的那份带过去
_OURS = ("seconds", "tokens", "level", "interrupted", "truncated", "prompt", "resumed", "unfinished", "wrap", "plan",
         "agents")


def build_timeline(rows: list[QaMessage], replay: list[ReplayTurn] | None, created_at: str) -> list[dict[str, Any]]:
    """一条对话的时间线。

    - ``replay`` 是 goose 重发的历史（聊天内容以它为准）；``rows`` 是我们存的每一轮（编号、反馈、用时、确认卡）。
    - 两边对得上（问的次数一样、每一问的话一样）：正文、步骤、卡片、依据用 goose 的，编号和反馈用我们的；
      中间停下来问过用户的那一问、goose 没留下字的（点了停），按我们存的原样给。
    - 对不上（goose 整理过上下文、数据丢了）：我们存的有就全按我们存的；一条都没存就只按 goose 的。
    - ``replay`` 是 None（goose 这会儿用不了）：按我们存的。
    """
    if replay is None or (not replay and rows):
        return [t for m in rows for t in _saved_turns(m)]
    groups = _groups(rows)
    aligned = len(groups) == len(replay) and all(
        (g[0].question or "").strip() == (r.question or "").strip() for g, r in zip(groups, replay))
    if not aligned:
        if rows:
            return [t for m in rows for t in _saved_turns(m)]
        turns: list[dict[str, Any]] = []
        for i, r in enumerate(replay):
            if r.question:
                turns.append(_turn("qa", f"q-r{i}", "user", r.question, created_at))
            turns.append(_turn("qa", f"a-r{i}", "assistant", r.answer, created_at,
                               payload=json.dumps(r.payload, ensure_ascii=False), intent="assistant"))
        return turns
    turns = []
    for group, r in zip(groups, replay):
        m = group[-1]
        saved = m.payload if isinstance(m.payload, dict) else {}
        if len(group) > 1 or "ask" in saved or (not r.answer and (m.answer or "")):
            turns += [t for row in group for t in _saved_turns(row)]
            continue
        payload = dict(r.payload)
        for k in _OURS:
            if k in saved:
                payload[k] = saved[k]
        for k in ("evidence", "verify"):            # goose 的工具结果里没带依据时，用当时存的
            if k not in payload and k in saved:
                payload[k] = saved[k]
        payload["artifacts"] = _merge_cards(payload.get("artifacts"), saved.get("artifacts"))
        turns += _saved_turns(m, text=r.answer or (m.answer or ""), payload=payload)
    return turns


def timeline_inputs(me: CurrentUser, session_id: uuid.UUID) -> dict[str, Any]:
    """取时间线要用的：对话（核对是本人的）和存下来的每一轮。"""
    with session_scope() as db:
        s = require_session(db, me, session_id)
        rows = message_rows(db, session_id)
        db.expunge_all()
        return {"goose_session_id": s.goose_session_id, "created_at": s.created_at.isoformat(), "rows": rows,
                "local": local_of(s)}


# ── 反馈 ────────────────────────────────────────────────

def feedback(db: Session, me: CurrentUser, message_id: uuid.UUID, helpful: bool, reason: str | None,
             comment: str | None, notify: bool) -> None:
    """有帮助 / 没帮上。旧问答页传的是一句话原因，对不上选项的当成补充说明、原因记「其他」。"""
    m = db.get(QaMessage, message_id)
    if m is None or m.session is None or m.session.user_id != me.id:
        raise ApiError.not_found("NOT_FOUND", "没有这条回答")
    known = reason is not None and reason in FEEDBACK_REASONS
    final_reason = reason if known else (None if helpful else "other")
    text = ((reason if reason is not None and not known else comment) or "").strip()[:500] or None
    m.helpful = helpful
    m.feedback_reason = None if helpful else final_reason
    for fn in _feedback_listeners:
        fn(db, me, m, helpful, final_reason, text, notify)
    db.commit()


# ── 画图栏改图：存回对话里那张卡片 ────────────────────────────

def find_block(db: Session, session_id: uuid.UUID, draft: str) -> tuple[QaMessage, dict[str, Any]] | None:
    """找对话里某张卡片（编号是出卡片那次调用的编号）：返回所在的回答和卡片。"""
    if not draft or not draft.strip() or len(draft) > 120:
        return None
    rows = db.scalars(select(QaMessage).where(QaMessage.session_id == session_id, QaMessage.payload.isnot(None))
                      .order_by(QaMessage.at.desc())).all()
    for m in rows:
        if not isinstance(m.payload, dict):
            continue
        for a in m.payload.get("artifacts") or []:
            if isinstance(a, dict) and a.get("kind") == "block" and a.get("draft") == draft:
                return m, a
    return None


def _rev(card: dict[str, Any]) -> int:
    return card["rev"] if isinstance(card.get("rev"), int) else 1


def save_block(db: Session, me: CurrentUser, session_id: uuid.UUID, draft: str, data: Any, note: str | None) -> int:
    """隔一分钟以上的改动才算新的一版，旧的一版放进 history（最多 30 版）。返回现在的版本号。"""
    from datetime import datetime, timedelta, timezone

    require_session(db, me, session_id)
    if not isinstance(data, dict):
        raise ApiError(400, "BAD_REQUEST", "没有图的数据")
    if len(json.dumps(data, ensure_ascii=False)) > 200_000:
        raise ApiError(400, "BAD_REQUEST", "图太大了，存不下")
    found = find_block(db, session_id, draft)
    if found is None:
        raise ApiError.not_found("NOT_FOUND", "没有这张图")
    m, _ = found
    payload = copy.deepcopy(m.payload)
    card = next(a for a in payload["artifacts"]
                if isinstance(a, dict) and a.get("kind") == "block" and a.get("draft") == draft)
    if str(card.get("block")) != "pid":
        raise ApiError(400, "BAD_REQUEST", "只有管道仪表图能在画图栏里改")
    now = utcnow()
    rev = _rev(card)
    try:
        last = datetime.fromisoformat(str(card.get("savedAt")))
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
    except ValueError:
        last = datetime.min.replace(tzinfo=timezone.utc)
    if now - last > timedelta(minutes=1):
        hist = card.get("history") if isinstance(card.get("history"), list) else []
        hist.append({"rev": rev, "at": now.isoformat(), "note": str(card.get("lastNote") or ""), "data": card.get("data")})
        card["history"] = hist[-30:]
        rev += 1
    card["data"] = data
    card["rev"] = rev
    card["savedAt"] = now.isoformat()
    card["lastNote"] = (note or "")[:120]
    m.payload = payload
    db.commit()
    return rev


def block_history(db: Session, me: CurrentUser, session_id: uuid.UUID, draft: str) -> list[dict[str, Any]]:
    """画图栏的旧版本：新的在前。"""
    require_session(db, me, session_id)
    found = find_block(db, session_id, draft)
    if found is None:
        raise ApiError.not_found("NOT_FOUND", "没有这张图")
    hist = found[1].get("history") if isinstance(found[1].get("history"), list) else []
    return [{"rev": h.get("rev") if isinstance(h.get("rev"), int) else 0, "at": str(h.get("at") or ""),
             "note": str(h.get("note") or ""), "data": h.get("data")}
            for h in reversed(hist) if isinstance(h, dict)]


def count_messages(db: Session, session_id: uuid.UUID) -> int:
    return int(db.scalar(select(func.count()).select_from(QaMessage).where(QaMessage.session_id == session_id)) or 0)
