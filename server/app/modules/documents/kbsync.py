"""和知识库（app.core.kb_gateway）之间的来回：送进去、看读到哪了、开关、删。

规矩：
- 审核通过才送；送之前先看格式读不读得了、开头对不对（加过密的在这里就拦下，给人看得懂的原因）；
- 知识库那边「开着」= 审过 + 读完 + 没下架；别的情况关着（正在读的不去动它，见 push）。资料夹里的例外：读过的，等审的时候也开着，
  上传人自己要用（别人查不查得到由 access.py 按审核状态挡）；
- 知识库连不上：状态记「等待」，不算失败，后台过一会儿自己再试；它明说永远不收的（格式、太大）才算失败；
- 知识库一次只读几份，后面的排着：最多放 MAX_IN_FLIGHT 份过去，剩下的留在我们这边等，急的不用排在几千份后面；
- 关不掉、删不掉也不会漏：查资料时范围和逐条复核都按我们自己库里的状态算。
"""
from __future__ import annotations

import logging
import re
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.db import session_scope, utcnow
from app.core.kb_gateway import KbGateway, get_kb_gateway
from app.modules.documents import formats
from app.modules.documents.enums import JobKind, JobStatus, ParseStatus, ReviewStatus
from app.modules.documents.models import Document, KbRemoval, KnowledgeBase, ParseJob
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


def _kb_down(e: Exception) -> bool:
    """这个错是「知识库这会儿用不了」（连不上、它自己坏了、不认密钥），还是它好好的、只是不答应这一份。"""
    code, status = getattr(e, "code", None), getattr(e, "status", None)
    if isinstance(e, KeyError) or getattr(e, "gone", False):
        return False
    return code is None or code in (109, 401) or (isinstance(status, int) and (status == 401 or status >= 500))


def _gone(e: Exception) -> bool:
    return isinstance(e, KeyError) or bool(getattr(e, "gone", False))


def apply_enabled(kb: KbGateway, doc: Document, *, again: bool = False) -> bool:
    """把知识库那边的开关对到该有的样子。没对上不抛错，记在 kb_enabled 上，后台再对。

    知识库用不了时返回 False，调用的地方可以据此不再一份份去试。
    ``again``：上次没成、这次是重试。RAGFlow 先记下开关、再去改每一段；第二步没成的话，再发一样的它以为早就是了，
    什么都不做。所以先拨到反面再拨回来。
    """
    if not doc.kb_doc_id or not doc.kb_dataset_id:
        doc.kb_enabled = False
        return True
    want = should_be_enabled(doc)
    try:
        if again:
            kb.set_enabled(doc.kb_dataset_id, doc.kb_doc_id, not want)
        kb.set_enabled(doc.kb_dataset_id, doc.kb_doc_id, want)
        doc.kb_enabled = want
        return True
    except Exception as e:  # noqa: BLE001 知识库连不上不能挡住撤回、删除这些操作
        log.exception("知识库开关没对上：%s → %s", doc.id, want)
        return not _kb_down(e)


def remove(db: Session, kb: KbGateway, dataset_id: str | None, kb_doc_id: str | None) -> None:
    """从知识库里删掉。这会儿删不掉就记一笔，后台接着删（查是查不到它的）。不提交，调用的地方自己提交。"""
    if not dataset_id or not kb_doc_id:
        return
    try:
        kb.delete_document(dataset_id, kb_doc_id)
    except Exception:  # noqa: BLE001
        log.exception("知识库里的文件没删掉，后台接着删：%s / %s", dataset_id, kb_doc_id)
        db.add(KbRemoval(dataset_id=dataset_id, kb_doc_id=kb_doc_id))


def _finish_removals(db: Session, kb: KbGateway, limit: int = 20) -> None:
    """上次没删掉的接着删。最久没试的在前。"""
    for row in db.scalars(select(KbRemoval).order_by(KbRemoval.tried_at).limit(limit)).all():
        try:
            kb.delete_document(row.dataset_id, row.kb_doc_id)
        except Exception as e:  # noqa: BLE001
            if _kb_down(e):
                break
            row.tried_at = utcnow()
        else:
            db.delete(row)
    db.commit()


STUCK_AFTER = timedelta(hours=24)


def is_stuck(db: Session, doc: Document) -> bool:
    """送过去一天还没读完：多半是那边中途出过事，不会再有结果了。这种要让人删得掉、重读得了。
    从真的送过去那会儿算，不是从排上队算：几千份排上几天是正常的。"""
    job = _latest_job(db, doc.id)
    return job is not None and job.started_at is not None and utcnow() - job.started_at > STUCK_AFTER


