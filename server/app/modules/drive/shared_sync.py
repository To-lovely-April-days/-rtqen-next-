"""共享库同步（照老系统 SharedSyncService / SyncController）：总部导出 → 公司拉取合入，单向覆盖。

这是公司那一套上共享库唯一能写的路——别的写法都被「共享库由总部下发」挡住了。

和老系统不一样的地方（因为读文档、分块现在归知识库管）：
- 同步的是原件和登记的信息；分块不随包带，公司这边拿到原件后送自己的知识库去读
  （返回里的 ``docsQueuedForEmbedding`` 就是这次送去读了几份，``chunksWritten`` / ``vectorsReused`` 恒为 0）；
- 包里每份文件多带一个 ``sha256``，原件变了就重新拉、重新读（老系统看的是读过几遍，现在两边各读各的，比不了）；
- 业务模块自己维护的条目（没有原件、内容只在分块里）带不过来，跳过并在提示里说明；
- 案例审核结果回查（/api/sync/cases/status）不在这里，等故障案例那块接上。
"""
from __future__ import annotations

import hmac
import logging
import tempfile
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import new_id, utcnow
from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.core.kb_gateway import KbGateway
from app.modules.documents import kbsync
from app.modules.documents import service as docs
from app.modules.documents.enums import ChunkStrategy, JobKind, KbTier, ParseStatus, ReviewStatus
from app.modules.documents.models import DocMetadata, Document, KnowledgeBase
from app.modules.documents.storage import FileStorage
from app.modules.drive.models import SyncLog

log = logging.getLogger("rtqen.drive.sync")

KEY_HQ_URL = "sync.hq_url"
KEY_TOKEN = "sync.token"
KEY_ACCEPT_TOKEN = "sync.accept_token"
runtime_config.register_defaults({KEY_HQ_URL: "", KEY_TOKEN: "", KEY_ACCEPT_TOKEN: ""})

KIND_SHARED_PULL = "shared_pull"
VIRTUAL_CONTENT_TYPE = "application/x-ht-virtual"
PENDING_PREFIX = "pending-sync:"      # 原件还没拉下来的占位键
MIN_TOKEN_LEN = 16
MSG_TOKEN = "节点令牌无效或总部未配置 sync.accept_token（至少 16 位）。本次请求已被记录。"


def new_client() -> httpx.Client:
    """连总部用的 HTTP 客户端（测试里换成假的）。"""
    return httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0), follow_redirects=False)


client_factory: Callable[[], httpx.Client] = new_client


# ═══ 总部这边：导出 ═══════════════════════════════════════

def check_node_token(db: Session, given: str | None, ip: str | None) -> None:
    """节点令牌：总部配 sync.accept_token，空着（或不够 16 位）就拒绝一切拉取——默认是关着的。"""
    accept = runtime_config.get_str(db, KEY_ACCEPT_TOKEN, "")
    if len(accept) >= MIN_TOKEN_LEN and hmac.compare_digest(accept.encode("utf-8"), (given or "").encode("utf-8")):
        return
    write_audit("sync.export", "Denied", username="sync-node", ip=ip, detail={
        "reason": "accept_token_unset_or_short" if len(accept) < MIN_TOKEN_LEN else "token_mismatch", "ip": ip})
    raise ApiError.forbidden("SYNC_TOKEN_INVALID", MSG_TOKEN)


def _shared_kb_ids(db: Session) -> list[uuid.UUID]:
    return list(db.scalars(select(KnowledgeBase.id).where(KnowledgeBase.tier == KbTier.SHARED)).all())


