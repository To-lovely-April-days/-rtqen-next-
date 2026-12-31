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


@pytest.fixture()
def rag():
    """真的客户端，对着照 v1.1.0 写的假 RAGFlow。"""
    import httpx

    from app.ragflow.client import RagflowGateway
    from tests.ragflow.fake_ragflow import FakeRagflow

    fake = FakeRagflow("k")
    gw = RagflowGateway(base_url="http://ragflow.test", api_key="k", transport=httpx.MockTransport(fake))
    gw.delete_wait = 0
    yield gw, fake
    gw.close()


def _docs(db, admin_client, kbs, *names):
    """几份审过、等着送的文件（老数据搬过来就是这样：没有送过的记录）。"""
    from app.modules.documents.models import Document, ParseJob

    out = [db.get(Document, uuid.UUID(upload_admin(admin_client, kbs["Private"], name=n)["docId"])) for n in names]
    for d in out:
        d.parse_status, d.kb_doc_id, d.kb_dataset_id, d.review = "Waiting", None, None, "Approved"
        db.query(ParseJob).filter(ParseJob.doc_id == d.id).delete()
    db.commit()
    return out


def test_a_refused_file_fails_with_a_reason_and_does_not_hold_up_the_rest(admin_client, kbs, db, rag, monkeypatch):
    gw, fake = rag
    docs = _docs(db, admin_client, kbs, "1.txt", "2.txt", "3.txt")
    real = fake._upload
    monkeypatch.setattr(fake, "_upload", lambda ds, r: __import__("httpx").Response(200, json={
        "code": 500, "message": "2.txt: file exceeds the maximum allowed size of 134217728 bytes"})
        if b'filename="2.txt"' in r.content else real(ds, r))
    kbsync.sync_pending(db, gw, get_storage())
    assert [d.parse_status for d in docs] == ["Parsed", "Failed", "Parsed"] and "太大" in docs[1].parse_error


def test_wps_files_are_told_to_be_saved_as_office(admin_client, kbs, db, rag):
    gw, fake = rag
    doc, = _docs(db, admin_client, kbs, "老方案.wps")
    kbsync.sync_pending(db, gw, get_storage())
    assert doc.parse_status == "Failed" and ".docx" in doc.parse_error and fake.docs == {}


def test_only_some_files_wait_inside_ragflow(admin_client, kbs, db, rag, monkeypatch):
    gw, fake = rag
    fake.instant = False
    monkeypatch.setattr(kbsync, "MAX_IN_FLIGHT", 2)
    docs = _docs(db, admin_client, kbs, "1.txt", "2.txt", "3.txt")
    kbsync.sync_pending(db, gw, get_storage())
    kbsync.sync_pending(db, gw, get_storage())
    assert sorted(d.parse_status for d in docs) == ["Queued", "Queued", "Waiting"] and len(fake.docs) == 2
    fake.finish_parsing(next(iter(fake.docs)))
    kbsync.sync_pending(db, gw, get_storage())
    assert sorted(d.parse_status for d in docs) == ["Parsed", "Queued", "Queued"]


def test_a_file_deleted_in_ragflow_is_sent_again_and_others_go_on(admin_client, kbs, db, rag):
    gw, fake = rag
    fake.instant = False
    a, b = _docs(db, admin_client, kbs, "1.txt", "2.txt")
    kbsync.sync_pending(db, gw, get_storage())
    del fake.docs[a.kb_doc_id]
    fake.finish_parsing(b.kb_doc_id)
    kbsync.sync_pending(db, gw, get_storage())
    assert (a.parse_status, a.kb_doc_id, b.parse_status) == ("Waiting", None, "Parsed")
    kbsync.sync_pending(db, gw, get_storage(), force=True)
    assert a.parse_status == "Queued" and a.kb_doc_id in fake.docs


def test_a_lost_answer_does_not_start_the_reading_over(admin_client, kbs, db, rag, monkeypatch):
    gw, fake = rag
    fake.instant = False
    doc, = _docs(db, admin_client, kbs, "1.txt")
    real = gw.parse

    def lost(*a):
        real(*a)
        raise TimeoutError

    with monkeypatch.context() as mp:
        mp.setattr(gw, "parse", lost)
        kbsync.sync_pending(db, gw, get_storage())
    assert doc.parse_status == "Waiting"
    parses = _count(gw, monkeypatch, "parse")
    kbsync.sync_pending(db, gw, get_storage(), force=True)
    assert doc.parse_status == "Queued" and parses == [] and len(fake.docs) == 1


