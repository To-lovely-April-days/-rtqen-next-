"""最近删除：删了同时下架、找回要重新审、彻底删、过 30 天自动清。"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from app.core import db as core_db
from app.core.db import utcnow
from tests.documents.conftest import approve, doc_row, found_ids, upload_admin, upload_mine
from tests.drive.conftest import items, mkdir, names, put


def _approved(client, admin_client, **kw) -> str:
    doc = put(client, **{"visibility": "Department", **kw})["id"]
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

    # 找回：重新交主管审，审过之前别人还是查不到（自己能查，知识库那边开着）
    assert b.post(f"/api/drive/trash/{doc}/restore").json()["code"] == "DOC_NOT_FOUND"
    assert a.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    d = doc_row(doc)
    assert (d.deleted_at, d.is_withdrawn, d.review, d.reviewed_at) == (None, False, "Pending", None)
    assert found_ids(b, "冷凝器 清洗") == set() and found_ids(a, "冷凝器 清洗") == {doc}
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


def test_library_file_goes_through_the_same_trash(org, admin_client, kb, files_root, audit_rows):
    """直接传进资料库（不在资料夹里）的文件：和资料夹里的一样，上传人能删到「最近删除」、能找回。"""
    a, b = org["a"], org["b"]
    doc = upload_mine(a, text="离心机 转鼓 动平衡")["docId"]
    assert approve(admin_client, doc) == 1
    row = doc_row(doc)
    assert found_ids(b, "离心机 转鼓") == {doc}
    assert b.delete(f"/api/drive/files/{doc}").json()["code"] == "DOC_NOT_FOUND"      # 只能动自己传的
    assert admin_client.delete(f"/api/drive/files/{doc}").json()["code"] == "DOC_NOT_FOUND"
    assert a.patch(f"/api/drive/files/{doc}", json={"visibility": "Owner"}).json()["code"] == "DOC_NOT_FOUND"

    assert a.delete(f"/api/drive/files/{doc}").status_code == 204
    d = doc_row(doc)
    assert d.deleted_at is not None and d.is_withdrawn
    assert not kb.docs[row.kb_doc_id].enabled and found_ids(b, "离心机 转鼓") == set()  # 知识库那边也关了
    assert found_ids(a, "离心机 转鼓") == set()
    assert (files_root / row.file_key).is_file()
    assert admin_client.get("/api/documents").json() == []
    listed = a.get("/api/drive/trash").json()
    assert [(t["id"], t["inDrive"]) for t in listed] == [(doc, False)]
    assert b.get("/api/drive/trash").json() == []
    assert audit_rows("drive.delete")[-1].target_id == doc
    assert admin_client.post(f"/api/documents/{doc}/unwithdraw").json()["code"] == "DOC_NOT_RESTORABLE"

    # 找回：回到资料库（不会跑进资料夹），重新交主管审，审过才又查得到
    assert b.post(f"/api/drive/trash/{doc}/restore").json()["code"] == "DOC_NOT_FOUND"
    assert a.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    d = doc_row(doc)
    assert (d.deleted_at, d.is_withdrawn, d.review, d.in_drive) == (None, False, "Pending", False)
    assert found_ids(b, "离心机 转鼓") == set() and items(a, a.user.id)["files"] == []
    assert audit_rows("drive.restore")[-1].target_id == doc
    assert approve(admin_client, doc) == 1
    assert doc_row(doc).kb_doc_id == row.kb_doc_id and kb.docs[row.kb_doc_id].enabled
    assert found_ids(b, "离心机 转鼓") == {doc}


def test_library_file_purge_and_thirty_day_cleanup(org, admin_client, kb, files_root):
    from app.modules.documents.models import Document

    a = org["a"]
    old, manual = (upload_mine(a, name=n, text=t)["docId"] for n, t in (("旧.txt", "旧的内容"), ("手动.txt", "手动的内容")))
    assert approve(admin_client, old, manual) == 2
    rows = {i: doc_row(i) for i in (old, manual)}
    # 没进「最近删除」的不能彻底删：审过的不能绕开这一步
    assert a.delete(f"/api/drive/trash/{manual}").json()["code"] == "DOC_NOT_FOUND"
    assert a.delete(f"/api/my-files/{manual}").json()["code"] == "DOC_ALREADY_APPROVED"
    for i in (old, manual):
        assert a.delete(f"/api/drive/files/{i}").status_code == 204
    assert a.delete(f"/api/drive/trash/{manual}").status_code == 204
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(old)).deleted_at = utcnow() - timedelta(days=30, minutes=1)
    assert a.get("/api/drive/trash").json() == []
    for i in (old, manual):
        assert doc_row(i) is None and rows[i].kb_doc_id not in kb.docs
        assert not (files_root / rows[i].file_key).exists()


def test_library_file_uploaded_by_the_admin_comes_back_as_it_was(org, admin_client, kb, kbs):
    """资料管理员传进资料库的本来就直接通过，找回也直接通过；没点过「提交解析」的不替他送。"""
    doc = upload_admin(admin_client, kbs["Private"], text="安全阀 起跳 压力")["docId"]
    assert admin_client.delete(f"/api/drive/files/{doc}").status_code == 204
    assert admin_client.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    d = doc_row(doc)
    assert (d.review, d.kb_doc_id, d.parse_status) == ("Approved", None, "NotParsed")

    assert admin_client.post(f"/api/documents/{doc}/parse").status_code < 300
    kb_doc_id = doc_row(doc).kb_doc_id
    admin_client.post("/api/documents/sync")
    assert found_ids(org["a"], "安全阀 起跳") == {doc}
    admin_client.delete(f"/api/drive/files/{doc}")
    assert not kb.docs[kb_doc_id].enabled and found_ids(org["a"], "安全阀 起跳") == set()
    admin_client.post(f"/api/drive/trash/{doc}/restore")
    assert kb.docs[kb_doc_id].enabled and found_ids(org["a"], "安全阀 起跳") == {doc}


def test_things_other_pages_own_stay_out_of_the_trash(org, admin_client, kbs):
    """发布到公开库的副本、业务模块自动写的条目、总部下发的共享库内容：不能从这里删。"""
    from app.modules.documents.models import Document, PublishRecord

    doc = upload_admin(admin_client, kbs["Public"])["docId"]
    with core_db.session_scope() as s:
        s.add(PublishRecord(source_doc_id=uuid.uuid4(), public_doc_id=uuid.UUID(doc), operator_id=uuid.uuid4(),
                            snapshot_key="x"))
    assert admin_client.delete(f"/api/drive/files/{doc}").json()["code"] == "PUBLISHED_COPY"

    case = upload_admin(admin_client, kbs["Private"], name="案例.txt", text="案例")["docId"]
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(case)).file_key = "virtual:case:1"
    assert admin_client.delete(f"/api/drive/files/{case}").json()["code"] == "VIRTUAL_DOC_NO_DELETE"

    shared = upload_admin(admin_client, kbs["Private"], name="共享.txt", text="共享")["docId"]
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(shared)).kb_id = kbs["Shared"]
    assert admin_client.delete(f"/api/drive/files/{shared}").json()["code"] == "SHARED_KB_READONLY"
    assert all(doc_row(i).deleted_at is None for i in (doc, case, shared))


@pytest.mark.parametrize("place", ["library", "drive", "folder"])
def test_restore_does_not_undo_an_admin_take_down(org, admin_client, kb, place):
    """资料管理员下架过的，删了再找回还是下架着：主管自己传的不用再审，也不能靠这一圈重新放出来。"""
    boss, a = org["boss"], org["a"]
    if place == "library":
        doc = upload_mine(boss, text="蒸馏塔 回流比")["docId"]
    else:
        folder = mkdir(boss, "塔") if place == "folder" else None
        doc = put(boss, text="蒸馏塔 回流比", visibility="Company", folderId=folder)["id"]
    assert found_ids(a, "蒸馏塔 回流比") == {doc}
    assert admin_client.post(f"/api/documents/{doc}/withdraw").status_code == 204
    assert boss.post(f"/api/documents/{doc}/unwithdraw").status_code == 403
    for _ in range(2):                                                    # 来回几次也一样
        if place == "folder" and doc_row(doc).folder_id is not None:
            assert boss.delete(f"/api/drive/folders/{folder}").json() == {"trashed": 1}
        else:
            assert boss.delete(f"/api/drive/files/{doc}").status_code == 204
        assert boss.post(f"/api/drive/trash/{doc}/restore").status_code == 204
        d = doc_row(doc)
        assert d.deleted_at is None and d.is_withdrawn and not kb.docs[d.kb_doc_id].enabled
        assert found_ids(a, "蒸馏塔 回流比") == set()
    # 只有资料管理员能重新上架；上架以后再删、再找回就照常
    assert admin_client.post(f"/api/documents/{doc}/unwithdraw").status_code == 204
    assert found_ids(a, "蒸馏塔 回流比") == {doc}
    boss.delete(f"/api/drive/files/{doc}")
    assert boss.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    assert found_ids(a, "蒸馏塔 回流比") == {doc}


def test_take_down_while_in_the_trash_also_sticks(org, admin_client):
    boss = org["boss"]
    doc = upload_mine(boss, text="离子交换 树脂")["docId"]
    boss.delete(f"/api/drive/files/{doc}")
    assert admin_client.post(f"/api/documents/{doc}/withdraw").status_code == 204
    assert boss.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    assert doc_row(doc).is_withdrawn and found_ids(org["a"], "离子交换 树脂") == set()


def test_approving_a_restored_file_keeps_it_down(org, admin_client):
    """普通员工找回要重新审：审过也不等于重新上架。"""
    a = org["a"]
    doc = _approved(a, admin_client, text="搪玻璃 修补", visibility="Company")
    admin_client.post(f"/api/documents/{doc}/withdraw")
    a.delete(f"/api/drive/files/{doc}")
    a.post(f"/api/drive/trash/{doc}/restore")
    assert doc_row(doc).review == "Pending" and approve(admin_client, doc) == 1
    assert doc_row(doc).is_withdrawn and found_ids(org["b"], "搪玻璃 修补") == set()
