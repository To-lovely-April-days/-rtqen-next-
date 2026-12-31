"""和知识库（app.core.kb_gateway）之间的来回：送进去、看读到哪了、开关、删。

规矩：
- 审核通过才送；送之前先看格式读不读得了、开头对不对（加过密的在这里就拦下，给人看得懂的原因）；
- 知识库那边「开着」= 审过 + 读完 + 没下架；别的情况一律关着。资料夹里的例外：读过的，等审的时候也开着，
  上传人自己要用（别人查不查得到由 access.py 按审核状态挡）；
- 知识库连不上：状态记「等待」，不算失败，后台过一会儿自己再试；
- 关不掉、删不掉也不会漏：查资料时范围和逐条复核都按我们自己库里的状态算。
"""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.db import session_scope, utcnow
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.modules.documents import formats
from app.modules.documents.enums import JobKind, JobStatus, ParseStatus, ReviewStatus
from app.modules.documents.models import Document, KnowledgeBase, ParseJob
from app.modules.documents.storage import FileStorage, get_storage

log = logging.getLogger("rtqen.documents.kb")

MSG_NO_REASON = "知识库没能读出这份文件的内容（那边没给具体原因），可以换个格式重新上传试一次"
MSG_FILE_MISSING = "原件找不到了，请重新上传"


def dataset_key(kb_row: KnowledgeBase) -> str:
    return f"kb-{kb_row.id}"


def ensure_dataset(kb: KbGateway, kb_row: KnowledgeBase) -> str:
    """这个资料库在知识库那边的编号，没有就建。"""
    ds = kb.ensure_dataset(dataset_key(kb_row), kb_row.name)
    if kb_row.kb_dataset_id != ds:
        kb_row.kb_dataset_id = ds
    return ds


def should_be_enabled(doc: Document) -> bool:
    return ((doc.review == ReviewStatus.APPROVED or bool(doc.in_drive)) and not doc.is_withdrawn
            and doc.parse_status == ParseStatus.PARSED)


def apply_enabled(kb: KbGateway, doc: Document) -> bool:
    """把知识库那边的开关对到该有的样子。没对上不抛错，记在 kb_enabled 上，后台再对。

    返回知识库那边有没有答应（连不上返回 False，调用的地方可以据此不再一份份去试）。
    """
    if not doc.kb_doc_id or not doc.kb_dataset_id:
        doc.kb_enabled = False
        return True
    want = should_be_enabled(doc)
    try:
        kb.set_enabled(doc.kb_dataset_id, doc.kb_doc_id, want)
        doc.kb_enabled = want
        return True
    except Exception:  # noqa: BLE001 知识库连不上不能挡住撤回、删除这些操作
        log.exception("知识库开关没对上：%s → %s", doc.id, want)
        return False


def remove(kb: KbGateway, dataset_id: str | None, kb_doc_id: str | None) -> None:
    """从知识库里删掉。删不掉只记日志（我们这边的记录已经没了，查不到它）。"""
    if not dataset_id or not kb_doc_id:
        return
    try:
        kb.delete_document(dataset_id, kb_doc_id)
    except Exception:  # noqa: BLE001
        log.exception("知识库里的文件没删掉：%s / %s", dataset_id, kb_doc_id)


def _latest_job(db: Session, doc_id: uuid.UUID) -> ParseJob | None:
    return db.scalar(select(ParseJob).where(ParseJob.doc_id == doc_id, ParseJob.status.in_(JobStatus.ACTIVE))
                     .order_by(ParseJob.queued_at.desc()).limit(1))


def _fail(doc: Document, job: ParseJob | None, reason: str) -> None:
    doc.parse_status = ParseStatus.FAILED
    doc.parse_error = reason
    if job is not None:
        job.status = JobStatus.FAILED
        job.last_error = reason
        job.finished_at = utcnow()


def _wait(doc: Document, job: ParseJob | None, reason: str) -> None:
    doc.parse_status = ParseStatus.WAITING
    doc.parse_error = None
    if job is not None:
        job.status = JobStatus.WAITING
        job.last_error = reason