def ask_again(db: Session, doc: Document, by: uuid.UUID) -> None:
    """记一笔「重新读」，由后台按 MAX_IN_FLIGHT 慢慢送：几千份一起送，会把后来的都堵在后面。
    轮到之前，读过的那份照样查得到。不提交。"""
    job = _latest_job(db, doc.id)
    if job is None:
        db.add(ParseJob(id=uuid.uuid4(), doc_id=doc.id, kind=JobKind.REPARSE, status=JobStatus.WAITING,
                        queued_by=by, queued_at=utcnow()))
    else:
        job.kind, job.status, job.started_at, job.attempts = JobKind.REPARSE, JobStatus.WAITING, None, 0
        job.read_failures = 0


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
    return _push(db, kb, storage, doc, queued_by, kind) not in ("stored", "failed")


def _push(db: Session, kb: KbGateway, storage: FileStorage, doc: Document, queued_by: uuid.UUID, kind: str) -> str:
    """送一份。stored 只存档 / failed 读不了 / sent 送到了 / down 知识库用不了 / held 知识库好好的，这份这会儿没收。"""
    if not formats.can_read(doc.file_name):
        doc.parse_status = ParseStatus.STORED_ONLY
        doc.parse_error = None
        return "stored"

    job = _latest_job(db, doc.id)
    retrying = job is not None
    if job is None:
        job = ParseJob(id=uuid.uuid4(), doc_id=doc.id, kind=kind, queued_by=queued_by, queued_at=utcnow())
        db.add(job)
    if kind == JobKind.REPARSE:
        job.kind = kind                              # 这次没送成的话，下次再送也要记得是重读
    stuck, sent_at = is_stuck(db, doc), job.started_at
    job.attempts = (job.attempts or 0) + 1
    job.started_at = utcnow()
    job.last_error = None

    try:
        data = storage.read(doc.file_key)
    except OSError:
        _fail(doc, job, MSG_FILE_MISSING)
        return "failed"
    problem = formats.head_problem(doc.file_name, data[:64])
    if problem is not None:
        _fail(doc, job, problem)
        return "failed"

    kb_row = doc.kb
    before = doc.parse_status
    again = JobKind.REPARSE in (kind, job.kind)
    try:
        ds = ensure_dataset(kb, kb_row)
        if doc.kb_doc_id and doc.kb_dataset_id and doc.kb_dataset_id != ds:
            remove(db, kb, doc.kb_dataset_id, doc.kb_doc_id)
            doc.kb_doc_id = None
        if doc.kb_doc_id:
            # 以前送过：先看它在那边怎么样了。上次可能送到了、只是没等到回话
            try:
                state = kb.status(ds, doc.kb_doc_id).state
            except KeyError:
                doc.kb_doc_id, state = None, ""      # 那边已经没有了，重新传
            if again and state == "running" and stuck:
                remove(db, kb, ds, doc.kb_doc_id)        # 卡死的它不让重读，只能丢下重传；这会儿删不掉就后台接着删
                doc.kb_doc_id = None
            elif state == "running" or (not again and (state == "queued" or (state == "done" and retrying))):
                doc.parse_status = ParseStatus.QUEUED
                doc.parse_error = None
                job.status = JobStatus.RUNNING
                job.started_at = sent_at or job.started_at      # 早就送过去了，时间从那会儿算
                refresh(db, kb, doc, job)
                return "sent"
        if not doc.kb_doc_id:
            doc.kb_doc_id = kb.upload_document(ds, doc.file_name, data, {
                "rtqen_doc_id": str(doc.id), "kb_id": str(doc.kb_id),
                "classification": doc.classification, "title": doc.title,
            })
            doc.kb_dataset_id = ds
            doc.kb_enabled = True                    # 刚传上去的，那边默认就是开着
        # 读之前要开着：关着读出来的每一段都是关的，读完再开，段数过万的它开不了。
        # 没读完的本来就谁也查不到（access.py 只认「读完了」的），不靠这个开关挡
        if not doc.kb_enabled:
            kb.set_enabled(ds, doc.kb_doc_id, True)
            doc.kb_enabled = True
        kb.parse(ds, [doc.kb_doc_id])
    except Exception as e:  # noqa: BLE001 知识库连不上：等着，不算失败
        refused = getattr(e, "refused", None)
        if refused:
            _fail(doc, job, refused)
            return "failed"
        # 就算它说「没有这份」也不在这里丢掉编号：它自己数据库出毛病时也这么说。下一轮先问状态，真没有了再重新传
        log.warning("%s 没送进知识库，先等着：%s", doc.id, e)
        down = _kb_down(e)
        _wait(doc, job, f"知识库暂时连不上，稍后自动再试（{type(e).__name__}）" if down
              else f"知识库这次没收，稍后自动再试：{e}"[:500])
        if again and before == ParseStatus.PARSED and doc.kb_doc_id:
            doc.parse_status = before                # 重读没送成：读过的那份还在，照样能查
        return "down" if down else "held"

    doc.parse_status = ParseStatus.QUEUED
    doc.parse_error = None
    job.status = JobStatus.RUNNING
    refresh(db, kb, doc, job)
    return "sent"


