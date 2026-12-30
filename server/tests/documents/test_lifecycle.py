"""换新版本、回收站、找回、彻底删。"""
from __future__ import annotations

import uuid
from datetime import timedelta

from app.core import db as core_db
from app.core.db import utcnow
from tests.documents.conftest import approve, doc_row, download_status, found_ids, into_drive, upload_mine


def _approved(client, admin_client, **kw) -> str:
    r = upload_mine(client, **kw)
    assert approve(admin_client, r["docId"]) == 1
    return r["docId"]


# ── 换新版本 ──

def test_old_version_stays_until_the_new_one_is_approved(org, admin_client, kb):
    a, b = org["a"], org["b"]
    v1 = _approved(a, admin_client, name="操作规程.txt", text="规程 第一版 内容", visibility="Department")
    r = upload_mine(a, name="随便叫什么.txt", text="规程 第二版 内容", replaceId=v1)
    v2 = r["docId"]
    d2 = doc_row(v2)
    # 新版本沿用原来的名字、分享范围、密级；版本号加一；还要再审
    assert (d2.file_name, d2.title, d2.version, d2.replaces_id, d2.visibility, d2.review) == (
        "操作规程.txt", "操作规程", 2, uuid.UUID(v1), "Department", "Pending")
    # 新版本没通过之前：旧版照常查得到；自己的列表里只显示新的那份
    assert found_ids(b, "规程 内容") == {v1}
    mine = a.get("/api/my-files").json()
    assert [(m["id"], m["version"], m["olderLive"]) for m in mine] == [(v2, 2, True)]

    assert approve(admin_client, v2) == 1
    d1 = doc_row(v1)
    assert d1.superseded_at is not None and d1.is_withdrawn and not kb.docs[d1.kb_doc_id].enabled
    assert found_ids(b, "规程 内容") == {v2}
    assert download_status(a, v1) == (403, "FORBIDDEN_DOCUMENT")          # 换下来的旧版打不开了
    # 后台列表和统计都不再算旧版
    assert {r["id"] for r in admin_client.get("/api/documents").json()} == {v2}
    assert admin_client.get("/api/documents/stats").json()["total"]["count"] == 1
    assert [(m["id"], m["olderLive"]) for m in a.get("/api/my-files").json()] == [(v2, False)]


def test_head_new_version_replaces_at_once_and_keeps_chosen_departments(org, kb):
    boss = org["boss"]
    v1 = upload_mine(boss, name="台账.txt", text="台账 一月", visibility="Departments",
                     shareDeptIds=[str(org["sales"])])["docId"]
    assert found_ids(org["c"], "台账 一月") == {v1}
    v2 = upload_mine(boss, name="台账.md", text="台账 二月", replaceId=v1)
    assert (v2["review"], v2["version"], v2["fileName"]) == ("Approved", 2, "台账.md")     # 扩展名变了按新的
    assert doc_row(v1).superseded_at is not None
    assert found_ids(org["c"], "台账 一月") == set()
    assert found_ids(org["c"], "台账 二月") == {v2["docId"]}                              # 分享给的部门跟着带过来


def test_replace_rules(org, admin_client):
    a, b = org["a"], org["b"]
    v1 = _approved(a, admin_client)
    # 只能换自己的；别人的按「不存在」处理
    r = b.post("/api/my-files", files={"file": ("x.txt", b"x", "text/plain")}, data={"replaceId": v1})
    assert r.status_code == 422 and r.json()["code"] == "DOC_NOT_FOUND"
    two = a.post("/api/my-files", files=[("file", ("1.txt", b"1")), ("file", ("2.txt", b"2"))], data={"replaceId": v1})
    assert two.json()["code"] == "REPLACE_ONE_FILE"
    # 驳回的新版本不影响旧版
    v2 = upload_mine(a, text="新版", replaceId=v1)["docId"]
    admin_client.post("/api/documents/review/reject", json={"docIds": [v2], "reason": "内容不对"})
    assert doc_row(v1).superseded_at is None and not doc_row(v1).is_withdrawn


# ── 回收站 ──

def test_trash_takes_it_down_and_restore_needs_review_again(org, admin_client, kb, audit_rows):
    a, b = org["a"], org["b"]
    doc = _approved(a, admin_client, text="冷凝器 清洗 步骤")
    into_drive(doc)
    kb_doc_id = doc_row(doc).kb_doc_id
    assert b.post(f"/api/my-files/{doc}/trash").json()["code"] == "DOC_NOT_FOUND"      # 别人的动不了
    assert a.post(f"/api/my-files/{doc}/trash").status_code == 204
    d = doc_row(doc)
    assert d.deleted_at is not None and d.is_withdrawn and not kb.docs[kb_doc_id].enabled
    assert found_ids(b, "冷凝器 清洗") == set()
    assert a.get("/api/my-files").json() == []
    assert [t["id"] for t in a.get("/api/my-files/trash").json()] == [doc]
    assert admin_client.get("/api/documents").json() == []
    assert audit_rows("drive.delete")[-1].detail == {"title": "说明"}

    # 找回：重新交主管审，审过之前还是查不到
    assert a.post(f"/api/my-files/trash/{doc}/restore").status_code == 204
    d = doc_row(doc)
    assert (d.deleted_at, d.is_withdrawn, d.review, d.reviewed_at) == (None, False, "Pending", None)
    assert not kb.docs[kb_doc_id].enabled and found_ids(b, "冷凝器 清洗") == set()
    assert audit_rows("drive.restore")[-1].detail == {"title": "说明", "review": "Pending"}
    # 再审过：不用重新送去读，直接放开
    assert approve(admin_client, doc) == 1
    assert doc_row(doc).kb_doc_id == kb_doc_id and kb.docs[kb_doc_id].enabled
    assert found_ids(b, "冷凝器 清洗") == {doc}
    assert a.post(f"/api/my-files/trash/{doc}/restore").json()["code"] == "DOC_NOT_FOUND"