def push(db: Session, kb: KbGateway, storage: FileStorage, doc: Document, queued_by: uuid.UUID,
         kind: str = JobKind.PARSE) -> bool:
    """把一份审过的文件送去知识库读。返回是不是真的送了（读不了的格式只存档，返回 False）。

    不提交，调用的地方自己 ``db.commit()``。
    """
    if not formats.can_read(doc.file_name):
        doc.parse_status = ParseStatus.STORED_ONLY
        doc.parse_error = None
        return False

    job = _latest_job(db, doc.id)
    if job is None:
        job = ParseJob(id=uuid.uuid4(), doc_id=doc.id, kind=kind, queued_by=queued_by, queued_at=utcnow())
        db.add(job)
    job.attempts = (job.attempts or 0) + 1
    job.started_at = utcnow()
    job.last_error = None

    try:
        data = storage.read(doc.file_key)
    except OSError:
        _fail(doc, job, MSG_FILE_MISSING)
        return False
    problem = formats.head_problem(doc.file_name, data[:64])
    if problem is not None:
        _fail(doc, job, problem)
        return False

    kb_row = doc.kb
    try:
        ds = ensure_dataset(kb, kb_row)
        if doc.kb_doc_id and doc.kb_dataset_id and doc.kb_dataset_id != ds:
            remove(kb, doc.kb_dataset_id, doc.kb_doc_id)
            doc.kb_doc_id = None
        if not doc.kb_doc_id:
            doc.kb_doc_id = kb.upload_document(ds, doc.file_name, data, {
                "rtqen_doc_id": str(doc.id), "kb_id": str(doc.kb_id),
                "classification": doc.classification, "title": doc.title,
            })
            doc.kb_dataset_id = ds
        # 读完之前先关着
        kb.set_enabled(ds, doc.kb_doc_id, False)
        doc.kb_enabled = False
        kb.parse(ds, [doc.kb_doc_id])
    except Exception as e:  # noqa: BLE001 知识库连不上：等着，不算失败
        log.warning("知识库暂时用不了，%s 先等着：%s", doc.id, e)
        _wait(doc, job, f"知识库暂时连不上，稍后自动再试（{type(e).__name__}）")
        return True

    doc.parse_status = ParseStatus.QUEUED
    doc.parse_error = None
    job.status = JobStatus.RUNNING
    refresh(db, kb, doc, job)
    return True


class KbUnreachable(Exception):
    """知识库这会儿问不到。只在 ``refresh(..., strict=True)`` 时抛，让调用的地方别再一份份去问。"""


def refresh(db: Session, kb: KbGateway, doc: Document, job: ParseJob | None = None, *, strict: bool = False) -> bool:
    """去知识库看这份读到哪了，记回我们的库。返回状态有没有变。不提交。

    只问状态，不重新上传、不读原件。问不到：平时当没变；``strict=True`` 时抛 KbUnreachable。
    """
    if not doc.kb_doc_id or not doc.kb_dataset_id:
        return False
    before = (doc.parse_status, doc.kb_enabled, doc.chunk_count)
    job = job if job is not None else _latest_job(db, doc.id)
    try:
        st = kb.status(doc.kb_dataset_id, doc.kb_doc_id)
    except Exception as e:  # noqa: BLE001
        log.warning("问不到 %s 读到哪了：%s", doc.id, e)
        if strict:
            raise KbUnreachable(str(e)) from e
        return False
    if st.state == "done":
        doc.parse_status = ParseStatus.PARSED
        doc.parse_error = None
        doc.parsed_at = doc.parsed_at if before[0] == ParseStatus.PARSED and doc.parsed_at else utcnow()
        doc.chunk_count = int(st.chunk_count or 0)
        if before[0] != ParseStatus.PARSED:
            doc.parse_version = (doc.parse_version or 0) + 1
        if job is not None:
            job.status = JobStatus.SUCCEEDED
            job.finished_at = utcnow()
        apply_enabled(kb, doc)
    elif st.state == "failed":
        _fail(doc, job, (st.message or "").strip() or MSG_NO_REASON)
        apply_enabled(kb, doc)
    elif st.state == "running":
        doc.parse_status = ParseStatus.PARSING
        if job is not None:
            job.status = JobStatus.RUNNING
    else:
        doc.parse_status = ParseStatus.QUEUED
    return before != (doc.parse_status, doc.kb_enabled, doc.chunk_count)


def refresh_docs(db: Session, kb: KbGateway, docs: list[Document], limit: int = 50) -> int:
    """列表页打开时用的便宜对账：只问这几份（正在读的）读到哪了。返回变了几份。不提交。

    不重新上传、不读原件、不碰别人的文件；知识库一问不到就停，不会一份份等超时。
    重试「等待」的、对开关，是后台那一轮（sync_pending）的事。
    """
    changed = 0
    asked = 0
    for doc in docs:
        if doc.parse_status not in ParseStatus.BUSY or not doc.kb_doc_id:
            continue
        if asked >= limit:
            break
        asked += 1
        try:
            changed += 1 if refresh(db, kb, doc, strict=True) else 0
        except KbUnreachable:
            break
    return changed


# 同一个进程里同时只跑一轮；多个进程之间靠下面逐条「锁行、跳过别人锁着的」不重复上传。
_sync_lock = threading.Lock()

RETRY_FIRST_SECONDS = 30
RETRY_MAX_SECONDS = 600


