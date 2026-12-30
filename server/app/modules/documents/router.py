"""资料这块的接口。地址、字段、报错代号照老后端（DocumentsController / FilesController / MyFilesController /
KnowledgeBasesController / PublishController / RetrieveController）。

- /api/kbs            资料库：列表、建、改
- /api/documents      后台资料管理（corpus.manage）：上传、列表、审核、送去读、删除、统计
- /api/files/{id}     下载 / 预览原件（按权限逐份核对）
- /api/my-files       员工自己的文件（corpus.upload）：上传、列表、撤回、分享范围、换版本、回收站
- /api/publish        发布到公开库（kb.manage）
- /api/retrieve       按权限查资料

和老接口不一样的地方：
- 上传只认 文件、放哪个库、密级（不给就用默认值）、标题；老的那张信息表（客户、年份、设备类型、文档类别、
  项目编号、登记台账……）界面还会传，收下不管；
- 分块在知识库那边：分块编辑的接口没有，看分块的接口回 501；
- 多了：GET /api/documents/{id}、POST /api/documents/sync、POST /api/documents/{id}/withdraw|unwithdraw、
  /api/my-files 下面的 PATCH、trash 那几个。

「审批」页用的 /api/approvals/files… 在组织那块（app/modules/org），这里启动时把文件审批登记给它（wiring.py）。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.db import get_db
from app.core.deps import CurrentUser, current_user, require_permission
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.modules.accounts.permissions import PermissionKeys as P
from app.modules.documents import kbsync, publish, retrieval, review, service, wiring
from app.modules.documents.schemas import (
    DocIdsBody, KbCreateBody, KbUpdateBody, MyFilePatch, PublishDraftBody, PublishWithdrawBody, RejectBody,
    ReparseBody, RetrieveBody,
)
from app.modules.documents.storage import FileStorage, get_storage

log = logging.getLogger("rtqen.documents.router")

MSG_NO_FILE = "请选择要上传的文件"


def _incoming(files: list[UploadFile]) -> list[service.Incoming]:
    picked = [f for f in files if f is not None and (f.filename or "").strip()]
    if not picked:
        raise ApiError.rule("FILE_REQUIRED", MSG_NO_FILE)
    return [service.Incoming(f.filename or "", f.content_type or "application/octet-stream", f.file, f.size)
            for f in picked]


# ═══ /api/kbs ═════════════════════════════════════════════

kb_router = APIRouter(prefix="/api/kbs", tags=["kbs"])


@kb_router.get("")
def list_kbs(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """库清单和每个库的份数。客户账号不给看，连私有库存在不存在都不该知道。"""
    if not service.kb_internal_facing(me):
        write_audit("authz.denied", "Denied", user=me, detail={"path": "/api/kbs"})
        raise ApiError.forbidden("FORBIDDEN", "你的角色不能查看知识库清单。本次请求已被记录。")
    return service.list_kbs(db)


@kb_router.post("")
def create_kb(body: KbCreateBody, me: CurrentUser = Depends(require_permission(P.KB_MANAGE)),
              db: Session = Depends(get_db)):
    return {"id": service.create_kb(db, me, body.name, body.tier, body.default_chunk_strategy, body.description)}


@kb_router.put("/{kb_id}", status_code=204)
def update_kb(kb_id: uuid.UUID, body: KbUpdateBody, me: CurrentUser = Depends(require_permission(P.KB_MANAGE)),
              db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    """层级不在请求里：建好后不能改，接口上就没有这条路。"""
    service.update_kb(db, me, kb, kb_id, body.name, body.default_chunk_strategy, body.description, body.is_active)
    return Response(status_code=204)


# ═══ /api/documents（后台资料管理）════════════════════════

doc_router = APIRouter(prefix="/api/documents", tags=["documents"],
                       dependencies=[Depends(require_permission(P.CORPUS_MANAGE))])


@doc_router.post("")
def upload_document(
    file: list[UploadFile] = File(default=[]),
    files: list[UploadFile] = File(default=[]),
    kbId: uuid.UUID | None = Form(default=None),
    kbIds: list[uuid.UUID] = Form(default=[]),
    extraKbIds: list[uuid.UUID] = Form(default=[]),
    classification: str | None = Form(default=None),
    title: str | None = Form(default=None),
    chunkStrategy: str | None = Form(default=None),
    me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
    storage: FileStorage = Depends(get_storage),
):
    """后台上传：文件 + 放哪个库（可多选，第一个是主库）+ 密级（不给就用默认值）。传完不自动送去读。"""
    incoming = _incoming([*file, *files])
    picked = [kbId] if kbId is not None else []
    picked += [x for x in [*kbIds, *extraKbIds] if x not in picked]
    primary = picked[0] if picked else None
    items = []
    for inc in incoming:
        r = service.upload_admin(db, me, storage, inc, primary, picked[1:], classification,
                                 title if len(incoming) == 1 else None, chunkStrategy)
        items.append({**r, "fileName": os.path.basename(inc.filename)})
    out = {"docId": items[0]["docId"], "fileKey": items[0]["fileKey"]}
    if len(items) > 1:
        out["items"] = items
    return out


@doc_router.get("")
def list_documents(kbId: uuid.UUID | None = Query(default=None), status: str | None = Query(default=None),
                   search: str | None = Query(default=None), review: str | None = Query(default=None),
                   db: Session = Depends(get_db)):
    return service.list_documents(db, kbId, status, search, review)


@doc_router.get("/stats")
def upload_stats(db: Session = Depends(get_db)):
    """上传统计：总共多少资料、每个人传了多少。"""
    return service.stats(db)


@doc_router.get("/review/count")
def review_count(db: Session = Depends(get_db)):
    return {"pending": review.pending_count(db)}


@doc_router.post("/review/approve")
def review_approve(body: DocIdsBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                   kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    """审核通过：通过即送去读。"""
    return {"approved": review.approve(db, me, kb, storage, body.doc_ids)}


@doc_router.post("/review/reject")
def review_reject(body: RejectBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """驳回：原因必填，上传人看得到。"""
    return {"rejected": review.reject(db, me, body.doc_ids, body.reason)}


@doc_router.post("/parse")
def queue_parse(body: DocIdsBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    return {"queued": service.queue_parse(db, me, kb, storage, body.doc_ids)}


@doc_router.post("/reparse-all")
def reparse_all(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    return {"queued": service.reparse_all(db, me, kb, storage)}


@doc_router.post("/sync")
def sync_parse(db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway),
               storage: FileStorage = Depends(get_storage)):
    """去知识库把还没读完的都问一遍（后台也会定时做；这个是手动催一下）。"""
    return {"updated": service.sync_parse(db, kb, storage)}


@doc_router.get("/queue")
def parse_queue(db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway)):
    return service.parse_queue(db, kb)


@doc_router.post("/metadata/batch")
def metadata_batch():
    raise ApiError.not_ready("上传时那张信息表已经不用了，批量修正也跟着不做了")


@doc_router.get("/{doc_id}")
def document_detail(doc_id: uuid.UUID, db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway)):
    doc = service.get_document(db, doc_id)
    if kbsync.refresh(db, kb, doc):
        db.commit()
    return service.document_detail(db, doc)


@doc_router.post("/{doc_id}/parse")
def queue_parse_one(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                    kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    return {"queued": service.queue_parse(db, me, kb, storage, [doc_id])}


@doc_router.post("/{doc_id}/reparse", status_code=204)
def reparse(doc_id: uuid.UUID, body: ReparseBody | None = None, me: CurrentUser = Depends(current_user),
            db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway),
            storage: FileStorage = Depends(get_storage)) -> Response:
    service.reparse(db, me, kb, storage, doc_id, body.new_strategy if body else None)
    return Response(status_code=204)


@doc_router.post("/{doc_id}/withdraw", status_code=204)
def withdraw_document(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                      kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    """下架（不删）：谁也查不到、打不开。"""
    service.set_withdrawn(db, me, kb, doc_id, True)
    return Response(status_code=204)


@doc_router.post("/{doc_id}/unwithdraw", status_code=204)
def unwithdraw_document(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                        kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    service.set_withdrawn(db, me, kb, doc_id, False)
    return Response(status_code=204)


@doc_router.get("/{doc_id}/chunks")
def document_chunks(doc_id: uuid.UUID, db: Session = Depends(get_db)):
    service.get_document(db, doc_id)
    raise ApiError.not_ready("分块在知识库那边，这里还看不了")


@doc_router.delete("/{doc_id}", status_code=204)
def delete_document(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                    kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)) -> Response:
    """删除：记录、原件、知识库里那份一并删，不可恢复。"""
    service.delete_document(db, me, kb, storage, doc_id)
    return Response(status_code=204)


# ═══ /api/files（下载 / 预览原件）═════════════════════════

files_router = APIRouter(prefix="/api/files", tags=["files"])


@files_router.get("/{doc_id}")
def download(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
             storage: FileStorage = Depends(get_storage)):
    """下载原件。不另外要资料管理权限：同事从出处回跳原文走的就是这条路，所以每份都按权限核对，不让看的拒绝并记录。"""
    doc, path = service.open_for_download(db, me, storage, doc_id)
    return FileResponse(path, media_type=doc.content_type or "application/octet-stream", filename=doc.file_name)


@files_router.get("/{doc_id}/images")
def list_images(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """文档里的图。图现在在知识库那边，这里先核权限、回空清单（界面照常显示原文）。"""
    service.ensure_doc_access(db, me, doc_id, "doc.images")
    return []


@files_router.get("/{doc_id}/images/{image_id}")
def open_image(doc_id: uuid.UUID, image_id: int, me: CurrentUser = Depends(current_user),
               db: Session = Depends(get_db)):
    service.ensure_doc_access(db, me, doc_id, "doc.image_view")
    raise ApiError.rule("IMAGE_NOT_FOUND", "图片不存在")


# ═══ /api/my-files（员工自己的文件）═══════════════════════

my_router = APIRouter(prefix="/api/my-files", tags=["my-files"],
                      dependencies=[Depends(require_permission(P.CORPUS_UPLOAD))])


@my_router.get("")
def my_files(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
             kb: KbGateway = Depends(get_kb_gateway)):
    """只列当前账号自己上传的。打开时只问自己那几份正在读的读到哪了；别人的文件、重试都不在这里做。"""
    service.refresh_my_progress(db, me, kb)
    return service.list_mine(db, me)


@my_router.get("/context")
def my_files_context(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db)):
    """上传弹窗要的：能选哪些库、这次交给谁审（主管本人则直接通过）、密级默认什么。"""
    return review.upload_context(db, me)


@my_router.get("/trash")
def my_trash(me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
             kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    return service.list_trash(db, me, kb, storage)


@my_router.post("/trash/{doc_id}/restore", status_code=204)
def my_restore(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
               kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)) -> Response:
    service.restore_mine(db, me, kb, storage, doc_id)
    return Response(status_code=204)


@my_router.delete("/trash/{doc_id}", status_code=204)
def my_purge(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
             kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)) -> Response:
    service.purge_mine(db, me, kb, storage, doc_id)
    return Response(status_code=204)


@my_router.post("")
def my_upload(
    file: list[UploadFile] = File(default=[]),
    files: list[UploadFile] = File(default=[]),
    kbIds: list[uuid.UUID] = Form(default=[]),
    kbId: uuid.UUID | None = Form(default=None),
    classification: str | None = Form(default=None),
    title: str | None = Form(default=None),
    visibility: str | None = Form(default=None),
    shareDeptIds: list[uuid.UUID] = Form(default=[]),
    replaceId: uuid.UUID | None = Form(default=None),
    me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
    kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage),
):
    """员工上传：文件 + 放哪些库（不选就是最早建的那个内部库）+ 密级（不给就用默认值）。交部门主管审；主管自己传的直接通过。

    另外可带：visibility + shareDeptIds（谁能查到，上传人自己定、不用审）、replaceId（当自己那份文件的新版本）。
    """
    incoming = _incoming([*file, *files])
    if replaceId is not None and len(incoming) > 1:
        raise ApiError.rule("REPLACE_ONE_FILE", "换新版本一次只能传一份")
    picked = ([kbId] if kbId is not None else []) + [x for x in kbIds if x != kbId]
    items = []
    for inc in incoming:
        doc = service.upload_mine(db, me, kb, storage, inc, picked, classification,
                                  title if len(incoming) == 1 else None, visibility, shareDeptIds, replaceId)
        items.append({"docId": doc.id, "fileKey": doc.file_key, "fileName": doc.file_name, "review": doc.review,
                      "parseStatus": doc.parse_status, "version": doc.version})
    out = dict(items[0])
    if len(items) > 1:
        out["items"] = items
    return out


@my_router.patch("/{doc_id}", status_code=204)
def my_update(doc_id: uuid.UUID, body: MyFilePatch, me: CurrentUser = Depends(current_user),
              db: Session = Depends(get_db)) -> Response:
    """改分享范围（立刻生效，不用审）、改标题。"""
    service.update_mine(db, me, doc_id, body.visibility, body.share_dept_ids, body.title)
    return Response(status_code=204)


@my_router.post("/{doc_id}/trash", status_code=204)
def my_trash_one(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                 kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    """删到「最近删除」，同时下架；30 天内能找回。"""
    service.trash_mine(db, me, kb, doc_id)
    return Response(status_code=204)


@my_router.delete("/{doc_id}", status_code=204)
def my_withdraw(doc_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)) -> Response:
    """撤回自己还没通过的文件（待审核 / 已驳回），原件一起删。"""
    review.withdraw_mine(db, me, kb, storage, doc_id)
    return Response(status_code=204)


# ═══ /api/publish（发布到公开库）══════════════════════════

publish_router = APIRouter(prefix="/api/publish", tags=["publish"],
                           dependencies=[Depends(require_permission(P.KB_MANAGE))])


@publish_router.post("")
def publish_draft(body: PublishDraftBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                  kb: KbGateway = Depends(get_kb_gateway), storage: FileStorage = Depends(get_storage)):
    """建发布草稿：复制 → 单独送去读 → 确认后才对外可见。"""
    return publish.create_draft(db, me, kb, storage, body.doc_id)


@publish_router.post("/{record_id}/confirm", status_code=204)
def publish_confirm(record_id: uuid.UUID, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                    kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    publish.confirm(db, me, kb, record_id)
    return Response(status_code=204)


@publish_router.post("/{record_id}/withdraw", status_code=204)
def publish_withdraw(record_id: uuid.UUID, body: PublishWithdrawBody | None = None,
                     me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
                     kb: KbGateway = Depends(get_kb_gateway)) -> Response:
    publish.withdraw(db, me, kb, record_id, body.reason if body else None)
    return Response(status_code=204)


@publish_router.get("")
def publish_list(db: Session = Depends(get_db), kb: KbGateway = Depends(get_kb_gateway)):
    return publish.list_records(db, kb)


# ═══ /api/retrieve（按权限查资料）═════════════════════════

retrieve_router = APIRouter(prefix="/api/retrieve", tags=["retrieve"])


@retrieve_router.post("")
def retrieve(body: RetrieveBody, me: CurrentUser = Depends(current_user), db: Session = Depends(get_db),
             kb: KbGateway = Depends(get_kb_gateway)):
    """有任一问答权限就能查；能查到什么按这个人的密级、公司、库的层级、部门可见来收。"""
    if not (me.has(P.QA_INTERNAL) or me.has(P.QA_PUBLIC)):
        write_audit("authz.denied", "Denied", user=me, detail={"permission": "qa.*", "path": "/api/retrieve"})
        raise ApiError.forbidden("FORBIDDEN", "你的角色没有检索权限。本次请求已被记录。")
    result = retrieval.retrieve(db, me, kb, body.query, body.kb_ids, body.customer_name, body.year,
                                body.device_type, body.doc_category, body.allow_below_threshold)
    write_audit("retrieve.query", user=me, detail={
        "query": body.query, "hits": len(result["chunks"]),
        "aboveThreshold": result["aboveThreshold"], "topScore": result["topScore"]})
    return result


routers = [kb_router, doc_router, files_router, my_router, publish_router, retrieve_router]


# ═══ 启停 ═════════════════════════════════════════════════

def on_startup(app) -> None:  # noqa: ANN001
    """把文件审批登记给组织那块、把查资料的范围换成真的给工具那块。"""
    wiring.wire()


def _sync_seconds() -> float:
    try:
        return float(os.environ.get("KB_SYNC_SECONDS", "15"))
    except ValueError:
        return 15.0


async def _sync_loop(seconds: float) -> None:
    while True:
        await asyncio.sleep(seconds)
        try:
            await asyncio.to_thread(kbsync.sync_once)
        except Exception:  # noqa: BLE001 这一轮没对上，下一轮再来
            log.exception("对知识库进度时出错")


@asynccontextmanager
async def lifespan(app):  # noqa: ANN001
    """后台每隔一会儿去知识库问一遍：没读完的读到哪了、等着的再送一次、开关没对上的对上。

    间隔看环境变量 KB_SYNC_SECONDS（默认 15 秒，设成 0 就不跑）。
    """
    seconds = _sync_seconds()
    task = asyncio.create_task(_sync_loop(seconds)) if seconds > 0 else None
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
