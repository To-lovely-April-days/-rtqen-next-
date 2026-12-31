"""发布到公开库：复制一份、确认前查不到、撤回要写原因。"""
from __future__ import annotations

from tests.documents.conftest import doc_row, download_status, found_ids, upload_admin


def test_publish_is_a_copy_hidden_until_confirmed(admin_client, auth_client, kbs, kb, files_root, audit_rows):
    customer = auth_client(role="customer", kind="Customer")
    staff = auth_client(role="aftersales")
    src = upload_admin(admin_client, kbs["Private"], name="维护手册.txt", text="滤芯 更换 周期",
                       classification="Internal")["docId"]
    # 还没读完的不能发布
    early = admin_client.post("/api/publish", json={"docId": src})
    assert early.status_code == 422 and early.json()["code"] == "SOURCE_NOT_PARSED"
    admin_client.post("/api/documents/parse", json={"docIds": [src]})

    draft = admin_client.post("/api/publish", json={"docId": src}).json()
    assert set(draft) == {"recordId", "publicDocId"}
    copy = doc_row(draft["publicDocId"])
    assert (copy.kb_id, copy.classification, copy.is_withdrawn, copy.parse_status) == (
        kbs["Public"], "Public", True, "Parsed")                       # 副本密级一律公开；确认前下架着
    assert copy.file_key != doc_row(src).file_key and (files_root / copy.file_key).is_file()
    assert not kb.docs[copy.kb_doc_id].enabled
    assert found_ids(customer, "滤芯 更换") == set()
    row = admin_client.get("/api/publish").json()[0]
    assert (row["recordId"], row["sourceTitle"], row["status"], row["publicDocStatus"], row["operatorName"]) == (
        draft["recordId"], "维护手册", "待确认", "Parsed", "系统管理员")

    assert admin_client.post(f"/api/publish/{draft['recordId']}/confirm").status_code == 204
    assert found_ids(customer, "滤芯 更换") == {draft["publicDocId"]}
    assert download_status(customer, draft["publicDocId"]) == (200, None)
    assert download_status(customer, src) == (403, "FORBIDDEN_DOCUMENT")     # 原来那份客户照样拿不到
    assert admin_client.get("/api/publish").json()[0]["status"] == "已发布"
    assert found_ids(staff, "滤芯 更换") == {src, draft["publicDocId"]}

    # 撤回：要写原因；副本删掉、马上查不到；快照留着；原来那份不受影响
    no_reason = admin_client.post(f"/api/publish/{draft['recordId']}/withdraw", json={"reason": " "})
    assert no_reason.status_code == 422 and no_reason.json()["code"] == "WITHDRAW_REASON_REQUIRED"
    assert admin_client.post(f"/api/publish/{draft['recordId']}/withdraw", json={"reason": "含内部分机号"}).status_code == 204
    assert doc_row(draft["publicDocId"]) is None and copy.kb_doc_id not in kb.docs
    assert (files_root / copy.file_key).is_file()
    assert found_ids(customer, "滤芯 更换") == set() and found_ids(staff, "滤芯 更换") == {src}
    row = admin_client.get("/api/publish").json()[0]
    assert (row["status"], row["withdrawReason"], row["publicDocStatus"]) == ("已撤回", "含内部分机号", None)
    again = admin_client.post(f"/api/publish/{draft['recordId']}/withdraw", json={"reason": "再来"})
    assert again.json()["code"] == "PUBLISH_WITHDRAWN"
    assert admin_client.post(f"/api/publish/{draft['recordId']}/confirm").json()["code"] == "PUBLISH_WITHDRAWN"
    assert [r.action for r in audit_rows() if r.action.startswith("publish.")] == [
        "publish.draft", "publish.confirm", "publish.withdraw"]


