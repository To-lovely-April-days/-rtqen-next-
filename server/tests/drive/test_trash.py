"""最近删除：删了同时下架、找回要重新审、彻底删、过 30 天自动清。"""
from __future__ import annotations

import uuid
from datetime import timedelta

from app.core import db as core_db
from app.core.db import utcnow
from tests.documents.conftest import approve, doc_row, found_ids, upload_mine
from tests.drive.conftest import items, mkdir, names, put


def _approved(client, admin_client, **kw) -> str:
    doc = put(client, **kw)["id"]
    assert approve(admin_client, doc) == 1
    return doc


def test_trash_takes_it_down_and_restore_needs_review_again(org, admin_client, kb, audit_rows):
    a, b = org["a"], org["b"]
    doc = _approved(a, admin_client, text="冷凝器 清洗 步骤", visibility="Department")
    kb_doc_id = doc_row(doc).kb_doc_id
    assert found_ids(b, "冷凝器 清洗") == {doc}
    assert b.delete(f"/api/drive/files/{doc}").json()["code"] == "DOC_NOT_FOUND"      # 别人的动不了
    assert a.delete(f"/api/drive/files/{doc}").status_code == 204
    d = doc_row(doc)
    assert d.deleted_at is not None and d.is_withdrawn and not kb.docs[kb_doc_id].enabled
    assert found_ids(b, "冷凝器 清洗") == set()
    assert items(a, a.user.id)["files"] == []
    listed = a.get("/api/drive/trash").json()
    assert [t["id"] for t in listed] == [doc] and listed[0]["deletedAt"] is not None
    assert b.get("/api/drive/trash").json() == []
    assert admin_client.get("/api/documents").json() == []
    assert audit_rows("drive.delete")[-1].detail == {"title": "说明"}
    assert a.delete(f"/api/drive/files/{doc}").json()["code"] == "DOC_NOT_FOUND"      # 已经在回收站里了

    # 找回：重新交主管审，审过之前还是查不到
    assert b.post(f"/api/drive/trash/{doc}/restore").json()["code"] == "DOC_NOT_FOUND"
    assert a.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    d = doc_row(doc)
    assert (d.deleted_at, d.is_withdrawn, d.review, d.reviewed_at) == (None, False, "Pending", None)
    assert not kb.docs[kb_doc_id].enabled and found_ids(b, "冷凝器 清洗") == set()
    assert audit_rows("drive.restore")[-1].detail == {"title": "说明", "review": "Pending"}
    # 再审过：不用重新送去读，直接放开
    assert approve(admin_client, doc) == 1
    assert doc_row(doc).kb_doc_id == kb_doc_id and kb.docs[kb_doc_id].enabled
    assert found_ids(b, "冷凝器 清洗") == {doc}
    r = a.post(f"/api/drive/trash/{doc}/restore")
    assert r.status_code == 422 and r.json()["code"] == "DOC_NOT_FOUND"


def test_head_restore_stays_approved(org):
    boss = org["boss"]
    doc = put(boss, text="主管 的 文件", visibility="Department")["id"]
    boss.delete(f"/api/drive/files/{doc}")
    assert found_ids(org["a"], "主管 的 文件") == set()
    assert boss.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    assert doc_row(doc).review == "Approved"
    assert found_ids(org["a"], "主管 的 文件") == {doc}


def test_restore_avoids_a_name_taken_meanwhile(org):
    a = org["a"]
    me = a.user.id
    f = mkdir(a, "方案")
    doc = put(a, "方案.txt", folderId=f)["id"]
    a.delete(f"/api/drive/files/{doc}")
    put(a, "方案.txt", folderId=f)                    # 删了以后又传了一份同名的
    assert a.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    d = doc_row(doc)
    assert (d.file_name, d.title, str(d.folder_id)) == ("方案 (2).txt", "方案 (2)", f)
    assert names(items(a, me, f)) == ["方案 (2).txt", "方案.txt"]