def retry_wait(attempts: int) -> timedelta:
    """第 n 次没送成之后等多久再试：30 秒、1 分钟、2 分钟……最多 10 分钟。"""
    n = max(1, int(attempts or 1))
    return timedelta(seconds=min(RETRY_FIRST_SECONDS * (2 ** min(n - 1, 10)), RETRY_MAX_SECONDS))


def retry_due(job: ParseJob | None, now: datetime) -> bool:
    if job is None or job.started_at is None:
        return True
    return now >= job.started_at + retry_wait(job.attempts)


# 资料夹里的，自己先用着、后来才分享的，等审的时候也要读完；没审过就没送过的不会是「等待」
_may_read = or_(Document.review == ReviewStatus.APPROVED, Document.in_drive.is_(True))


def _retry_waiting(db: Session, kb: KbGateway, storage: FileStorage, limit: int, force: bool) -> tuple[int, bool]:
    """重试「等待」的：一份一份来，锁住那一行、送、马上提交。返回（送成几份，知识库是不是还连不上）。"""
    rows = db.execute(select(Document.id).where(
        Document.parse_status == ParseStatus.WAITING, _may_read).limit(limit)).all()
    ids = [r[0] for r in rows]
    db.commit()   # 放掉上面的读，后面每份自己一个事务
    # 最久没试过的排前面：一份总送不进去的文件不会一直挡在别人前头
    order: list[tuple[float, uuid.UUID]] = []
    for doc_id in ids:
        job = _latest_job(db, doc_id)
        order.append((job.started_at.timestamp() if job is not None and job.started_at else 0.0, doc_id))
    order.sort(key=lambda x: x[0])
    db.commit()
    done = 0
    for _, doc_id in order:
        # 锁住这一行再看一眼：别的进程（另一轮后台、别人手动催）正在送的就跳过，已经送过的也跳过
        doc = db.scalar(select(Document).where(
            Document.id == doc_id, Document.parse_status == ParseStatus.WAITING,
            _may_read)
            .with_for_update(skip_locked=True, of=Document)      # 只锁资料：连带查出来的资料库是外连接，PostgreSQL 不让锁
            .execution_options(populate_existing=True))
        if doc is None:
            db.commit()
            continue
        job = _latest_job(db, doc.id)
        if not force and not retry_due(job, utcnow()):
            db.commit()
            continue
        push(db, kb, storage, doc, job.queued_by if job is not None else doc.uploaded_by_id)
        still_waiting = doc.parse_status == ParseStatus.WAITING
        db.commit()   # 知识库给的编号立刻记下，别人再看到的就不是「还没送」
        if still_waiting:
            return done, True   # 还是连不上：这一轮不再读后面的原件
        done += 1
    return done, False


def sync_pending(db: Session, kb: KbGateway, storage: FileStorage, limit: int = 200, *, force: bool = False) -> int:
    """把还没读完的、等着重试的、开关没对上的都过一遍。返回动了几份。自己分段提交。

    - 同一个进程里已经有一轮在跑：直接返回 0，不排队、不重复干；
    - 「等待」的按次数拉长间隔再试（``force=True`` 是管理员手动催，不等间隔）；
    - 知识库一连不上就停，不会每份都等一遍超时。
    """
    if not _sync_lock.acquire(blocking=False):
        return 0
    try:
        return _sync_pending(db, kb, storage, limit, force)
    finally:
        _sync_lock.release()


def _sync_pending(db: Session, kb: KbGateway, storage: FileStorage, limit: int, force: bool) -> int:
    changed = 0
    busy = db.scalars(select(Document).where(
        Document.parse_status.in_(ParseStatus.BUSY), Document.kb_doc_id.is_not(None)).limit(limit)).all()
    try:
        for doc in busy:
            changed += 1 if refresh(db, kb, doc, strict=True) else 0
    except KbUnreachable:
        db.commit()
        return changed
    db.commit()

    done, down = _retry_waiting(db, kb, storage, limit, force)
    changed += done
    if down:
        return changed

    # 开关没对上的（上次关的时候知识库没连上）
    should = or_(Document.review == ReviewStatus.APPROVED, Document.in_drive.is_(True)) & Document.is_withdrawn.is_(False) & (
        Document.parse_status == ParseStatus.PARSED)
    mismatched = db.scalars(select(Document).where(
        Document.kb_doc_id.is_not(None),
        or_(should & Document.kb_enabled.is_(False), ~should & Document.kb_enabled.is_(True))).limit(limit)).all()
    for doc in mismatched:
        was = doc.kb_enabled
        ok = apply_enabled(kb, doc)
        changed += 1 if doc.kb_enabled != was else 0
        if not ok:
            break
    db.commit()
    return changed


def sync_once() -> int:
    """后台定时跑的那一下：自己开会话、自己提交。"""
    with session_scope() as db:
        return sync_pending(db, get_kb_gateway(), get_storage())
