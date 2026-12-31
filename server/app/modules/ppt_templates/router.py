"""PPT 模板库的接口。员工：能选的模板和缩略图。管理员（后台「PPT 模板」）：看全部、上传（要写来源和许可，
不许转发的网站拦下）、停用、改名改标签、导入系统自带的、重新分析、删除。

``app/tools/router.py`` 里早先有一份同地址的只读接口；各块的接口先挂，所以走的是这里的。
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, File, Form, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import get_db, new_id, utcnow
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.errors import ApiError
from app.core.schemas import CamelModel
from app.modules.documents.storage import get_storage
from app.modules.ppt_templates import service, worker
from app.modules.ppt_templates.models import PptTemplate
from app.tools import files, ppt

log = logging.getLogger("rtqen.ppt_templates")

router = APIRouter(prefix="/api/ppt-templates")
_admin = require_permission("template.manage")
MAX_FILE = 30 * 1024 * 1024
_CACHE = {"Cache-Control": "private, max-age=86400"}


def on_startup(_: FastAPI) -> None:
    if not service.wire_make_ppt():
        log.warning("make_ppt 还没有登记模板清单的口（app.tools.ppt.register_templates）："
                    "助手做 PPT 时用不了上传的模板，停用的模板也还会被用到")
    worker.start()


def on_shutdown(_: FastAPI) -> None:
    worker.stop()
    service.unwire_make_ppt()


def _find(db: Session, template_id: uuid.UUID) -> PptTemplate:
    row = db.get(PptTemplate, template_id)
    if row is None:
        raise ApiError.not_found("NOT_FOUND", "找不到这套模板")
    return row


def _bad(code: str, message: str) -> ApiError:
    return ApiError(400, code, message)


@router.get("")
def list_templates(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """能选的模板。这个人不能让助手做 PPT（后台没开、角色不能用、外部客户）：不给选。"""
    if "pptx" not in files.file_kinds(db, me):
        return []
    # 只列 make_ppt 真的认得的，免得选了一套、做出来却是别的样子
    known = {t.id for t in ppt.templates(db)}
    return [{"id": u.template.id, "name": u.template.name, "tags": service.split_tags(u.template.tags), "slides": u.slides,
             "types": service.type_labels(u.page_types), "previews": u.previews, "license": u.template.license}
            for u in service.usable(db) if u.template.id in known]


@router.get("/admin")
def admin_list(me: CurrentUser = Depends(_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = service.all_rows(db)
    ready = {t.slug for t in rows if t.built_in and t.status == "ready"}
    built_ins = service.built_ins(db)
    return {
        "items": [{"id": t.id, "name": t.name, "tags": service.split_tags(t.tags), "builtIn": t.built_in, "enabled": t.enabled,
                   "source": t.source, "license": t.license, "credit": t.credit, "slides": t.slides, "previews": t.previews,
                   "size": t.size, "types": service.split_tags(t.page_types), "status": t.status, "problem": t.problem,
                   "createdAt": t.created_at} for t in rows],
        "builtInTotal": len(built_ins), "builtInMissing": sum(1 for b in built_ins if b.slug not in ready),
        "licenses": service.LICENSES, "allTypes": [{"code": c, "label": ppt.TYPE_LABELS[c]} for c in ppt.TYPES],
    }


@router.get("/{template_id:uuid}/preview/{n:int}")
def preview(template_id: uuid.UUID, n: int, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)) -> FileResponse:
    """缩略图（第 n 页）。还没导入的自带模板先给目录里带的封面。"""
    row = db.get(PptTemplate, template_id)
    if row is not None and 1 <= n <= (row.previews or 0):
        storage, key = get_storage(), service.preview_key(row.id, n)
        if storage.exists(key):
            return FileResponse(storage.path(key), media_type="image/jpeg", headers=_CACHE)
    if n == 1 and (row is None or not row.previews) and (cover := service.cover_of(db, template_id)) is not None:
        return FileResponse(cover, media_type="image/png" if cover.suffix.lower() == ".png" else "image/jpeg", headers=_CACHE)
    raise ApiError.not_found("NOT_FOUND", "没有这一页")


@router.post("/admin/import", status_code=202)
def admin_import(me: CurrentUser = Depends(_admin)) -> dict[str, bool]:
    worker.import_now()
    return {"started": True}


@router.post("/admin/upload")
def admin_upload(file: UploadFile | None = File(default=None), name: str = Form(default=""), tags: str = Form(default=""),
                 source: str = Form(default=""), license: str = Form(default=""), credit: str = Form(default=""),  # noqa: A002
                 me: CurrentUser = Depends(_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    data = file.file.read(MAX_FILE + 1) if file is not None else b""
    if file is None or not data:
        raise _bad("NO_FILE", "没有文件")
    if not (file.filename or "").lower().endswith(".pptx"):
        raise _bad("BAD_TYPE", "只收 .pptx（.potx 模板先在 PowerPoint 里另存为 .pptx）")
    if len(data) > MAX_FILE:
        raise _bad("TOO_LARGE", "超过 30 MB：先把里面的图片压缩一下")
    name, source, credit = name.strip(), source.strip(), credit.strip()
    if not name:
        raise _bad("NO_NAME", "写个名字")
    if not source:
        raise _bad("NO_SOURCE", "写清楚从哪下载的（网址），公司自己做的写「公司自有」")
    if license not in service.LICENSES:
        raise _bad("BAD_LICENSE", f"许可只能是：{'、'.join(service.LICENSES)}。别的许可（只许个人用、不许转发）不能放进模板库")
    site = service.blocked(source, runtime_config.get_str(db, service.CONFIG_BLOCKED, service.DEFAULT_BLOCKED))
    if site is not None:
        raise _bad("BLOCKED_SOURCE", f"{site} 的模板只许自己用，不许放进共享的模板库。可以自己下载了用，不能上传到这里")
    if license.startswith("CC BY") and not credit:
        raise _bad("NO_CREDIT", "CC BY 许可要求署名：写一行署名（如「Presentation template by 某某」），做出来的 PPT 最后一页会带上")
    row = PptTemplate(id=new_id(), slug="u-" + new_id().hex[:12], name=name[:60], tags=service.clean_tags([tags]), built_in=False,
                      enabled=True, source=source[:500], license=license, credit=credit[:200] or None, slides=0, page_types="",
                      previews=0, created_at=utcnow(), created_by_id=me.id)
    try:
        try:
            service.prepare(db, row, data)      # 分析、转图要半分钟，都弄完才写进库
        except service.SandboxDown:
            pass                                # 收下来，标着用不了；沙箱好了点「重新分析」
        db.add(row)
        db.commit()
    except Exception:
        db.rollback()
        service.drop_files(get_storage(), row)
        raise
    write_audit("ppt.template.upload", "Success" if row.status == "ready" else "Failed", user=me, target_type="ppt_template",
                target_id=row.id, detail={"name": row.name, "source": row.source, "license": row.license,
                                          "status": row.status, "problem": row.problem})
    return _result(row)


def _result(row: PptTemplate) -> dict[str, Any]:
    return {"id": row.id, "status": row.status, "problem": row.problem, "slides": row.slides,
            "types": service.type_labels(row.page_types)}


class PatchBody(CamelModel):
    enabled: bool | None = None
    name: str | None = None
    tags: list[str] | None = None


@router.patch("/admin/{template_id:uuid}")
def admin_patch(template_id: uuid.UUID, body: PatchBody, me: CurrentUser = Depends(_admin),
                db: Session = Depends(get_db)) -> dict[str, Any]:
    row = _find(db, template_id)
    if body.enabled is not None:
        row.enabled = body.enabled
    if body.name and body.name.strip():
        row.name = body.name.strip()[:60]
    if body.tags is not None:
        row.tags = service.clean_tags(body.tags)
    db.commit()
    write_audit("ppt.template.edit", user=me, target_type="ppt_template", target_id=row.id,
                detail={"name": row.name, "enabled": row.enabled, "tags": row.tags})
    return {"id": row.id, "enabled": row.enabled, "name": row.name, "tags": service.split_tags(row.tags)}


@router.post("/admin/{template_id:uuid}/reanalyze")
def admin_reanalyze(template_id: uuid.UUID, me: CurrentUser = Depends(_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    """重新分析（换了分析规则、或上次沙箱没连上）。自由设计和自带主题没有可分析的文件，重做一遍样页。"""
    row = _find(db, template_id)
    own = service.own_of(row)
    storage = get_storage()
    try:
        if own is not None:
            service.prepare_own(db, row, own)
        elif row.file_key and storage.exists(row.file_key):
            service.prepare(db, row, storage.read(row.file_key))
        else:
            raise ApiError.not_found("NOT_FOUND", "找不到这套模板的文件")
        db.commit()
    except service.SandboxDown:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise ApiError.not_found("NOT_FOUND", "这套模板刚被删掉了") from None
    return _result(row)


@router.delete("/admin/{template_id:uuid}", status_code=204)
def admin_delete(template_id: uuid.UUID, me: CurrentUser = Depends(_admin), db: Session = Depends(get_db)) -> Response:
    """删掉上传的模板；系统自带的只能停用（删了下次启动又会导入）。"""
    row = _find(db, template_id)
    if row.built_in:
        raise _bad("BUILT_IN", "系统自带的模板只能停用")
    db.delete(row)
    db.commit()
    service.drop_files(get_storage(), row)
    write_audit("ppt.template.delete", user=me, target_type="ppt_template", target_id=template_id, detail={"name": row.name})
    return Response(status_code=204)