def test_publish_rules(admin_client, auth_client, kbs):
    public = upload_admin(admin_client, kbs["Public"], name="已经公开.txt")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [public]})
    assert admin_client.post("/api/publish", json={"docId": public}).json()["code"] == "ALREADY_PUBLIC"
    assert auth_client(role="presales").get("/api/publish").status_code == 403

    src = upload_admin(admin_client, kbs["Private"])["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [src]})
    admin_client.put(f"/api/kbs/{kbs['Public']}", json={"name": "对外公开库", "isActive": False})
    assert admin_client.post("/api/publish", json={"docId": src}).json()["code"] == "NO_PUBLIC_KB"


def test_cannot_confirm_before_the_copy_is_read(admin_client, kbs, kb, monkeypatch):
    src = upload_admin(admin_client, kbs["Private"])["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [src]})
    real_parse = kb.parse
    with monkeypatch.context() as mp:
        mp.setattr(kb, "parse", lambda dataset_id, doc_ids: None)
        draft = admin_client.post("/api/publish", json={"docId": src}).json()
    r = admin_client.post(f"/api/publish/{draft['recordId']}/confirm")
    assert r.status_code == 422 and r.json()["code"] == "COPY_NOT_PARSED"
    copy = doc_row(draft["publicDocId"])
    real_parse(copy.kb_dataset_id, [copy.kb_doc_id])
    assert admin_client.post(f"/api/publish/{draft['recordId']}/confirm").status_code == 204
    assert kb.docs[copy.kb_doc_id].enabled


def test_unconfirmed_copy_cannot_be_put_live_by_unwithdraw(admin_client, auth_client, kbs, kb):
    """没确认的副本只靠「下架」挡着：资料管理员的「上架」不能替代发布那一页的确认。"""
    customer = auth_client(role="customer", kind="Customer")
    corpus = auth_client(role="presales", permissions=["corpus.manage"])
    assert corpus.get("/api/publish").status_code == 403
    src = upload_admin(admin_client, kbs["Private"], name="维护手册.txt", text="密封圈 更换 周期")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [src]})
    draft = admin_client.post("/api/publish", json={"docId": src}).json()
    copy = draft["publicDocId"]

    for who in (corpus, admin_client):
        r = who.post(f"/api/documents/{copy}/unwithdraw")
        assert r.status_code == 422 and r.json()["code"] == "PUBLISH_NOT_CONFIRMED"
    d = doc_row(copy)
    assert d.is_withdrawn and not kb.docs[d.kb_doc_id].enabled
    assert found_ids(customer, "密封圈 更换") == set()
    assert download_status(customer, copy) == (403, "FORBIDDEN_DOCUMENT")
    assert admin_client.get("/api/publish").json()[0]["status"] == "待确认"
    # 上传人也不能拿「最近删除」再「找回」来绕
    assert admin_client.delete(f"/api/drive/files/{copy}").status_code == 422
    assert admin_client.post(f"/api/drive/trash/{copy}/restore").status_code == 422
    assert doc_row(copy).is_withdrawn and doc_row(copy).deleted_at is None

    # 确认之后就是普通的公开文件：下架、再上架都行
    assert admin_client.post(f"/api/publish/{draft['recordId']}/confirm").status_code == 204
    assert found_ids(customer, "密封圈 更换") == {copy}
    assert corpus.post(f"/api/documents/{copy}/withdraw").status_code == 204
    assert found_ids(customer, "密封圈 更换") == set()
    assert corpus.post(f"/api/documents/{copy}/unwithdraw").status_code == 204
    assert found_ids(customer, "密封圈 更换") == {copy}


def _set(doc_id, **cols):
    import uuid

    from app.core import db as core_db
    from app.modules.documents.models import Document

    with core_db.session_scope() as s:
        d = s.get(Document, uuid.UUID(str(doc_id)))
        for k, v in cols.items():
            setattr(d, k, v)


def test_publisher_must_be_able_to_read_the_source(admin_client, auth_client, kbs, audit_rows):
    """只有「知识库管理」权限的人，不能靠发布把自己打不开的文件变成公开的。"""
    src = upload_admin(admin_client, kbs["Private"], text="客户底价")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [src]})
    publisher = auth_client(permissions=["kb.manage"], classifications=["Public"])
    r = publisher.post("/api/publish", json={"docId": src})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN_DOCUMENT"
    assert audit_rows("publish.draft")[-1].result == "Denied"
    # 只给本人看的，也一样
    _set(src, visibility="Owner", classification="Public")
    assert publisher.post("/api/publish", json={"docId": src}).json()["code"] == "DOC_NOT_FOUND"
    assert admin_client.get("/api/publish").json() == []
    _set(src, visibility="Company")
    assert publisher.post("/api/publish", json={"docId": src}).status_code == 200


def test_only_approved_current_sources_can_be_published(admin_client, kbs):
    from app.core.db import utcnow

    src = upload_admin(admin_client, kbs["Private"])["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [src]})

    def code(**body):
        return admin_client.post("/api/publish", json={"docId": src, **body}).json().get("code")

    for state, back, want in (
            ({"review": "Pending"}, {"review": "Approved"}, "SOURCE_NOT_APPROVED"),
            ({"review": "Rejected"}, {"review": "Approved"}, "SOURCE_NOT_APPROVED"),
            ({"deleted_at": utcnow()}, {"deleted_at": None}, "SOURCE_NOT_ACTIVE"),
            ({"superseded_at": utcnow()}, {"superseded_at": None}, "SOURCE_SUPERSEDED"),
            ({"is_withdrawn": True}, {"is_withdrawn": False}, "FORBIDDEN_DOCUMENT")):     # 下架的谁也打不开
        _set(src, **state)
        assert code() == want, state
        _set(src, **back)
    # 机密的要明确说「我知道是机密」
    _set(src, classification="Confidential")
    assert code() == "CONFIDENTIAL_NEEDS_CONFIRM" and admin_client.get("/api/publish").json() == []
    assert code(confirmConfidential=True) is None and len(admin_client.get("/api/publish").json()) == 1


def test_source_taken_back_after_the_draft(admin_client, auth_client, kbs):
    """做了草稿以后源文件收回、下架、删了：不能再确认；列表里不露它现在的名字。"""
    from app.core.db import utcnow

    src = upload_admin(admin_client, kbs["Private"], name="手册.txt")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [src]})
    rec = admin_client.post("/api/publish", json={"docId": src}).json()["recordId"]
    other = auth_client(permissions=["kb.manage"])
    for state, back in (({"visibility": "Owner"}, {"visibility": "Company"}), ({"is_withdrawn": True}, {"is_withdrawn": False}),
                        ({"deleted_at": utcnow()}, {"deleted_at": None}), ({"review": "Pending"}, {"review": "Approved"})):
        _set(src, **state)
        assert admin_client.post(f"/api/publish/{rec}/confirm").json()["code"] == "SOURCE_NOT_ACTIVE", state
        if "visibility" in state:
            _set(src, title="改了的私密名字")
            (row,) = other.get("/api/publish").json()
            assert row["sourceDocId"] is None and row["sourceTitle"] == "（源文档已删除或不再分享）"
        _set(src, **back)
    assert admin_client.post(f"/api/publish/{rec}/confirm").status_code == 204
