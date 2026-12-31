"""资料夹和共享库同步的接口。地址、字段、报错代号照老后端（DriveController / SyncController）。

- /api/drive/*        资料夹（corpus.upload）：网页「文件」页和桌面端同步用的都是这一套
- /api/sync/shared    共享库同步：总部导出（节点令牌，不走登录）、公司拉取（kb.manage）

桌面端（老系统 client/internal/filesync/api.go）认死的东西，这里一样不能动：
  GET    /api/drive/people                → {me:{id,name}, autoApprove, approverName}
  GET    /api/drive/{我的编号}/folders     → [{id, parentId, name, files}]
  GET    /api/drive/{我的编号}/items?folderId=  → {files:[{id, folderId, fileName, fileSize, version}]}
  POST   /api/drive/folders {name, parentId?}   → {id, parentId, name, files}
  DELETE /api/drive/folders/{id}
  POST   /api/drive/files（表单：file、folderId?、replaceId?）→ {id, folderId, fileName, fileSize, version}
  PATCH  /api/drive/files/{id} {name, folderId | toRoot:true}
  DELETE /api/drive/files/{id}
  GET    /api/files/{id}（在资料那块）
  请求头 Authorization: Bearer、X-Terminal-Id；出错 {code, message}；401 一律当登录失效；
  代号 NAME_TAKEN、DOC_NOT_FOUND、FOLDER_NOT_FOUND、FOLDER_NAME_TAKEN、FILE_TOO_LARGE。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.documents import service as docs
from app.modules.documents.storage import FileStorage, get_storage
from app.modules.drive import service, shared_sync
from app.modules.drive.schemas import DriveFilePatch, FolderBody, FolderPatch

# ═══ /api/drive ═══════════════════════════════════════════

drive_router = APIRouter(prefix="/api/drive", tags=["drive"],
                         dependencies=[Depends(require_permission(P.CORPUS_UPLOAD))])


@drive_router.get("/people")
def people(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """左边那棵树：我自己、我能看的人（按部门分组）、交给谁审。"""
    return service.people(db, me)


@drive_router.get("/shared")
def shared(kind: str | None = Query(default=None), q: str | None = Query(default=None),
           me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """分享到我这儿的（含自己分享出去的）：kind = all / company / dept，q 找文件名或分享人。"""
    return service.shared(db, me, kind, q)


@drive_router.get("/departments")
def departments(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """选「指定部门」用的部门树。"""
    return service.departments(db, me)


@drive_router.get("/trash")
def trash(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
          kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    return service.trash(db, me, kb, storage)


@drive_router.post("/trash/{doc_id:uuid}/restore", status_code=204)
def restore(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
            kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)) -> Response:
    service.restore(db, me, kb, storage, doc_id)
    return Response(status_code=204)


@drive_router.delete("/trash/{doc_id:uuid}", status_code=204)
def purge(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
          kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)) -> Response:
    service.purge(db, me, kb, storage, doc_id)
    return Response(status_code=204)


@drive_router.post("/folders")
def create_folder(body: FolderBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.create_folder(db, me, body.parent_id, body.name)


@drive_router.patch("/folders/{folder_id:uuid}", status_code=204)
def update_folder(folder_id: uuid.UUID, body: FolderPatch, me: CurrentUser = Depends(current_user),
                  db: Session = Depends(get_db)) -> Response:
    service.update_folder(db, me, folder_id, body.name, body.parent_id, body.to_root)
    return Response(status_code=204)


@drive_router.delete("/folders/{folder_id:uuid}")
def delete_folder(folder_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                  kb: KbGateway = Depends(get_kb_gateway)):
    return {"trashed": service.delete_folder(db, me, kb, folder_id)}


@drive_router.post("/files")
def upload(
    file: UploadFile | None = File(default=None),
    folderId: uuid.UUID | None = Form(default=None),
    replaceId: uuid.UUID | None = Form(default=None),
    asCopy: bool = Form(default=False),
    visibility: str | None = Form(default=None),
    shareDeptIds: list[uuid.UUID] = Form(default=[]),
    kbId: uuid.UUID | None = Form(default=None),
    kbIds: list[uuid.UUID] = Form(default=[]),
    classification: str | None = Form(default=None),
    me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
    kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage),
):
    """往资料夹里传一个文件（网页带进度的上传和桌面端同步都走这里）。

    老接口的字段照收：file、folderId、replaceId、asCopy、visibility、shareDeptIds。
    另外可带「放哪个库」（kbId / kbIds）和「密级」（classification），不带就用默认的。
    """
    if file is None or not (file.filename or "").strip():
        raise ApiError.rule("FILE_REQUIRED", "请选择要上传的文件")
    picked = ([kbId] if kbId is not None else []) + [x for x in kbIds if x != kbId]
    inc = docs.Incoming(file.filename or "", file.content_type or "application/octet-stream", file.file, file.size)
    return service.upload(db, me, kb, storage, inc, folderId, replaceId, asCopy, visibility, shareDeptIds,
                          picked, classification)


@drive_router.patch("/files/{doc_id:uuid}", status_code=204)
def update_file(doc_id: uuid.UUID, body: DriveFilePatch, me: CurrentUser = Depends(current_user),
                db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway),
                storage: FileStorage = Depends(get_storage)) -> Response:
    service.update_file(db, me, kb, storage, doc_id, body)
    return Response(status_code=204)


@drive_router.delete("/files/{doc_id:uuid}", status_code=204)
def delete_file(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    service.delete_file(db, me, kb, doc_id)
    return Response(status_code=204)


@drive_router.get("/{owner_id:uuid}/folders")
def folders(owner_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.folders(db, me, owner_id)


@drive_router.get("/{owner_id:uuid}/items")
def items(owner_id: uuid.UUID, folderId: uuid.UUID | None = Query(default=None),
          q: str | None = Query(default=None),
          me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    return service.list_items(db, me, owner_id, folderId, q)


# ═══ /api/sync/shared ═════════════════════════════════════

sync_router = APIRouter(prefix="/api/sync/shared", tags=["sync"])


def _node(request: Request, db: Session, token: str | None) -> None:
    shared_sync.check_node_token(db, token, request.client.host if request.client else None)


@sync_router.get("/export")
def sync_export(request: Request, since: datetime | None = Query(default=None),
                x_sync_token: str | None = Header(default=None), db: Session = Depends(get_db)):
    """总部这边：导出增量包。对面是系统不是人，认节点令牌（X-Sync-Token），不走登录。"""
    _node(request, db, x_sync_token)
    return shared_sync.export(db, since)


@sync_router.get("/files/{doc_id:uuid}")
def sync_export_file(doc_id: uuid.UUID, request: Request, x_sync_token: str | None = Header(default=None),
                     db: Session = Depends(get_db), storage: FileStorage = Depends(get_storage)):
    """总部这边：流出一份共享库的原件。"""
    _node(request, db, x_sync_token)
    doc, path = shared_sync.export_file(db, storage, doc_id)
    return FileResponse(path, media_type=doc.content_type or "application/octet-stream", filename=doc.file_name)


@sync_router.post("")
def sync_pull(full: bool = Query(default=False), me: CurrentUser = Depends(require_permission(P.KB_MANAGE)),
              db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway),
              storage: FileStorage = Depends(get_storage)):
    """公司这边：从总部拉共享库并合入（资料库管理员手动点；full=true 全量对齐）。"""
    return shared_sync.pull(db, me, kb, storage, full)


routers = [drive_router, sync_router]