def test_purge_and_thirty_day_cleanup(org, admin_client, kb, files_root):
    from app.modules.documents.models import Document

    a = org["a"]
    old = _approved(a, admin_client, name="旧.txt")
    recent = _approved(a, admin_client, name="新.txt")
    manual = _approved(a, admin_client, name="手动.txt")
    rows = {i: doc_row(i) for i in (old, recent, manual)}
    for i in (old, recent, manual):
        a.delete(f"/api/drive/files/{i}")
    # 只能彻底删回收站里的、自己的
    live = _approved(a, admin_client, name="在用.txt")
    assert a.delete(f"/api/drive/trash/{live}").json()["code"] == "DOC_NOT_FOUND"
    assert org["b"].delete(f"/api/drive/trash/{manual}").json()["code"] == "DOC_NOT_FOUND"

    assert a.delete(f"/api/drive/trash/{manual}").status_code == 204
    assert doc_row(manual) is None and rows[manual].kb_doc_id not in kb.docs
    assert not (files_root / rows[manual].file_key).exists()

    # 过了 30 天的：本人打开「最近删除」时彻底删掉；差一点没到 30 天的留着
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(old)).deleted_at = utcnow() - timedelta(days=30, minutes=1)
        s.get(Document, uuid.UUID(recent)).deleted_at = utcnow() - timedelta(days=29, hours=23)
    assert org["b"].get("/api/drive/trash").json() == []          # 别人打开不会清我的
    assert doc_row(old) is not None
    assert [t["id"] for t in a.get("/api/drive/trash").json()] == [recent]
    assert doc_row(old) is None and rows[old].kb_doc_id not in kb.docs
    assert not (files_root / rows[old].file_key).exists()
    assert doc_row(recent) is not None and (files_root / rows[recent].file_key).is_file()


def test_admin_cannot_unwithdraw_a_trashed_file(org, admin_client):
    doc = _approved(org["a"], admin_client)
    org["a"].delete(f"/api/drive/files/{doc}")
    r = admin_client.post(f"/api/documents/{doc}/unwithdraw")
    assert r.status_code == 422 and r.json()["code"] == "DOC_NOT_RESTORABLE"


def test_library_file_never_goes_through_the_trash(org, admin_client, kb, files_root):
    """交到资料库（不在资料夹里）的文件：没有「最近删除」这条路，上传人不能绕道把审过的彻底删掉。"""
    from app.modules.documents.models import Document

    a = org["a"]
    doc = upload_mine(a, text="离心机 转鼓 动平衡")["docId"]
    assert approve(admin_client, doc) == 1
    row = doc_row(doc)
    assert a.delete(f"/api/my-files/{doc}").json()["code"] == "DOC_ALREADY_APPROVED"
    r = a.delete(f"/api/drive/files/{doc}")
    assert r.status_code == 422 and r.json()["code"] == "DOC_NOT_FOUND"
    assert a.delete(f"/api/drive/trash/{doc}").json()["code"] == "DOC_NOT_FOUND"
    assert a.post(f"/api/drive/trash/{doc}/restore").json()["code"] == "DOC_NOT_FOUND"
    assert a.patch(f"/api/drive/files/{doc}", json={"visibility": "Owner"}).json()["code"] == "DOC_NOT_FOUND"
    # 就算这一行不知怎么带上了删除时间（老数据），不在资料夹里的也不进「最近删除」、不会被 30 天清理带走
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(doc)).deleted_at = utcnow() - timedelta(days=31)
    assert a.get("/api/drive/trash").json() == []
    assert a.delete(f"/api/drive/trash/{doc}").json()["code"] == "DOC_NOT_FOUND"
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(doc)).deleted_at = None
    d = doc_row(doc)
    assert d is not None and not d.is_withdrawn and (files_root / row.file_key).is_file()
    assert kb.docs[row.kb_doc_id].enabled and found_ids(org["b"], "离心机 转鼓") == {doc}
    # 库里的文件也不出现在资料夹的列表里
    assert items(a, a.user.id)["files"] == []