def test_head_restore_stays_approved(org, kb):
    boss = org["boss"]
    doc = upload_mine(boss, text="主管 的 文件")["docId"]
    into_drive(doc)
    boss.post(f"/api/my-files/{doc}/trash")
    assert found_ids(org["a"], "主管 的 文件") == set()
    assert boss.post(f"/api/my-files/trash/{doc}/restore").status_code == 204
    assert doc_row(doc).review == "Approved"
    assert found_ids(org["a"], "主管 的 文件") == {doc}


def test_purge_and_thirty_day_cleanup(org, admin_client, kb, files_root):
    from app.modules.documents.models import Document

    a = org["a"]
    old = _approved(a, admin_client, name="旧.txt")
    recent = _approved(a, admin_client, name="新.txt")
    manual = _approved(a, admin_client, name="手动.txt")
    into_drive(old, recent, manual)
    rows = {i: doc_row(i) for i in (old, recent, manual)}
    for i in (old, recent, manual):
        a.post(f"/api/my-files/{i}/trash")
    # 只能彻底删回收站里的
    live = _approved(a, admin_client, name="在用.txt")
    assert a.delete(f"/api/my-files/trash/{live}").json()["code"] == "DOC_NOT_FOUND"

    assert a.delete(f"/api/my-files/trash/{manual}").status_code == 204
    assert doc_row(manual) is None and rows[manual].kb_doc_id not in kb.docs
    assert not (files_root / rows[manual].file_key).exists()

    # 过了 30 天的：本人打开「最近删除」时彻底删掉
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(old)).deleted_at = utcnow() - timedelta(days=31)
    assert [t["id"] for t in a.get("/api/my-files/trash").json()] == [recent]
    assert doc_row(old) is None and rows[old].kb_doc_id not in kb.docs
    assert not (files_root / rows[old].file_key).exists()
    assert doc_row(recent) is not None and (files_root / rows[recent].file_key).is_file()


def test_admin_cannot_unwithdraw_a_trashed_file(org, admin_client):
    doc = _approved(org["a"], admin_client)
    into_drive(doc)
    org["a"].post(f"/api/my-files/{doc}/trash")
    r = admin_client.post(f"/api/documents/{doc}/unwithdraw")
    assert r.status_code == 422 and r.json()["code"] == "DOC_NOT_RESTORABLE"


def test_approved_library_file_cannot_be_trashed_or_purged_by_its_uploader(org, admin_client, kb, files_root):
    """交到资料库、审过的文件：上传人自己撤不了，也不能绕道「最近删除」把它彻底删掉。"""
    from app.modules.documents.models import Document

    a = org["a"]
    doc = _approved(a, admin_client, text="离心机 转鼓 动平衡")
    row = doc_row(doc)
    assert a.delete(f"/api/my-files/{doc}").json()["code"] == "DOC_ALREADY_APPROVED"
    r = a.post(f"/api/my-files/{doc}/trash")
    assert r.status_code == 422 and r.json()["code"] == "DOC_ALREADY_APPROVED"
    assert a.delete(f"/api/my-files/trash/{doc}").json()["code"] == "DOC_NOT_FOUND"
    assert a.post(f"/api/my-files/trash/{doc}/restore").json()["code"] == "DOC_NOT_FOUND"
    # 就算这一行不知怎么带上了删除时间（老数据），不在资料夹里的也不进「最近删除」、不会被 30 天清理带走
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(doc)).deleted_at = utcnow() - timedelta(days=31)
    assert a.get("/api/my-files/trash").json() == []
    assert a.delete(f"/api/my-files/trash/{doc}").json()["code"] == "DOC_NOT_FOUND"
    with core_db.session_scope() as s:
        s.get(Document, uuid.UUID(doc)).deleted_at = None
    d = doc_row(doc)
    assert d is not None and not d.is_withdrawn and (files_root / row.file_key).is_file()
    assert kb.docs[row.kb_doc_id].enabled and found_ids(org["b"], "离心机 转鼓") == {doc}
    # 还没通过的：没有「最近删除」，直接撤回
    pending = upload_mine(a, name="草稿.txt")["docId"]
    assert a.post(f"/api/my-files/{pending}/trash").json()["code"] == "DOC_NOT_IN_DRIVE"
    assert a.delete(f"/api/my-files/{pending}").status_code == 204
