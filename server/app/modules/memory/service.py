"""长期记忆（照老系统 MemoryService）。所有读写都按当前用户过滤——别人的记忆按「不存在」处理。
操作记录只记动作，不记内容。

给做工具的人（remember / forget 两个工具）用的：

    from app.modules.memory import service as memory

    memory.active(db, me) -> bool                      # 系统开着、本人也没关：才给这两个工具，才往提示里带记忆
    memory.remember(db, me, "报价一律按含税价写", "偏好") -> dict     # 对话里记一条（source = chat）；不合规矩抛 422 的 ApiError
    memory.forget(db, me, "M2") -> bool                # 按提示里的编号（M1、M2……）或记忆的 id 删一条
    memory.numbered(db, me) -> [(编号, 行)]              # 提示里的编号对的是哪一条

系统设置：``assistant.memory``（on/off，默认 on）、``assistant.memory_max``（每人最多几条，默认 50，5 到 500）。
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.accounts.models import AppUser
from app.modules.memory import guard
from app.modules.memory.models import UserMemory

KEY_ENABLED = "assistant.memory"
KEY_MAX = "assistant.memory_max"


def global_on(db: Session) -> bool:
    return runtime_config.get_str(db, KEY_ENABLED, "on").strip().lower() in ("on", "true")


def max_items(db: Session) -> int:
    return max(5, min(500, runtime_config.get_int(db, KEY_MAX, 50)))


def _off(db: Session, me: CurrentUser) -> bool:
    return bool(db.scalar(select(AppUser.memory_off).where(AppUser.id == me.id)))


def active(db: Session, me: CurrentUser) -> bool:
    """系统开着，本人也没关。"""
    return global_on(db) and not _off(db, me)


def row_view(m: UserMemory) -> dict[str, Any]:
    return {"id": str(m.id), "kind": m.kind, "text": m.text, "source": m.source,
            "createdAt": m.created_at.isoformat(), "updatedAt": m.updated_at.isoformat()}


def rows(db: Session, me: CurrentUser) -> list[UserMemory]:
    return list(db.scalars(select(UserMemory).where(UserMemory.user_id == me.id)
                           .order_by(UserMemory.created_at, UserMemory.id)).all())


def mine(db: Session, me: CurrentUser) -> dict[str, Any]:
    """个人中心「我的记忆」那一页要的全部。"""
    return {"globalOn": global_on(db), "enabled": not _off(db, me), "max": max_items(db),
            "items": [row_view(m) for m in rows(db, me)]}


def _log(action: str, me: CurrentUser, memory_id: uuid.UUID | None) -> None:
    write_audit(action, user=me, target_type="memory", target_id=memory_id)


def add(db: Session, me: CurrentUser, text: str | None, kind: str | None, source: str = "manual") -> dict[str, Any]:
    text = (text or "").strip()
    why = guard.reject(text)
    if why is not None:
        raise ApiError.rule("MEMORY_REJECTED", why)
    count = db.scalar(select(func.count()).select_from(UserMemory).where(UserMemory.user_id == me.id)) or 0
    if count >= max_items(db):
        raise ApiError.rule("MEMORY_FULL", "记忆已经满了，先删掉几条不用的")
    # 一模一样的已经记过就不重复记
    same = db.scalar(select(UserMemory).where(UserMemory.user_id == me.id, UserMemory.text == text))
    if same is not None:
        return row_view(same)
    now = utcnow()
    m = UserMemory(id=new_id(), user_id=me.id, kind=guard.normalize_kind(kind), text=text,
                   source="manual" if source == "manual" else "chat", created_at=now, updated_at=now)
    db.add(m)
    db.commit()
    _log("memory.add", me, m.id)
    return row_view(m)


def update(db: Session, me: CurrentUser, memory_id: uuid.UUID, text: str | None, kind: str | None) -> None:
    text = (text or "").strip()
    why = guard.reject(text)
    if why is not None:
        raise ApiError.rule("MEMORY_REJECTED", why)
    m = db.get(UserMemory, memory_id)
    if m is None or m.user_id != me.id:
        raise ApiError.rule("MEMORY_NOT_FOUND", "这条记忆不存在")
    m.text = text
    m.kind = guard.normalize_kind(kind)
    m.updated_at = utcnow()
    db.commit()
    _log("memory.update", me, memory_id)


def delete(db: Session, me: CurrentUser, memory_id: uuid.UUID) -> bool:
    """删一条；本来就没有（或不是本人的）不报错，返回 False。"""
    m = db.get(UserMemory, memory_id)
    if m is None or m.user_id != me.id:
        return False
    db.delete(m)
    db.commit()
    _log("memory.delete", me, memory_id)
    return True


def set_enabled(db: Session, me: CurrentUser, enabled: bool) -> None:
    u = db.get(AppUser, me.id)
    if u is None:
        raise ApiError.not_found("NOT_FOUND", "账号不存在")
    u.memory_off = not enabled
    db.commit()
    _log("memory.enable" if enabled else "memory.disable", me, None)


def stats(db: Session, company_id: uuid.UUID) -> tuple[int, int]:
    """后台只看条数：（几个人记了, 一共几条）。"""
    users = select(AppUser.id).where(AppUser.company_id == company_id)
    q = select(func.count(func.distinct(UserMemory.user_id)), func.count()).where(UserMemory.user_id.in_(users))
    people, total = db.execute(q).one()
    return int(people or 0), int(total or 0)


# ── 对话里用 ─────────────────────────────────────────────

def numbered(db: Session, me: CurrentUser) -> list[tuple[str, UserMemory]]:
    """提示里的编号（M1、M2……，按记下的先后）对的是哪一条。"""
    return [(f"M{i}", m) for i, m in enumerate(rows(db, me), start=1)]


def remember(db: Session, me: CurrentUser, text: str, kind: str | None = None) -> dict[str, Any]:
    """对话里助手记一条。本人或系统关了记忆的不记（抛 422）。"""
    if not active(db, me):
        raise ApiError.rule("MEMORY_OFF", "长期记忆没有开，记不了")
    return add(db, me, text, kind, "chat")


def forget(db: Session, me: CurrentUser, ref: str) -> bool:
    """按提示里的编号（M2）或记忆的 id 删一条。找不到返回 False。"""
    ref = (ref or "").strip()
    target: UserMemory | None = None
    if ref[:1] in ("M", "m") and ref[1:].isdigit():
        target = dict(numbered(db, me)).get(f"M{int(ref[1:])}")
    else:
        try:
            target = db.get(UserMemory, uuid.UUID(ref))
        except ValueError:
            target = None
    if target is None or target.user_id != me.id:
        return False
    return delete(db, me, target.id)


def prompt_context(db: Session, me: CurrentUser, session: Any, body: dict[str, Any]) -> str | None:  # noqa: ARG001
    """每一问发给模型之前，把这个人的长期记忆带上（话照老系统的系统提示词）。"""
    if not active(db, me):
        return None
    items = numbered(db, me)
    if not items:
        return None
    lines = ["关于提问人，你之前记下的（长期记忆；回答时照着做，过时了就用 forget 删掉）："]
    lines += [f"- {no} [{m.kind}] {m.text}" for no, m in items]
    return "\n".join(lines)