def test_failed_reading_shows_ragflows_reason(admin_client, kbs, db, rag):
    gw, fake = rag
    fake.instant = False
    doc, = _docs(db, admin_client, kbs, "1.txt")
    kbsync.sync_pending(db, gw, get_storage())
    fake.finish_parsing(doc.kb_doc_id, "FAILED")
    kbsync.sync_pending(db, gw, get_storage())
    assert doc.parse_status == "Failed" and "文件打不开" in doc.parse_error


def test_switch_retry_flips_both_ways(admin_client, kbs, kb, db, monkeypatch):
    doc, = _docs(db, admin_client, kbs, "1.txt")
    kbsync.sync_pending(db, kb, get_storage())
    assert doc.kb_enabled
    doc.is_withdrawn = True
    db.commit()
    calls = _count(kb, monkeypatch, "set_enabled")
    kbsync.sync_pending(db, kb, get_storage())
    assert [c[2] for c in calls] == [True, False] and not doc.kb_enabled


def _job(db, doc):
    return kbsync._latest_job(db, doc.id)


def test_opening_the_page_of_a_waiting_file_does_not_strand_it(admin_client, kbs, db, rag, monkeypatch):
    gw, fake = rag
    doc, = _docs(db, admin_client, kbs, "1.txt")
    with monkeypatch.context() as mp:
        mp.setattr(gw, "parse", _refuse)
        kbsync.sync_pending(db, gw, get_storage())
    assert doc.parse_status == "Waiting" and doc.kb_doc_id
    assert kbsync.refresh(db, gw, doc) is False and doc.parse_status == "Waiting"
    kbsync.sync_pending(db, gw, get_storage(), force=True)
    assert doc.parse_status == "Parsed" and len(fake.docs) == 1


def _refuse(*a):
    from app.ragflow.client import RagflowError
    raise RagflowError("dataset not found", code=102, gone=True)       # 它数据库出毛病时也这么说


def test_a_file_ragflow_never_queued_is_sent_again(admin_client, kbs, db, rag):
    from datetime import timedelta
    gw, fake = rag
    fake.instant = False
    doc, = _docs(db, admin_client, kbs, "1.txt")
    kbsync.sync_pending(db, gw, get_storage())
    fake.docs[doc.kb_doc_id]["ingestion_status"] = "UNSTART"
    kbsync.sync_pending(db, gw, get_storage())
    assert doc.parse_status == "Queued"                                 # 刚送的，再等等
    _job(db, doc).started_at -= timedelta(minutes=5)
    db.commit()
    kbsync.sync_pending(db, gw, get_storage(), force=True)
    assert fake.docs[doc.kb_doc_id]["ingestion_status"] == "SCHEDULED" and len(fake.docs) == 1


def test_model_outage_while_reading_is_tried_again(admin_client, kbs, db, rag):
    gw, fake = rag
    fake.instant = False
    doc, = _docs(db, admin_client, kbs, "1.txt")
    kbsync.sync_pending(db, gw, get_storage())
    fake.finish_parsing(doc.kb_doc_id, "FAILED")
    fake.docs[doc.kb_doc_id]["latest_ingestion_event"] = {"message": "embed: dial tcp 172.17.0.1:8001: connect: connection refused"}
    kbsync.sync_pending(db, gw, get_storage())
    assert doc.parse_status == "Waiting"
    fake.instant = True
    kbsync.sync_pending(db, gw, get_storage(), force=True)
    assert doc.parse_status == "Parsed"


def test_reread_all_goes_in_small_lots_and_old_text_stays_until_its_turn(admin_client, kbs, db, rag, monkeypatch):
    gw, fake = rag
    docs = _docs(db, admin_client, kbs, "1.txt", "2.txt", "3.txt")
    kbsync.sync_pending(db, gw, get_storage())
    assert [d.parse_status for d in docs] == ["Parsed"] * 3
    fake.instant = False
    monkeypatch.setattr(kbsync, "MAX_IN_FLIGHT", 1)
    for d in docs:
        kbsync.ask_again(db, d, d.uploaded_by_id)
    db.commit()
    kbsync.sync_pending(db, gw, get_storage())
    assert sorted(d.parse_status for d in docs) == ["Parsed", "Parsed", "Queued"]
    left = next(d for d in docs if d.parse_status == "Parsed")
    kbsync.refresh(db, gw, left)                                        # 有人打开看：不能把「要重读」弄丢
    assert _job(db, left) is not None and _job(db, left).status == "Waiting"


