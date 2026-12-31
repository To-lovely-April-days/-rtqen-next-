"""首页每天的内容（老系统 Services/HomeService.cs）。每人每天一份放进缓存，「换一批」每天最多 3 次。
候选的正事都按这个人的权限取：资料只看他检索得到的库和密级。

和老系统不一样的地方：
- 价格、项目台账、没填完的文档这三类候选，表不在这块（有的还没做、有的不做了）。别的块用
  ``register_candidates(fn)`` 把自己的候选加进来：``fn(db, me, hay, now) -> [brief.Candidate]``，hay 是这个人的
  记忆和最近问过的话（看哪个物料、哪个客户跟他有关用）。
- 长期记忆同理：``register_memories(fn)``，``fn(db, me) -> [str]``。没人登记就当没有记忆。
- 模型只通过这个人自己的 goose 问（见 lit_tasks/oneshot.py）。现在的界面只用这个接口里的 name，
  问候和正事那两块没有地方显示，所以「让模型写」默认关着（系统设置 ``home.brief_model``，on / off），
  关着时用系统写的平实台词和按顺序取的前 3 件正事，不会为了打开首页去起 goose。
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.db import session_scope
from app.core.deps import CurrentUser
from app.modules.accounts.models import AppUser, Role
from app.modules.accounts.permissions import PermissionKeys
from app.modules.admin_home import logic as usage_logic
from app.modules.admin_home.logic import cn_now
from app.modules.chat.models import QaMessage, QaSession
from app.modules.home import brief, week
from app.modules.home.cache import cache
from app.modules.lit_tasks import oneshot

log = logging.getLogger("rtqen.home")

MAX_REFRESH = 3
CONFIG_OFF_WORK = "home.off_work"
CONFIG_BRIEF_MODEL = "home.brief_model"
CONFIG_MEMORY = "assistant.memory"
# 首页不能干等模型：这么久写不完就先回系统台词和正事，模型在后台接着写，写完放进缓存
WAIT_SECONDS = 3.0
MODEL_SECONDS = 90.0

runtime_config.register_defaults({CONFIG_OFF_WORK: "18:00", CONFIG_BRIEF_MODEL: "off"})

CandidateProvider = Callable[[Session, CurrentUser, list[str], datetime], list[brief.Candidate]]
_candidate_providers: list[CandidateProvider] = []
_memory_providers: list[Callable[[Session, CurrentUser], list[str]]] = []
_in_flight: dict[str, asyncio.Task] = {}


def register_candidates(fn: CandidateProvider) -> None:
    if fn not in _candidate_providers:
        _candidate_providers.append(fn)


def register_memories(fn: Callable[[Session, CurrentUser], list[str]]) -> None:
    if fn not in _memory_providers:
        _memory_providers.append(fn)


def mentioned(text: str | None, hay: list[str]) -> bool:
    """这个词（客户名、物料名）在他的记忆或最近问过的话里出现过。"""
    return bool(text) and len(text) >= 2 and any(text.lower() in h.lower() for h in hay)


def _on(value: str) -> bool:
    return value.strip().lower() in ("on", "true")


def _memory_module(db: Session, me: CurrentUser) -> list[str]:
    """记忆那块（app/modules/memory）装了就直接读它的；没装就是空的。"""
    try:
        from app.modules.memory import service as memory
    except ImportError:
        return []
    if not memory.active(db, me):
        return []
    return [str(getattr(m, "text", "") or "") for m in memory.rows(db, me)]


def memories_of(db: Session, me: CurrentUser, limit: int = 10) -> list[str]:
    """这个人的长期记忆（后台整体关了、或本人关了，都不读）。"""
    if not _on(runtime_config.get_str(db, CONFIG_MEMORY, "on")):
        return []
    if db.scalar(select(AppUser.memory_off).where(AppUser.id == me.id)):
        return []
    out: list[str] = []
    for fn in [_memory_module, *_memory_providers]:
        try:
            out += [m for m in fn(db, me) if m]
        except Exception:  # noqa: BLE001
            log.exception("首页：取记忆出错")
    return out[:limit]


# ── 资料库今天新增、这周我做成了 ────────────────────────────

def _docs_visible_to_company(me: CurrentUser):
    from app.modules.documents.models import KnowledgeBase

    return or_(KnowledgeBase.company_id.is_(None), KnowledgeBase.company_id == me.company_id)


def docs_today(db: Session, me: CurrentUser) -> int:
    """对话首页右上角「资料库今天新增 N 份」：今天（北京时间）入库的资料（审核通过的），缓存 10 分钟。"""
    from app.modules.documents.enums import DocVisibility, ReviewStatus
    from app.modules.documents.models import Document, KnowledgeBase

    now = cn_now()
    key = f"home-docs-today:{me.company_id}:{now.date().isoformat()}"
    hit = cache.get(key)
    if hit is not None:
        return hit
    since = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    n = int(db.scalar(select(func.count()).select_from(Document).join(KnowledgeBase, KnowledgeBase.id == Document.kb_id)
                      .where(Document.uploaded_at >= since, Document.review == ReviewStatus.APPROVED,
                             Document.visibility != DocVisibility.OWNER,     # 各人没分享的不算进公司资料库
                             _docs_visible_to_company(me))) or 0)
    cache.set(key, n, 600)
    return n


def _made_files(db: Session, me: CurrentUser, since: datetime) -> list[str]:
    """这周做好的文件各在哪条对话里（工具那块的 tool_made_file；那块没装就是空的）。"""
    try:
        from app.tools.models import ToolMadeFile
    except ImportError:
        return []
    return [str(s) for s in db.scalars(select(ToolMadeFile.session_id).where(
        ToolMadeFile.user_id == me.id, ToolMadeFile.created_at >= since))]


def this_week(db: Session, me: CurrentUser, now: datetime | None = None) -> dict[str, Any]:
    """周五的「这周我做成了」。show=false 时首页不出这张卡。"""
    now = now or cn_now()
    start = week.week_start(now)
    none = {"show": False, "from": start.date().isoformat(), "to": now.date().isoformat(), "questions": 0, "files": 0,
            "lookups": 0, "hardest": None}
    if not week.show_on(now):
        return none
    key = f"home-week:{me.id}:{now.strftime('%Y-%m-%d-%H')}"
    hit = cache.get(key)
    if hit is not None:
        return hit
    since = start.astimezone(timezone.utc)
    msgs = db.execute(select(QaMessage.session_id, QaMessage.payload).join(QaSession, QaSession.id == QaMessage.session_id)
                      .where(QaSession.user_id == me.id, QaMessage.at >= since)).all()
    if len(msgs) < week.MIN_QUESTIONS:
        result = none
    else:
        made = _made_files(db, me, since)
        rounds: dict[uuid.UUID, int] = {}
        for sid, _ in msgs:
            rounds[sid] = rounds.get(sid, 0) + 1
        titles = dict(db.execute(select(QaSession.id, QaSession.title).where(QaSession.id.in_(list(rounds)))).all())
        hardest = week.hardest_of((titles.get(sid) or "一个对话", n, sum(1 for f in made if f == str(sid)))
                                  for sid, n in rounds.items())
        result = {**none, "show": True, "questions": len(msgs), "files": len(made),
                  "lookups": sum(usage_logic.lookups(p) for _, p in msgs), "hardest": hardest}
    cache.set(key, result, 3600)
    return result


# ── 今天的内容 ───────────────────────────────────────────

def _doc_candidates(db: Session, me: CurrentUser, hay: list[str], now: datetime) -> list[brief.Candidate]:
    """资料库新入库：只算他检索得到的库和密级；只给别的部门看的，名字也不露。"""
    if not (me.has(PermissionKeys.QA_INTERNAL) or me.has(PermissionKeys.QA_PUBLIC)):
        return []
    from app.modules.documents.access import tier_scope, viewer_of, visible_clause
    from app.modules.documents.enums import KbTier, ParseStatus, ReviewStatus
    from app.modules.documents.models import DocMetadata, Document, KnowledgeBase

    since = (now - timedelta(days=7)).astimezone(timezone.utc)
    rows = db.execute(
        select(Document.title, DocMetadata.customer_name, DocMetadata.doc_category)
        .join(KnowledgeBase, KnowledgeBase.id == Document.kb_id)
        .outerjoin(DocMetadata, DocMetadata.document_id == Document.id)
        .where(Document.uploaded_at >= since, Document.is_withdrawn.is_(False), Document.deleted_at.is_(None),
               Document.parse_status == ParseStatus.PARSED, Document.review == ReviewStatus.APPROVED,
               Document.classification.in_(list(me.classifications)), KnowledgeBase.is_active.is_(True),
               KnowledgeBase.tier.in_(tier_scope(me)), visible_clause(viewer_of(db, me)),
               or_(KnowledgeBase.tier == KbTier.SHARED, KnowledgeBase.company_id == me.company_id))
        .order_by(Document.uploaded_at.desc()).limit(30)).all()
    out: list[brief.Candidate] = []
    mine = [r for r in rows if r[1] and len(r[1]) >= 2 and mentioned(r[1], hay)][:2]
    i = 0
    for title, customer, category in mine:
        i += 1
        out.append(brief.Candidate(f"D{i}", "doc", "📄", "新文件", "info",
                                   f"资料库新入库《{title}》（{category}，客户 {customer}），他在跟这个客户",
                                   f"{customer} 有新文件：{title}", category or "新入库", "看看",
                                   f"《{title}》主要讲了什么？跟以前的版本比有什么变化？"))
    if len(rows) > len(mine):
        i += 1
        some = "、".join(f"《{r[0]}》" for r in rows[:4])
        out.append(brief.Candidate(f"D{i}", "docs", "📚", f"{len(rows)} 份", "info",
                                   f"近 7 天资料库新入库 {len(rows)} 份，比如：{some}",
                                   f"资料库这周新增 {len(rows)} 份", "、".join(r[0] for r in rows[:2]), "看看",
                                   "资料库这周新入库了哪些文件？挑跟我工作有关的说说"))
    return out


def candidates(db: Session, me: CurrentUser, hay: list[str], now: datetime) -> list[brief.Candidate]:
    out: list[brief.Candidate] = []
    for fn in [*_candidate_providers, _doc_candidates]:
        try:
            out += list(fn(db, me, hay, now) or [])
        except Exception:  # noqa: BLE001 一类候选取不到不耽误别的
            log.exception("首页：取近况失败（%s）", getattr(fn, "__name__", fn))
    return out


def today_inputs(me: CurrentUser, refresh: bool) -> dict[str, Any]:
    """打开首页时在库里要查的东西（一次查完；后台让模型写的时候没有请求里的数据库会话）。"""
    now = cn_now()
    day = now.strftime("%Y%m%d")
    from app.modules.documents.access import scope_mark

    with session_scope() as db:
        row = db.execute(select(AppUser.display_name, AppUser.department, AppUser.memory_off, Role.name)
                         .outerjoin(Role, Role.id == AppUser.role_id).where(AppUser.id == me.id)).first()
        memory_off = (not _on(runtime_config.get_str(db, CONFIG_MEMORY, "on"))) or bool(row and row[2])
        # 记忆的开关变了，首页那份（按记忆推荐的）也换一份
        key = f"home:{me.id}:{day}:{'m0' if memory_off else 'm1'}:{scope_mark(db)}"
        rkey = f"home-refresh:{me.id}:{day}"
        used = cache.get(rkey) or 0
        if refresh and used < MAX_REFRESH:
            cache.remove(key)
            used += 1
            midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            cache.set(rkey, used, (midnight - now).total_seconds())
        name = (row[0] if row else None) or me.username
        recent = list(db.scalars(select(QaSession.title).where(QaSession.user_id == me.id, QaSession.hidden_at.is_(None))
                                 .order_by(QaSession.updated_at.desc()).limit(6)))
        result = cache.get(key)
        ctx = None
        if result is None:
            mems = [] if memory_off else memories_of(db, me)
            ctx = brief.Context(name, (row[3] if row else None) or me.role_code, row[1] if row else None, now, mems,
                                recent, candidates(db, me, mems + recent, now), 0)
        return {"now": now, "key": key, "name": name, "recent": recent, "used": used, "result": result, "ctx": ctx,
                "off_work": runtime_config.get_str(db, CONFIG_OFF_WORK, "18:00").strip(),
                "use_model": _on(runtime_config.get_str(db, CONFIG_BRIEF_MODEL, "off"))}


def _until_midnight(now: datetime) -> float:
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60.0, (midnight - now).total_seconds())


async def _generate(user_id: uuid.UUID, ctx: brief.Context, key: str, now: datetime) -> brief.Result:
    """后台写今天的内容，写完放缓存。用户关了页面也写完，下次来直接取。"""
    try:
        raw = await oneshot.ask_model(user_id, brief.prompt(ctx), timeout=MODEL_SECONDS)
        result = brief.parse(raw, ctx)
        if not result.generated:
            log.warning("首页：模型写的内容解析不了，用系统台词（%s 字，结尾：%s）", len(raw), raw[-80:])
    except oneshot.ModelError as e:
        log.info("首页：模型没写成，用系统台词（%s）", e)
        result = brief.fallback(ctx)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("首页：生成出错，用系统台词")
        result = brief.fallback(ctx)
    finally:
        _in_flight.pop(key, None)
    # 模型没写成的只缓存 10 分钟，过一会再试
    cache.set(key, result, _until_midnight(now) if result.generated else 600)
    return result


async def today(me: CurrentUser, refresh: bool) -> dict[str, Any]:
    """refresh=True 是「换一批」，每天最多 3 次。"""
    got = await asyncio.to_thread(today_inputs, me, refresh)
    now, key, ctx = got["now"], got["key"], got["ctx"]
    result: brief.Result | None = got["result"]
    pending = False
    if result is None:
        if not got["use_model"]:
            result = brief.fallback(ctx)
            cache.set(key, result, 600)
        else:
            task = _in_flight.get(key)
            if task is None or task.done():
                task = asyncio.ensure_future(_generate(me.id, ctx, key, now))
                _in_flight[key] = task
            done, _ = await asyncio.wait({task}, timeout=WAIT_SECONDS)
            if done and not task.cancelled() and task.exception() is None:
                result = task.result()
            else:
                result, pending = brief.fallback(ctx), True
    return {
        "name": got["name"], "date": now.strftime("%Y-%m-%d"),
        "lines": {k: {"title": v.title, "sub": v.sub} for k, v in result.lines.items()},
        "work": [{"id": w.id, "emoji": w.emoji, "title": w.title, "badge": w.badge, "tone": w.tone, "detail": w.detail,
                  "action": w.action, "prompt": w.prompt} for w in result.work],
        "recent": got["recent"][:4], "offWork": got["off_work"], "refreshLeft": max(0, MAX_REFRESH - got["used"]),
        "generated": result.generated, "pending": pending,
    }