def export(db: Session, since: datetime | None) -> dict[str, Any]:
    """导出共享库的增量包：读完、没下架的文件（since 之后读完的），加上已下架的编号。"""
    if not docs.is_headquarters():
        raise ApiError.rule("NOT_HQ", "只有总部节点提供共享库导出")
    kb_ids = _shared_kb_ids(db)
    rows: list[Document] = []
    withdrawn: list[uuid.UUID] = []
    if kb_ids:
        rows = list(db.scalars(select(Document).where(
            Document.kb_id.in_(kb_ids), Document.parse_status == ParseStatus.PARSED,
            Document.is_withdrawn.is_(False))).all())
        withdrawn = list(db.scalars(select(Document.id).where(
            Document.kb_id.in_(kb_ids), Document.is_withdrawn.is_(True))).all())
    if since is not None:
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        rows = [d for d in rows if (d.parsed_at or d.uploaded_at) > since]
    skipped = [d for d in rows if d.is_virtual]
    rows = [d for d in rows if not d.is_virtual]
    out_docs = []
    for d in rows:
        meta = db.get(DocMetadata, d.id)
        out_docs.append({
            "id": d.id, "title": d.title, "fileName": d.file_name, "contentType": d.content_type,
            "fileSize": d.file_size, "classification": d.classification, "parseVersion": d.parse_version,
            "updatedAt": d.parsed_at or d.uploaded_at, "sha256": d.sha256,
            "metadata": None if meta is None else {
                "customerName": meta.customer_name, "year": meta.year, "deviceType": meta.device_type,
                "docCategory": meta.doc_category, "projectNo": meta.project_no, "docVersion": meta.doc_version},
            "chunks": [],   # 分块在知识库那边，不随包带；对端拿到原件自己读
        })
    now = utcnow()
    batch_no = f"SB-{now:%Y%m%d%H%M%S}"
    write_audit("sync.export", username="sync-node", detail={
        "batchNo": batch_no, "docs": len(out_docs), "withdrawn": len(withdrawn), "includeVectors": False,
        "skippedVirtual": len(skipped), "since": since.isoformat() if since else None})
    return {"batchNo": batch_no, "generatedAt": now, "embeddingModelTag": "", "docs": out_docs,
            "withdrawnDocIds": withdrawn}


def export_file(db: Session, storage: FileStorage, doc_id: uuid.UUID) -> tuple[Document, str]:
    """总部流出一份共享库的原件。返回（文件记录，磁盘上的路径）。"""
    if not docs.is_headquarters():
        raise ApiError.rule("NOT_HQ", "只有总部节点提供共享库文件导出")
    doc = db.get(Document, doc_id)
    if doc is None:
        raise ApiError.rule("DOC_NOT_FOUND", "文档不存在")
    if doc.kb.tier != KbTier.SHARED:
        raise ApiError.rule("NOT_SHARED", "只导出共享库文档")
    if doc.is_virtual or not storage.exists(doc.file_key):
        raise ApiError.not_found("FILE_MISSING", "这份文档没有原件")
    return doc, str(storage.path(doc.file_key))


# ═══ 公司这边：拉取合入 ═══════════════════════════════════

def _local_shared_kb(db: Session) -> KnowledgeBase:
    kb_row = db.scalars(select(KnowledgeBase).where(
        KnowledgeBase.tier == KbTier.SHARED, KnowledgeBase.is_active.is_(True))
        .order_by(KnowledgeBase.created_at)).first()
    if kb_row is not None:
        return kb_row
    kb_row = KnowledgeBase(id=new_id(), name="集团共享库", tier=KbTier.SHARED, company_id=None,
                           default_chunk_strategy=ChunkStrategy.GENERAL,
                           description="总部下发，本地只读（FR-2.2 单向覆盖）", created_at=utcnow())
    db.add(kb_row)
    db.commit()
    return kb_row


def _parse_time(v: Any) -> datetime:
    if isinstance(v, str):
        try:
            t = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return utcnow()


def _uuid(v: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(v))
    except (ValueError, TypeError):
        return None


def _fetch_package(http: httpx.Client, hq_url: str, token: str, since: datetime | None) -> dict[str, Any]:
    try:
        resp = http.get(f"{hq_url}/api/sync/shared/export",
                        params={"since": since.isoformat()} if since is not None else None,
                        headers={"X-Sync-Token": token, "X-Embedding-Tag": ""})
    except httpx.HTTPError as e:
        raise ApiError.rule("SYNC_HQ_UNREACHABLE",
                            f"总部节点不可达：{type(e).__name__}。请求未被丢弃，稍后重试即可（10.3）") from e
    if resp.status_code < 200 or resp.status_code >= 300:
        raise ApiError.rule("SYNC_HQ_REFUSED",
                            f"总部节点拒绝（HTTP {resp.status_code}）：检查 sync.token 与总部的 sync.accept_token")
    try:
        package = resp.json()
    except ValueError:
        package = None
    if not isinstance(package, dict) or not package.get("batchNo"):
        raise ApiError.rule("SYNC_EMPTY", "总部返回空包")
    return package


