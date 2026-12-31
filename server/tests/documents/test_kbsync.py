"""和知识库对账：列表页只问自己的进度；重试归后台一处做，有间隔、不重复上传。"""
from __future__ import annotations

import threading
import uuid
from datetime import timedelta

import pytest

from app.core import db as core_db
from app.core.db import utcnow
from app.modules.documents import kbsync
from app.modules.documents.storage import get_storage
from tests.documents.conftest import approve, doc_row, upload_admin, upload_mine


def _down(*a, **k):
    raise ConnectionError("知识库连不上")


def _waiting(emp, admin_client, kb, **kw) -> str:
    """一份审过、但送的时候知识库连不上的文件。"""
    r = upload_mine(emp, **kw)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(kb, "upload_document", _down)
        assert approve(admin_client, r["docId"]) == 1
    assert doc_row(r["docId"]).parse_status == "Waiting"
    return r["docId"]


def _count(kb, monkeypatch, name: str) -> list:
    calls: list = []
    real = getattr(kb, name)

    def wrapped(*a, **k):
        calls.append(a)
        return real(*a, **k)

    monkeypatch.setattr(kb, name, wrapped)
    return calls


def _age_jobs(seconds: int) -> None:
    from app.modules.documents.models import ParseJob

    with core_db.session_scope() as s:
        for j in s.query(ParseJob).all():
            j.started_at = utcnow() - timedelta(seconds=seconds)


def test_list_pages_do_not_push_or_touch_other_peoples_files(admin_client, auth_client, kbs, kb, monkeypatch):
    a, b = auth_client(role="presales"), auth_client(role="presales")
    doc = _waiting(a, admin_client, kb)
    uploads = _count(kb, monkeypatch, "upload_document")
    parses = _count(kb, monkeypatch, "parse")
    statuses = _count(kb, monkeypatch, "status")
    reads: list = []
    real_read = type(get_storage()).read
    monkeypatch.setattr(type(get_storage()), "read", lambda self, key: reads.append(key) or real_read(self, key))

    assert b.get("/api/my-files").json() == []
    assert [f["id"] for f in a.get("/api/my-files").json()] == [doc]
    assert admin_client.get("/api/documents/queue").json()[0]["status"] == "Waiting"
    assert admin_client.get("/api/publish").json() == []
    assert (uploads, parses, statuses, reads) == ([], [], [], [])
    assert doc_row(doc).parse_status == "Waiting" and doc_row(doc).kb_doc_id is None


def test_my_files_only_asks_about_my_own_busy_files(admin_client, auth_client, kb, monkeypatch):
    a, b = auth_client(role="presales"), auth_client(role="presales")
    ra, rb = upload_mine(a, name="甲.txt"), upload_mine(b, name="乙.txt")
    real_parse = kb.parse
    with monkeypatch.context() as mp:
        mp.setattr(kb, "parse", lambda dataset_id, doc_ids: None)      # 收下了，还没读完
        assert approve(admin_client, ra["docId"], rb["docId"]) == 2
    da, db_ = doc_row(ra["docId"]), doc_row(rb["docId"])
    assert da.parse_status == db_.parse_status == "Queued"
    real_parse(da.kb_dataset_id, [da.kb_doc_id, db_.kb_doc_id])
    statuses = _count(kb, monkeypatch, "status")

    assert b.get("/api/my-files").json()[0]["parseStatus"] == "Parsed"
    assert [c[1] for c in statuses] == [db_.kb_doc_id]                  # 只问了自己的
    assert doc_row(ra["docId"]).parse_status == "Queued"               # 别人的没动
    assert a.get("/api/my-files").json()[0]["parseStatus"] == "Parsed"


def test_list_page_stops_asking_once_the_kb_is_unreachable(admin_client, auth_client, kb, monkeypatch):
    a = auth_client(role="presales")
    docs = [upload_mine(a, name=f"{i}.txt")["docId"] for i in range(4)]
    with monkeypatch.context() as mp:
        mp.setattr(kb, "parse", lambda dataset_id, doc_ids: None)
        assert approve(admin_client, *docs) == 4
    calls: list = []

    def down(*args, **k):
        calls.append(args)
        raise ConnectionError("连不上")

    monkeypatch.setattr(kb, "status", down)
    assert len(a.get("/api/my-files").json()) == 4
    assert len(calls) == 1                                               # 问不到就停，不一份份等超时
    calls.clear()
    assert len(admin_client.get("/api/documents/queue").json()) == 4
    assert len(calls) == 1


def test_background_retry_backs_off_and_manual_sync_does_not(admin_client, auth_client, kb, db, monkeypatch):
    emp = auth_client(role="presales")
    doc = _waiting(emp, admin_client, kb)
    uploads = _count(kb, monkeypatch, "upload_document")
    storage = get_storage()

    # 刚试过：后台这一轮不碰它
    assert kbsync.sync_pending(db, kb, storage) == 0
    assert uploads == [] and doc_row(doc).parse_status == "Waiting"
    # 过了间隔：再送一次，成了
    _age_jobs(31)
    assert kbsync.sync_pending(db, kb, storage) == 1
    assert len(uploads) == 1 and doc_row(doc).parse_status == "Parsed"
    # 送过的不会再送
    assert kbsync.sync_pending(db, kb, storage) == 0 and len(uploads) == 1

    # 管理员手动催：不等间隔
    doc2 = _waiting(emp, admin_client, kb, name="二.txt")
    assert admin_client.post("/api/documents/sync").json() == {"updated": 1}
    assert doc_row(doc2).parse_status == "Parsed" and len(uploads) == 2