class KbUnreachable(Exception):
    """知识库这会儿问不到。只在 ``refresh(..., strict=True)`` 时抛，让调用的地方别再一份份去问。"""


def refresh(db: Session, kb: KbGateway, doc: Document, job: ParseJob | None = None, *, strict: bool = False) -> bool:
    """去知识库看这份读到哪了，记回我们的库。返回状态有没有变。不提交。

    只问状态，不重新上传、不读原件。问不到：平时当没变；``strict=True`` 时抛 KbUnreachable。
    """
    if not doc.kb_doc_id or not doc.kb_dataset_id or doc.parse_status == ParseStatus.WAITING:
        return False                                 # 等着送的由后台管：那边现在的样子是上一次的
    before = (doc.parse_status, doc.kb_enabled, doc.chunk_count)
    job = job if job is not None else _latest_job(db, doc.id)
    if job is not None and job.status == JobStatus.WAITING and doc.parse_status not in ParseStatus.BUSY:
        job = None                                   # 排着要重读、还没送的：现在看到的不是它的结果
    try:
        st = kb.status(doc.kb_dataset_id, doc.kb_doc_id)
    except KeyError:                                 # 有人在那边删了：重新送
        log.warning("%s 在知识库里没有了，重新送", doc.id)
        doc.kb_doc_id, doc.kb_enabled = None, False
        _wait(doc, job, "知识库里没有这份了，稍后自动重新送")
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("问不到 %s 读到哪了：%s", doc.id, e)
        if strict and _kb_down(e):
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
        want = should_be_enabled(doc)
        if bool(st.enabled) != want:
            apply_enabled(kb, doc)
        elif before[0] != ParseStatus.PARSED:        # 早就读完的不凭这个认：它可能只记下了开关、没改到每一段
            doc.kb_enabled = want
    elif (st.state == "failed" and doc.parse_status in ParseStatus.BUSY and job is not None
          and (job.read_failures or 0) < MAX_INFRA_TRIES and _INFRA.search(st.message or "")):
        # 不是文件的毛病，是它要用的模型那会儿连不上：过一会儿再读
        _wait(doc, job, f"知识库读的时候出了岔子，稍后自动再试：{st.message}"[:500])
        job.read_failures = (job.read_failures or 0) + 1
        job.started_at, job.attempts = utcnow(), job.read_failures      # 隔多久再试也按这个数
    elif st.state == "failed":
        _fail(doc, job, (st.message or "").strip() or MSG_NO_REASON)
        apply_enabled(kb, doc)
    elif st.state == "running":
        doc.parse_status = ParseStatus.PARSING
        if job is not None:
            job.status = JobStatus.RUNNING
    elif st.state == "pending" and (job is None or job.started_at is None
                                    or utcnow() - job.started_at > timedelta(minutes=2)):
        _wait(doc, job, "知识库那边没有开始读，稍后自动再送")     # 那边根本没在排队：干等着不会有结果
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
MAX_IN_FLIGHT = 50
MAX_INFRA_TRIES = 20
_INFRA = re.compile(r"connection (refused|reset)|no such host|timed? ?out|deadline exceeded|service unavailable"
                    r"|bad gateway|\b50[234]\b", re.I)
MAX_HELD = 5              # 一轮里连着这么多份没收：多半是那边有毛病，这一轮先停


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


# 等着送的：没送成的，加上记了「重新读」、原来那份还在用的
_to_send = and_(_may_read, or_(
    Document.parse_status == ParseStatus.WAITING,
    and_(Document.parse_status.in_((ParseStatus.PARSED, ParseStatus.FAILED)),
         select(ParseJob.id).where(ParseJob.doc_id == Document.id, ParseJob.kind == JobKind.REPARSE,
                                   ParseJob.status == JobStatus.WAITING).exists())))