def test_stuck_is_counted_from_when_it_was_sent(admin_client, kbs, db, rag):
    from datetime import timedelta
    gw, fake = rag
    fake.instant = False
    doc, = _docs(db, admin_client, kbs, "1.txt")
    kbsync.ask_again(db, doc, doc.uploaded_by_id)
    _job(db, doc).queued_at -= timedelta(days=5)                         # 在我们这边排了五天
    db.commit()
    kbsync.sync_pending(db, gw, get_storage())
    old = doc.kb_doc_id
    fake.finish_parsing(old, "RUNNING")
    assert not kbsync.is_stuck(db, doc)
    kbsync.push(db, gw, get_storage(), doc, doc.uploaded_by_id, "Reparse")
    assert doc.kb_doc_id == old                                         # 好好读着：不打断
    _job(db, doc).started_at -= timedelta(days=2)
    assert kbsync.is_stuck(db, doc)
    kbsync.push(db, gw, get_storage(), doc, doc.uploaded_by_id, "Reparse")
    assert doc.kb_doc_id != old and list(fake.docs) == [doc.kb_doc_id]


def test_what_could_not_be_deleted_is_deleted_later(admin_client, kbs, db, rag, monkeypatch):
    from app.modules.documents.models import KbRemoval
    from app.ragflow.client import RagflowError
    gw, fake = rag
    doc, = _docs(db, admin_client, kbs, "1.txt")
    kbsync.sync_pending(db, gw, get_storage())

    def down(*a):
        raise RagflowError("连不上")

    with monkeypatch.context() as mp:
        mp.setattr(gw, "delete_document", down)
        kbsync.remove(db, gw, doc.kb_dataset_id, doc.kb_doc_id)
        db.commit()
        kbsync.sync_pending(db, gw, get_storage())
    assert db.query(KbRemoval).count() == 1 and fake.docs
    kbsync.sync_pending(db, gw, get_storage())
    assert db.query(KbRemoval).count() == 0 and fake.docs == {}


def test_a_retry_goes_before_files_never_sent(admin_client, kbs, db, rag, monkeypatch):
    from datetime import timedelta
    gw, fake = rag
    fake.instant = False
    monkeypatch.setattr(kbsync, "MAX_IN_FLIGHT", 1)
    new, *old = _docs(db, admin_client, kbs, "新.txt", "1.txt", "2.txt", "3.txt")
    with monkeypatch.context() as mp:
        mp.setattr(gw, "parse", _refuse)
        kbsync.push(db, gw, get_storage(), new, new.uploaded_by_id)
    _job(db, new).started_at -= timedelta(hours=1)
    db.commit()
    kbsync.sync_pending(db, gw, get_storage())
    assert new.parse_status == "Queued" and {d.parse_status for d in old} == {"Waiting"}


def test_rereading_a_stuck_file_works_even_if_ragflow_will_not_let_go(admin_client, kbs, db, rag, monkeypatch):
    from datetime import timedelta

    from app.modules.documents.models import KbRemoval
    from app.ragflow.client import RagflowError
    gw, fake = rag
    fake.instant = False
    doc, = _docs(db, admin_client, kbs, "1.txt")
    kbsync.sync_pending(db, gw, get_storage())
    old = doc.kb_doc_id
    fake.finish_parsing(old, "RUNNING")
    _job(db, doc).started_at -= timedelta(days=2)
    db.commit()

    def busy(*a):
        raise RagflowError("正在读这份，没删掉", code=102)

    monkeypatch.setattr(gw, "delete_document", busy)
    kbsync.push(db, gw, get_storage(), doc, doc.uploaded_by_id, "Reparse")
    db.commit()
    assert doc.parse_status == "Queued" and doc.kb_doc_id != old
    assert [r.kb_doc_id for r in db.query(KbRemoval)] == [old]


def test_failed_sends_do_not_use_up_the_reading_retries(admin_client, kbs, db, rag):
    gw, fake = rag
    fake.instant = False
    doc, = _docs(db, admin_client, kbs, "1.txt")
    kbsync.sync_pending(db, gw, get_storage())
    _job(db, doc).attempts = 99
    db.commit()
    for n in range(kbsync.MAX_INFRA_TRIES + 1):
        assert doc.parse_status == "Queued", n
        fake.finish_parsing(doc.kb_doc_id, "FAILED")
        fake.docs[doc.kb_doc_id]["latest_ingestion_event"] = {"message": "connection refused"}
        kbsync.refresh(db, gw, doc)
        db.commit()
        if doc.parse_status == "Failed":
            break
        kbsync.push(db, gw, get_storage(), doc, doc.uploaded_by_id)
    assert doc.parse_status == "Failed" and n == kbsync.MAX_INFRA_TRIES
