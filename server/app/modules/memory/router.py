"""个人中心 › 我的记忆（照老后端 MemoriesController）。只管当前登录人自己的。"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, current_user
from app.core.schemas import CamelModel
from app.modules.memory import service

router = APIRouter(prefix="/api/profile/memories")


class Body(CamelModel):
    text: str | None = None
    kind: str | None = None


class EnabledBody(CamelModel):
    enabled: bool


@router.get("")
def mine(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    return service.mine(db, me)


@router.post("")
def add(body: Body, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    return service.add(db, me, body.text, body.kind or "偏好", "manual")


@router.put("/enabled", status_code=204)
def set_enabled(body: EnabledBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    service.set_enabled(db, me, body.enabled)
    return Response(status_code=204)


@router.put("/{memory_id:uuid}", status_code=204)
def update(memory_id: uuid.UUID, body: Body, me: CurrentUser = Depends(current_user),
           db: Session = Depends(get_db)) -> Response:
    service.update(db, me, memory_id, body.text, body.kind or "偏好")
    return Response(status_code=204)


@router.delete("/{memory_id:uuid}", status_code=204)
def delete(memory_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> Response:
    service.delete(db, me, memory_id)
    return Response(status_code=204)


def wire() -> None:
    """接到对话那块上：每一问带上这个人的长期记忆。反复调没关系。"""
    from app.core import runtime_config
    from app.modules.chat import service as chat

    runtime_config.register_defaults({service.KEY_ENABLED: "on", service.KEY_MAX: "50"})
    chat.register_prompt_context(service.prompt_context)


def on_startup(app: Any) -> None:  # noqa: ARG001
    wire()
