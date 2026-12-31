"""后台「自我改进」的接口（老系统 EvolveController）：和「回答质量」同一个权限（corpus.manage），只看本公司的。"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.beijing import beijing_now
from app.core.db import get_db
from app.core.deps import CurrentUser, require_permission
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys
from app.modules.evolve import overlay, service, worker

log = logging.getLogger("rtqen.evolve")
router = APIRouter(prefix="/api/evolve", tags=["evolve"])
_manage = require_permission(PermissionKeys.CORPUS_MANAGE)


class ChangeBody(CamelModel):
    """能改的只有内容；改的是哪个技能、记在谁那里不认网页传来的。"""

    value: str | None = None
    aliases: list[str] | None = None
    add: str | None = None
    text: str | None = None
    kind: str | None = None


class RetestBody(CamelModel):
    change: ChangeBody | None = None
    expect_doc: str | None = None
    expect_point: str | None = None


class SettingsBody(CamelModel):
    auto: str | None = None
    nightly: str | None = None


@router.get("/overview")
def overview(days: int = Query(30), me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, Any]:
    return service.overview(db, me, max(1, min(3650, days)), worker.doing(me.company_id))


@router.get("/history")
def history(me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    return service.history(db, me)


@router.get("/items/{item_id:uuid}")
def item(item_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, Any]:
    return service.item(db, me, item_id, worker.doing(me.company_id))


@router.post("/propose")
def propose(me: CurrentUser = Depends(_manage)) -> dict[str, bool]:
    """现在找一遍改法（平时每晚 03:00 自动找）。"""
    worker.request_propose(me.company_id, me.id)
    service.log("evolve.propose", me)
    return {"queued": True}


@router.post("/items/{item_id:uuid}/test")
def retest(item_id: uuid.UUID, body: RetestBody | None = None, me: CurrentUser = Depends(_manage),
           db: Session = Depends(get_db)) -> dict[str, str]:
    body = body or RetestBody()
    out = service.retest(db, me, item_id, body.change.model_dump() if body.change else None, body.expect_doc,
                         body.expect_point)
    worker.worker.kick()
    return out


@router.post("/items/{item_id:uuid}/adopt")
def adopt(item_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, str]:
    return service.adopt(db, me, item_id)


@router.post("/items/{item_id:uuid}/reject")
def reject(item_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, str]:
    return service.reject(db, me, item_id)


@router.post("/items/{item_id:uuid}/revert")
def revert(item_id: uuid.UUID, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, str]:
    return service.revert(db, me, item_id)


@router.post("/accept-suggested")
def accept_suggested(me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, Any]:
    return service.accept_suggested(db, me)


@router.put("/settings")
def settings(body: SettingsBody, me: CurrentUser = Depends(_manage), db: Session = Depends(get_db)) -> dict[str, Any]:
    return service.save_settings(db, me, body.auto, body.nightly)


# ── 意图识别小模型：没有这个小模型了 ────────────────────────────

@router.get("/intent-data")
def intent_data(me: CurrentUser = Depends(_manage)) -> dict[str, Any]:  # noqa: ARG001
    return service.intent_summary()


@router.get("/intent-data/export")
def intent_export(me: CurrentUser = Depends(_manage)) -> Response:
    """一条例子都没有；文件里只有一行说明（界面上没有例子时导出按钮是灰的，点不到）。"""
    write_audit("evolve.intent_export", user=me, detail={"rows": 0})
    line = json.dumps({"examples": 0, "message": service.INTENT_GONE}, ensure_ascii=False) + "\n"
    return Response(content=line.encode("utf-8"), media_type="application/x-ndjson", headers={
        "Content-Disposition": f'attachment; filename="intent-examples-{beijing_now():%Y%m%d}.jsonl"'})


# ── 启停 ────────────────────────────────────────────────

async def on_startup(app: Any) -> None:  # noqa: ARG001
    overlay.wire()
    worker.reset()
    try:
        worker.fail_unfinished()
    except Exception:  # noqa: BLE001
        log.exception("自我改进：启动时清理没试完的改法失败")
    worker.worker.start()
    worker.nightly.start()


async def on_shutdown(app: Any) -> None:  # noqa: ARG001
    await worker.nightly.stop()
    await worker.worker.stop()
