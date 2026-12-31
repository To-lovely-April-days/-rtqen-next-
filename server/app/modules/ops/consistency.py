"""知识库对账：我们库里记的状态，和知识库（RAGFlow）那边实际的样子对不对得上；对不上的重新送一遍。

老系统这里是「向量一致性」（换了向量化模型以后，旧向量要重算）。向量现在归 RAGFlow 管，
这一项换成了：列出两边对不上的文件，一键重新送进去。接口地址沿用老的，界面不用改地址。

对不上有这几种（``reason``）：
- ``never_pushed``：我们记的是「读完了」，可是没有知识库那边的编号（老数据搬过来的、知识库重装过）；
- ``missing``：知识库里没有这份文件了（包括它所在的那个库在知识库里被删了、知识库重装过）；
- ``not_parsed``：我们记的是「读完了」，知识库那边不是；
- ``chunks``：两边记的分块数不一样；
- ``dataset``：文件放在了别的库里（我们这边的资料库换过知识库那边的编号）；
- ``switch``：该查得到的关着，或者不该查到的开着。

两种查法：
- 快查（只看我们自己的库，不去问知识库）：查得出 ``never_pushed``、``dataset`` 和我们自己记着没对上的 ``switch``。页面一打开就用它；
- 细查（一份份去问知识库）：全部六种。文件多时要一会儿，结果留 10 分钟。
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import db as core_db
from app.core.kb_gateway import KbGateway
from app.modules.documents import formats, kbsync
from app.modules.documents.enums import DocVisibility, JobKind, ParseStatus, ReviewStatus
from app.modules.documents.models import Document
from app.modules.documents.storage import FileStorage

log = logging.getLogger("rtqen.ops.consistency")

REASONS = {
    "never_pushed": "记的是读完了，但没有送进过知识库",
    "missing": "知识库里没有这份文件了",
    "not_parsed": "知识库那边还没读完或没读成",
    "chunks": "两边记的分块数不一样",
    "dataset": "放在了知识库的另一个库里",
    "switch": "知识库那边的开关没对上",
}
DEEP_LIMIT = 5000            # 细查一次最多问这么多份
DEEP_KEEP_SECONDS = 600.0
SHOWN = 200                  # 清单最多给界面这么多条


@dataclass
class Mismatch:
    doc_id: uuid.UUID
    title: str
    file_name: str
    kb_name: str
    reason: str
    detail: str = ""
    private: bool = False            # 没分享的：只算份数，不列出来，管理员也不该知道是谁的哪一份

    def view(self) -> dict[str, Any]:
        return {"id": self.doc_id, "title": self.title, "fileName": self.file_name, "kbName": self.kb_name,
                "reason": self.reason, "reasonText": REASONS.get(self.reason, self.reason), "detail": self.detail}


@dataclass
class Report:
    deep: bool
    reachable: bool = True
    checked: int = 0
    truncated: bool = False
    items: list[Mismatch] = field(default_factory=list)
    at: float = field(default_factory=time.time)


def _expected_dataset(doc: Document) -> str | None:
    return doc.kb.kb_dataset_id if doc.kb is not None else None


def _candidates(db: Session, limit: int) -> list[Document]:
    """要对的文件：已经送进过知识库的，加上记着「读完了」的。业务模块自己维护的条目（没有原件）不算。"""
    rows = db.scalars(select(Document).where(
        (Document.kb_doc_id.is_not(None)) | (Document.parse_status == ParseStatus.PARSED))
        .order_by(Document.uploaded_at).limit(limit + 1)).all()
    return [d for d in rows if not d.is_virtual]


def _local_problem(doc: Document) -> tuple[str, str] | None:
    """不问知识库就看得出来的毛病。"""
    if not doc.kb_doc_id:
        if doc.parse_status == ParseStatus.PARSED and doc.review == ReviewStatus.APPROVED:
            return "never_pushed", ""
        return None
    want = _expected_dataset(doc)
    if want and doc.kb_dataset_id and doc.kb_dataset_id != want:
        return "dataset", f"现在在 {doc.kb_dataset_id}，应该在 {want}"
    if doc.parse_status not in ParseStatus.BUSY and doc.parse_status != ParseStatus.WAITING \
            and bool(doc.kb_enabled) != kbsync.should_be_enabled(doc):
        return "switch", "该开着" if kbsync.should_be_enabled(doc) else "该关着"
    return None


# RAGFlow 回的业务码里，这几个不是「这份文件不行」，是它自己不行或者不认我们：100 内部出错、500 服务出错、109/401/403 密钥不对
_KB_BROKEN_CODES = {100, 109, 401, 403, 500}


def kb_answered_no(e: Exception) -> bool:
    """这个错是不是「知识库有回应，只是不认这份文件 / 这个库」。

    真的 RAGFlow 客户端（app/ragflow/client.py）对所有出错都抛 RagflowError：连不上、超时时 ``code`` 和 ``status`` 都是 None；
    RAGFlow 回了业务码（比如资料库不存在、不是你的）时 ``code`` 是那个数。这里只按这两个属性认，不直接引用那个类。
    没有业务码的（连不上、超时、回的不是 JSON）、HTTP 5xx、密钥不对，都不算：那是知识库问不到。
    """
    code, status = getattr(e, "code", None), getattr(e, "status", None)
    if not isinstance(code, int) or isinstance(code, bool) or code in _KB_BROKEN_CODES:
        return False
    if isinstance(status, int) and (status in (401, 403) or status >= 500):
        return False
    return True


def check(db: Session, kb: KbGateway | None, *, deep: bool, limit: int = DEEP_LIMIT) -> Report:
    """对一遍。``deep=False`` 不碰知识库。知识库问不到（连不上、超时、密钥不对）：停下，
    ``reachable=False``，已经对出来的照样给。知识库有回应、只是不认某一份或某个库：那一份记「没有了」，接着对。"""
    report = Report(deep=deep)
    docs = _candidates(db, limit)
    if len(docs) > limit:
        docs, report.truncated = docs[:limit], True
    for doc in docs:
        report.checked += 1
        kb_name = doc.kb.name if doc.kb is not None else ""

        def add(reason: str, detail: str = "") -> None:
            private = doc.visibility == DocVisibility.OWNER  # noqa: B023 没分享的不露名字，管理员也一样
            title, file_name = ("（没分享的文件）", "") if private else (doc.title, doc.file_name)  # noqa: B023
            report.items.append(Mismatch(doc.id, title, file_name, kb_name, reason, detail, private))  # noqa: B023

        local = _local_problem(doc)
        if local is not None and (local[0] != "switch" or not deep):
            add(*local)
            continue
        if not deep or not doc.kb_doc_id or not doc.kb_dataset_id:
            continue
        if doc.parse_status in ParseStatus.BUSY or doc.parse_status == ParseStatus.WAITING:
            continue                                   # 正在读、等着重试的：后台那一轮在管
        try:
            st = kb.status(doc.kb_dataset_id, doc.kb_doc_id)      # type: ignore[union-attr]
        except KeyError:
            add("missing")
            continue
        except Exception as e:  # noqa: BLE001
            if kb_answered_no(e):
                # 知识库有回应，只是说这份文件、这个库它不认（库被删了、知识库重装过）：算「没有了」，接着对下一份
                add("missing", f"知识库说：{str(getattr(e, 'message', None) or e)[:200]}")
                continue
            log.warning("对账时知识库问不到：%s", e)      # 连不上、超时、密钥不对、它自己出错：别一份份等
            report.reachable = False
            break
        want = kbsync.should_be_enabled(doc)
        if doc.parse_status == ParseStatus.PARSED and st.state != "done":
            add("not_parsed", f"知识库那边是 {st.state}")
        elif bool(st.enabled) != want:
            add("switch", "该开着" if want else "该关着")
        elif doc.parse_status == ParseStatus.PARSED and int(st.chunk_count or 0) != int(doc.chunk_count or 0):
            add("chunks", f"我们记的 {doc.chunk_count}，知识库 {st.chunk_count}")
    return report


# ── 细查的结果留一会儿 ──────────────────────────────────────

_lock = threading.Lock()
_kept: tuple[Any, Report] | None = None


def keep(report: Report) -> None:
    global _kept
    with _lock:
        _kept = (core_db.get_engine(), report)


def kept() -> Report | None:
    with _lock:
        if _kept is None or _kept[0] is not core_db.get_engine():
            return None
        return _kept[1] if time.time() - _kept[1].at < DEEP_KEEP_SECONDS else None


def forget() -> None:
    global _kept
    with _lock:
        _kept = None


def view(report: Report, kb_label: str) -> dict[str, Any]:
    """给界面的样子。前三项的名字是老接口的（界面按它们显示一行数字），数的是「文件」不是「分块」。"""
    return {
        "currentModel": kb_label, "totalChunks": report.checked, "inconsistent": len(report.items),
        "unit": "documents", "deep": report.deep, "reachable": report.reachable, "truncated": report.truncated,
        "checkedAt": report.at, "private": sum(m.private for m in report.items),
        "items": [m.view() for m in report.items if not m.private][:SHOWN],
    }


# ── 重新送 ──────────────────────────────────────────────────

def repush(db: Session, kb: KbGateway, storage: FileStorage, by: uuid.UUID, items: list[Mismatch]) -> dict[str, int]:
    """把对不上的重新送一遍（排上队，后台慢慢送）。一份一提交；一份出错不耽误别的。返回排了几份、涉及多少分块、几份没成。"""
    pushed = switched = chunks = failed = 0
    for m in items:
        doc = db.get(Document, m.doc_id)
        if doc is None or doc.is_virtual:
            continue
        try:
            if m.reason == "switch":
                kbsync.apply_enabled(kb, doc, again=True)
                if bool(doc.kb_enabled) == kbsync.should_be_enabled(doc):
                    switched += 1
                else:
                    failed += 1
            elif doc.review != ReviewStatus.APPROVED or not formats.can_read(doc.file_name):
                # 不该在知识库里的（没审过）、读不了的格式：只把开关对上，不送
                kbsync.apply_enabled(kb, doc)
            else:
                before = int(doc.chunk_count or 0)
                if m.reason in ("missing", "never_pushed"):
                    doc.kb_doc_id = None                    # 那边没有了：当成没送过，重新上传
                    doc.kb_enabled = False
                    doc.parse_status = ParseStatus.WAITING
                kbsync.ask_again(db, doc, by)
                pushed += 1
                chunks += before
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            failed += 1
            log.exception("重新送进知识库时出错：%s", m.doc_id)
    kbsync.sync_pending(db, kb, storage, limit=10)      # 先送几份，剩下的后台接着送
    forget()
    return {"documents": pushed, "chunks": chunks, "switched": switched, "failed": failed}