def test_retry_wait_grows_and_is_capped():
    assert [int(kbsync.retry_wait(n).total_seconds()) for n in (0, 1, 2, 3, 4, 5, 6, 50)] == [
        30, 30, 60, 120, 240, 480, 600, 600]


def test_retry_round_stops_at_the_first_failure_and_reads_no_more_files(admin_client, auth_client, kb, db, monkeypatch):
    emp = auth_client(role="presales")
    docs = [_waiting(emp, admin_client, kb, name=f"{i}.txt") for i in range(3)]
    _age_jobs(3600)
    storage = get_storage()
    reads: list = []
    real_read = type(storage).read
    monkeypatch.setattr(type(storage), "read", lambda self, key: reads.append(key) or real_read(self, key))
    with monkeypatch.context() as mp:
        mp.setattr(kb, "upload_document", _down)
        assert kbsync.sync_pending(db, kb, storage) == 0
    assert len(reads) == 1                                               # 第一份没送成就停
    assert {doc_row(d).parse_status for d in docs} == {"Waiting"}
    # 刚失败的那份排到后面、还在间隔里；另外两份这一轮送成
    assert kbsync.sync_pending(db, kb, storage) == 2
    assert sorted(doc_row(d).parse_status for d in docs) == ["Parsed", "Parsed", "Waiting"]


def test_only_one_sync_round_runs_at_a_time(admin_client, auth_client, kb, db, monkeypatch):
    """一轮正在送（卡在知识库那边）时，再来一轮直接返回，不会把同一份文件再传一遍。"""
    emp = auth_client(role="presales")
    doc = _waiting(emp, admin_client, kb)
    _age_jobs(3600)
    storage = get_storage()
    uploads: list = []
    real_upload = kb.upload_document
    inside, go = threading.Event(), threading.Event()

    def slow_upload(*a, **k):
        uploads.append(a)
        inside.set()
        assert go.wait(5)
        return real_upload(*a, **k)

    monkeypatch.setattr(kb, "upload_document", slow_upload)
    result: list = []
    t = threading.Thread(target=lambda: result.append(kbsync.sync_once()))
    t.start()
    try:
        assert inside.wait(5)
        assert kbsync.sync_pending(db, kb, storage, force=True) == 0     # 那一轮没完，这一轮不干
        assert len(uploads) == 1
    finally:
        go.set()
        t.join(10)
    assert result == [1] and len(uploads) == 1
    d = doc_row(doc)
    assert d.parse_status == "Parsed" and len([x for x in kb.docs.values()]) == 1


def test_switch_fixing_stops_when_the_kb_is_unreachable(admin_client, auth_client, kbs, kb, db, monkeypatch):
    docs = [upload_admin(admin_client, kbs["Private"], name=f"{i}.txt")["docId"] for i in range(3)]
    admin_client.post("/api/documents/parse", json={"docIds": docs})
    calls: list = []

    def down(*a, **k):
        calls.append(a)
        raise ConnectionError("连不上")

    monkeypatch.setattr(kb, "set_enabled", down)
    for d in docs:
        assert admin_client.post(f"/api/documents/{d}/withdraw").status_code == 204
    calls.clear()
    assert kbsync.sync_pending(db, kb, get_storage()) == 0
    assert len(calls) == 1


def test_push_recovers_after_the_dataset_was_deleted_in_ragflow(admin_client, kbs, kb, db):
    """接真的客户端（对着假 RAGFlow）：资料库在那边被删了，第一次送不进去先等着，下一轮重建资料库、重新传。"""
    import httpx

    from app.modules.documents.enums import ParseStatus
    from app.modules.documents.models import Document
    from app.ragflow.client import RagflowGateway
    from tests.ragflow.fake_ragflow import FakeRagflow

    fake = FakeRagflow("k")
    gw = RagflowGateway(base_url="http://ragflow.test", api_key="k", transport=httpx.MockTransport(fake))
    try:
        doc = db.get(Document, uuid.UUID(upload_admin(admin_client, kbs["Private"])["docId"]))
        doc.kb_doc_id = doc.kb_dataset_id = None
        kbsync.push(db, gw, get_storage(), doc, doc.uploaded_by_id)
        db.commit()
        old = doc.kb_dataset_id
        assert old in fake.datasets and doc.parse_status == ParseStatus.PARSED

        del fake.datasets[old]
        fake.docs.clear()
        kbsync.push(db, gw, get_storage(), doc, doc.uploaded_by_id)
        db.commit()
        assert doc.parse_status == ParseStatus.WAITING
        assert kbsync.sync_pending(db, gw, get_storage(), force=True) == 1
        assert doc.kb_dataset_id != old and doc.kb_dataset_id in fake.datasets and doc.kb_doc_id in fake.docs
        assert doc.parse_status == ParseStatus.PARSED
    finally:
        gw.close()