def _fetch_file(http: httpx.Client, hq_url: str, token: str, doc_id: uuid.UUID, file_name: str,
                storage: FileStorage) -> tuple[str, int, str]:
    """把总部的一份原件拉下来存好。返回（键，大小，sha256）。拉不到抛 httpx.HTTPError。"""
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as tmp:
        with http.stream("GET", f"{hq_url}/api/sync/shared/files/{doc_id}",
                         headers={"X-Sync-Token": token}) as resp:
            resp.raise_for_status()
            for block in resp.iter_bytes():
                tmp.write(block)
        tmp.seek(0)
        return storage.save(tmp, file_name)


def pull(db: Session, me: CurrentUser, kb: KbGateway, storage: FileStorage, full: bool = False) -> dict[str, Any]:
    """从配置的总部地址拉共享库并合入。full=True 做全量（不看上次同步到哪）——
    总部「下架后又上架」这类变化只有全量能对齐。"""
    if docs.is_headquarters():
        raise ApiError.rule("SYNC_IS_HQ", "这一套就是总部，共享库在这里直接维护，不用拉取")
    hq_url = runtime_config.get_str(db, KEY_HQ_URL, "").strip().rstrip("/")
    token = runtime_config.get_str(db, KEY_TOKEN, "")
    if not hq_url:
        raise ApiError.rule("SYNC_NOT_CONFIGURED", "尚未配置总部节点地址（sync.hq_url）")

    kb_row = _local_shared_kb(db)
    kb_id = kb_row.id
    # 上次有原件没拉下来的：这次按全量要包，不然增量里不会再带它
    owed = db.scalar(select(Document.id).where(
        Document.kb_id == kb_id, Document.file_key.startswith(PENDING_PREFIX, autoescape=True)).limit(1)) is not None
    last: datetime | None = None
    if not full and not owed:
        last = db.scalar(select(SyncLog.started_at).where(
            SyncLog.kind == KIND_SHARED_PULL, SyncLog.ok.is_(True)).order_by(SyncLog.started_at.desc()).limit(1))
    started = utcnow()   # 记在要包之前：总部在这之后读完的，下次增量还会带上

    warnings: list[str] = []
    upserted = queued = withdrawn = 0
    with client_factory() as http:
        package = _fetch_package(http, hq_url, token, last)
        batch_no = str(package["batchNo"])
        log_row = SyncLog(id=new_id(), kind=KIND_SHARED_PULL, batch_no=batch_no, started_at=started)
        db.add(log_row)
        db.commit()

        known: set[uuid.UUID] = set()
        for sd in package.get("docs") or []:
            doc_id = _uuid(sd.get("id"))
            if doc_id is None:
                continue
            known.add(doc_id)
            title = str(sd.get("title") or sd.get("fileName") or doc_id)
            file_name = docs.clean_name(str(sd.get("fileName") or title), 160, "文件")
            if sd.get("contentType") == VIRTUAL_CONTENT_TYPE:
                warnings.append(f"{title}：是业务模块自动维护的条目，没有原件，这一版同步带不过来")
                continue
            doc = db.get(Document, doc_id)
            if doc is not None and doc.kb_id != kb_id and doc.kb.tier != KbTier.SHARED:
                warnings.append(f"{title}：编号和本地一份不在共享库里的文件撞了，没有合入")
                continue
            updated_at = _parse_time(sd.get("updatedAt"))
            sha = sd.get("sha256") or None
            have_file = (doc is not None and not doc.file_key.startswith(PENDING_PREFIX)
                         and storage.exists(doc.file_key))
            # 原件变没变看指纹（两边各读各的，读了几遍对不上，不能拿来比）
            need_file = not have_file or (sha is not None and doc.sha256 != sha)
            fetched: tuple[str, int, str] | None = None
            if need_file:
                try:
                    fetched = _fetch_file(http, hq_url, token, doc_id, file_name, storage)
                except (httpx.HTTPError, OSError) as e:
                    warnings.append(f"{title}：原始文件拉取失败（{type(e).__name__}），原件待下次同步补拉")
            old_key = doc.file_key if doc is not None else None
            if doc is None:
                doc = Document(id=doc_id, kb_id=kb_id, uploaded_by_id=me.id, uploaded_at=updated_at,
                               file_key=f"{PENDING_PREFIX}{doc_id}", parse_status=ParseStatus.NOT_PARSED,
                               review=ReviewStatus.APPROVED, file_name=file_name, title=title)
                doc.kb = kb_row
                db.add(doc)
            # 单向覆盖：本地状态无条件对齐总部
            doc.kb_id = kb_id
            doc.kb = kb_row
            doc.title = title
            doc.file_name = file_name
            doc.content_type = str(sd.get("contentType") or "application/octet-stream")
            doc.classification = str(sd.get("classification") or doc.classification or "Internal")
            doc.review = ReviewStatus.APPROVED
            doc.is_withdrawn = False
            if fetched is not None:
                doc.file_key, doc.file_size, doc.sha256 = fetched
            elif not have_file:
                doc.file_size = int(sd.get("fileSize") or 0)
                doc.parse_error = "原件还没从总部拉下来，下次同步再补"
            db.flush()
            m = sd.get("metadata")
            if isinstance(m, dict):
                meta = db.get(DocMetadata, doc_id)
                if meta is None:
                    meta = DocMetadata(document_id=doc_id, customer_name="-", year=0, device_type="-", doc_category="-")
                    db.add(meta)
                meta.customer_name = str(m.get("customerName") or "-")
                meta.year = int(m.get("year") or 0)
                meta.device_type = str(m.get("deviceType") or "-")
                meta.doc_category = str(m.get("docCategory") or "-")
                meta.project_no = m.get("projectNo")
                meta.doc_version = m.get("docVersion")
            db.commit()

            if fetched is not None:
                if old_key and old_key != doc.file_key and not old_key.startswith(PENDING_PREFIX):
                    storage.delete(old_key)
                # 原件是新的：知识库里旧的那份拿掉，重新送去读
                if doc.kb_doc_id:
                    kbsync.remove(db, kb, doc.kb_dataset_id, doc.kb_doc_id)
                    doc.kb_doc_id = None
                    doc.kb_enabled = False
                if docs._push_safely(db, kb, storage, doc, me.id, JobKind.PARSE):
                    queued += 1
            elif have_file:
                if not doc.kb_doc_id and doc.parse_status in (ParseStatus.NOT_PARSED, ParseStatus.FAILED):
                    if docs._push_safely(db, kb, storage, doc, me.id, JobKind.PARSE):
                        queued += 1
                else:
                    kbsync.apply_enabled(kb, doc)   # 总部重新上架的：这边也放开
            db.commit()
            upserted += 1

    # 总部删除或下架的：这边也下架，不再查得到
    gone = {i for i in (_uuid(x) for x in package.get("withdrawnDocIds") or []) if i is not None}
    targets: list[Document] = []
    if gone:
        targets = [d for d in db.scalars(select(Document).where(
            Document.id.in_(list(gone)), Document.is_withdrawn.is_(False))).all() if d.kb.tier == KbTier.SHARED]
    if full:
        # 全量对齐：总部这次的包里既不在文件清单、也不在下架清单里的本地共享文件，一律下架
        everything = known | gone
        targets += [d for d in db.scalars(select(Document).where(
            Document.kb_id == kb_id, Document.is_withdrawn.is_(False))).all()
            if d.id not in everything and d not in targets]
    for d in targets:
        d.is_withdrawn = True
        withdrawn += 1
    db.commit()
    for d in targets:
        kbsync.apply_enabled(kb, d)

    log_row.finished_at = utcnow()
    log_row.ok = True
    log_row.detail = {"upserted": upserted, "chunksWritten": 0, "vectorsReused": 0, "queuedEmbed": queued,
                      "withdrawn": withdrawn, "caseUpdates": 0, "full": bool(full or owed), "warnings": warnings}
    db.commit()
    write_audit("sync.pull", user=me, detail={"batchNo": batch_no, "upserted": upserted, "vectorsReused": 0,
                                              "queuedEmbed": queued, "withdrawn": withdrawn})
    return {"batchNo": batch_no, "docsUpserted": upserted, "chunksWritten": 0, "vectorsReused": 0,
            "docsQueuedForEmbedding": queued, "withdrawn": withdrawn, "warnings": warnings}
