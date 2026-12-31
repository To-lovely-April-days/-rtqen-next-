"""后台「国家目录」的接口（老系统 HazardDataController）。整组都要 template.manage。"""
from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.core.db import get_db, session_scope
from app.core.deps import CurrentUser, require_permission
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.hazard import service

log = logging.getLogger("rtqen.hazard")

router = APIRouter(prefix="/api/hazard-data", tags=["hazard-data"])
_manager = require_permission(P.TEMPLATE_MANAGE)


def _db(db: Session = Depends(get_db)) -> Session:
    service.ensure_loaded(db)
    return db


@router.get("/meta")
def meta(me: CurrentUser = Depends(_manager), db: Session = Depends(_db)):
    return service.meta(db)


@router.get("/processes")
def processes(me: CurrentUser = Depends(_manager), db: Session = Depends(_db)):
    return service.processes(db)


class ProcessBody(CamelModel):
    reaction_type: str | None = None
    monitor_units: str | None = None
    intro: str | None = None
    hazards: str | None = None
    typical: str | None = None
    params: str | None = None
    requirements: str | None = None
    controls: str | None = None


@router.put("/processes/{process_id}", status_code=204)
def edit_process(process_id: uuid.UUID, body: ProcessBody, me: CurrentUser = Depends(_manager), db: Session = Depends(_db)):
    service.edit_process(db, me, process_id, body.model_dump())
    return Response(status_code=204)


@router.post("/processes/{process_id}/reset", status_code=204)
def reset_process(process_id: uuid.UUID, me: CurrentUser = Depends(_manager), db: Session = Depends(_db)):
    """恢复成系统自带的原文（以后系统更新也会跟着更新）。"""
    service.reset_process(db, me, process_id)
    return Response(status_code=204)


@router.get("/chemicals")
def chemicals(q: str | None = None, page: int = 1, me: CurrentUser = Depends(_manager), db: Session = Depends(_db)):
    return service.chemicals(db, q, page)


class ChemicalBody(CamelModel):
    name: str | None = None
    aliases: str | None = None
    cas: str | None = None
    classes: str | None = None
    toxic: bool = False


@router.put("/chemicals/{chemical_id}", status_code=204)
def edit_chemical(chemical_id: uuid.UUID, body: ChemicalBody, me: CurrentUser = Depends(_manager),
                  db: Session = Depends(_db)):
    service.edit_chemical(db, me, chemical_id, name=body.name, aliases=body.aliases, cas=body.cas, classes=body.classes,
                          toxic=body.toxic)
    return Response(status_code=204)


@router.get("/controlled")
def controlled(me: CurrentUser = Depends(_manager), db: Session = Depends(_db)):
    return service.controlled(db)


# ═══ 启停 ═════════════════════════════════════════════════

def on_startup(app) -> None:  # noqa: ANN001
    """启动时把自带的目录放进库里（没有的补上，没人改过的跟着这版更新）。出错只记日志，不挡启动。"""
    try:
        with session_scope() as db:
            service.ensure_data(db)
    except Exception:  # noqa: BLE001
        log.exception("国家目录没放进库里；打开后台「国家目录」时会再试一次")