def _by_last_try() -> Any:
    """每份文件上次送是什么时候（正在进行的那条记录）。排序用：最久的在前，一份老不成的不会一直挡着别人。"""
    return (select(ParseJob.doc_id, func.max(ParseJob.started_at).label("at"))
            .where(ParseJob.status.in_(JobStatus.ACTIVE)).group_by(ParseJob.doc_id).subquery())


def _retry_waiting(db: Session, kb: KbGateway, storage: FileStorage, limit: int, force: bool) -> tuple[int, bool]:
    """重试「等待」的：一份一份来，锁住那一行、送、马上提交。返回（送成几份，知识库是不是还连不上）。"""
    last = _by_last_try()
    # 卡死的不占名额，不然攒够了就谁也送不进去了
    room = MAX_IN_FLIGHT - int(db.scalar(select(func.count()).select_from(Document).join(
        last, last.c.doc_id == Document.id).where(
        Document.parse_status.in_(ParseStatus.BUSY), Document.kb_doc_id.is_not(None),
        last.c["at"] > utcnow() - STUCK_AFTER)) or 0)
    # 送过、没成的先来（不多，而且各有各的间隔）：不然新传的文件碰上一次小毛病，就排到几千份老文件后面去了
    rows = select(Document.id).outerjoin(last, last.c.doc_id == Document.id).where(_to_send)
    ids = [*db.scalars(rows.where(last.c["at"].is_not(None)).order_by(last.c["at"]).limit(limit)).all(),
           *db.scalars(rows.where(last.c["at"].is_(None))
                       .order_by(Document.is_withdrawn, Document.uploaded_at.desc()).limit(limit)).all()]
    db.commit()   # 放掉上面的读，后面每份自己一个事务
    done = held = 0
    for doc_id in ids:
        if room <= 0:
            break
        # 锁住这一行再看一眼：别的进程（另一轮后台、别人手动催）正在送的就跳过，已经送过的也跳过
        doc = db.scalar(select(Document).where(
            Document.id == doc_id, _to_send)
            .with_for_update(skip_locked=True, of=Document)      # 只锁资料：连带查出来的资料库是外连接，PostgreSQL 不让锁
            .execution_options(populate_existing=True))
        if doc is None:
            db.commit()
            continue
        job = _latest_job(db, doc.id)
        if not force and not retry_due(job, utcnow()):
            db.commit()
            continue
        result = _push(db, kb, storage, doc, job.queued_by if job is not None else doc.uploaded_by_id, JobKind.PARSE)
        if doc.parse_status in ParseStatus.BUSY:
            room -= 1
        db.commit()   # 知识库给的编号立刻记下，别人再看到的就不是「还没送」
        if result == "down":
            return done, True   # 还是连不上：这一轮不再读后面的原件
        if result == "held":
            held += 1
            if held >= MAX_HELD:
                break
            continue
        held = 0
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
    last = _by_last_try()
    busy = db.scalars(select(Document).outerjoin(last, last.c.doc_id == Document.id).where(
        Document.parse_status.in_(ParseStatus.BUSY), Document.kb_doc_id.is_not(None))
        .order_by(last.c["at"].asc().nulls_first(), Document.uploaded_at).limit(limit)).all()
    try:
        for doc in busy:
            changed += 1 if refresh(db, kb, doc, strict=True) else 0
    except KbUnreachable:
        db.commit()
        return changed
    db.commit()

    _finish_removals(db, kb)
    done, down = _retry_waiting(db, kb, storage, limit, force)
    changed += done
    if down:
        return changed

    # 开关没对上的（上次关的时候知识库没连上）
    should = or_(Document.review == ReviewStatus.APPROVED, Document.in_drive.is_(True)) & Document.is_withdrawn.is_(False) & (
        Document.parse_status == ParseStatus.PARSED)
    mismatched = db.scalars(select(Document).where(
        Document.kb_doc_id.is_not(None),
        Document.parse_status.not_in((*ParseStatus.BUSY, ParseStatus.WAITING)),      # 正在读的它不让动，读完时会对
        or_(should & Document.kb_enabled.is_(False), ~should & Document.kb_enabled.is_(True))).limit(limit)).all()
    for doc in mismatched:
        was = doc.kb_enabled
        ok = apply_enabled(kb, doc, again=True)
        changed += 1 if doc.kb_enabled != was else 0
        if not ok:
            break
    db.commit()
    return changed


def sync_once() -> int:
    """后台定时跑的那一下：自己开会话、自己提交。"""
    with session_scope() as db:
        return sync_pending(db, get_kb_gateway(), get_storage())
