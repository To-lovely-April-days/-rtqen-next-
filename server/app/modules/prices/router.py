"""价格库的接口（老系统 PricesController）。地址、字段和老的一样，界面 pages/prices/PricesPage.tsx 直接用。

在页面上查价格、点开某一条都写操作记录；价格数字不写进记录，免得能看记录的人从那里看到价格。
"""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, File, Response, UploadFile
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.prices import service

router = APIRouter(prefix="/api/prices", tags=["prices"])

_READ_LIMIT = 32 * 1024 * 1024


def _log(me: CurrentUser, action: str, table_id: Any, detail: dict[str, Any]) -> None:
    write_audit(action, user=me, target_type="price_table", target_id=table_id, detail=detail)


def _viewer(db: Session, me: CurrentUser, what: str) -> None:
    """没有价格权限的人来看：记一条越权，再拒绝。"""
    if not service.can_view(me):
        db.rollback()
        write_audit("authz.denied", "Denied", user=me, target_type="price_table",
                    detail={"permission": P.PRICE_VIEW, "via": "prices." + what})
        service.require_view(me)


def _manager(db: Session, me: CurrentUser, what: str) -> None:
    if not me.has(P.PRICE_MANAGE):
        db.rollback()
        write_audit("authz.denied", "Denied", user=me, target_type="price_table",
                    detail={"permission": P.PRICE_MANAGE, "via": "prices." + what})
        service.require_manage(me)


def _uuid_or_none(value: str | None, what: str) -> uuid.UUID | None:
    if value is None or not value.strip():
        return None
    try:
        return uuid.UUID(value.strip())
    except ValueError:
        raise ApiError(422, "VALIDATION_ERROR", f"请求内容不对：{what} 编号格式不对") from None


@router.get("")
def overview(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    _viewer(db, me, "overview")
    return service.overview(db, me)


@router.get("/search")
def search(q: str | None = None, table: str | None = None, material: str | None = None, supplier: str | None = None,
           take: int = 50, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    _viewer(db, me, "search")
    table_id = _uuid_or_none(table, "table")   # 界面没选表时传的是空字符串
    hits = service.search(db, me, q, table_id, material, supplier, take)
    db.rollback()
    # 记查的条件、看到几条、涉及哪几张价格表；没填条件就是翻看列表
    _log(me, "price.search", table_id, {"q": q, "material": material, "supplier": supplier, "rows": len(hits),
                                        "tables": list(dict.fromkeys(h["tableName"] for h in hits))[:20]})
    return hits


@router.get("/items/{item_id}/history")
def history(item_id: int, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    _viewer(db, me, "history")
    points = service.history(db, me, item_id)
    hit = next(iter(service.get(db, me, [item_id])), None)
    db.rollback()
    # 点开一条价格：记下是哪张表的哪个物料、哪家供应商。价格数字不写进记录
    _log(me, "price.view", hit["tableId"] if hit else None, {
        "itemId": item_id, "table": hit["tableName"] if hit else None, "name": hit["name"] if hit else None,
        "spec": hit["spec"] if hit else None, "supplier": hit["supplier"] if hit else None})
    return points


@router.post("/upload")
def upload(file: UploadFile = File(...), me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    _manager(db, me, "upload")
    data = file.file.read(_READ_LIMIT + 1)
    return service.upload(db, me, data, file.filename or "")


class ColumnMapBody(CamelModel):
    col: int
    header: str = ""
    field: str
    supplier: str | None = None


class PreviewBody(CamelModel):
    file_key: str
    file_name: str
    table_id: uuid.UUID | None = None
    sheet: str | None = None
    map: list[ColumnMapBody] | None = None
    table_name: str | None = None


class CommitBody(CamelModel):
    file_key: str
    file_name: str
    table_id: uuid.UUID | None = None
    table_name: str | None = None
    description: str | None = None
    sheet: str | None = None
    map: list[ColumnMapBody]
    version_date: date


def _maps(items: list[ColumnMapBody] | None) -> list[dict[str, Any]] | None:
    return None if items is None else [m.model_dump() for m in items]


@router.post("/preview")
def preview(body: PreviewBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    _manager(db, me, "preview")
    return service.preview(db, me, file_key=body.file_key, file_name=body.file_name, table_id=body.table_id,
                           sheet_name=body.sheet, column_map=_maps(body.map), table_name=body.table_name)


@router.post("/commit")
def commit(body: CommitBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    _manager(db, me, "commit")
    table_id = service.commit(db, me, file_key=body.file_key, file_name=body.file_name, version_date=body.version_date,
                              column_map=_maps(body.map), table_id=body.table_id, table_name=body.table_name,
                              description=body.description, sheet_name=body.sheet)
    return {"id": table_id}


@router.delete("/{table_id}", status_code=204)
def delete_table(table_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    _manager(db, me, "delete")
    service.delete_table(db, me, table_id)
    return Response(status_code=204)


# ═══ 启停 ═════════════════════════════════════════════════

def on_startup(app) -> None:  # noqa: ANN001, ARG001
    """把价格库概况接到后台首页、把价格的近况接到首页（见 wiring.py）。"""
    from app.modules.prices import wiring

    wiring.wire()
