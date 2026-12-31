"""资料库里的一份：默认全公司能查，资料管理员可以设成只给某个部门。"""
from __future__ import annotations

import uuid

import pytest

from tests.documents.conftest import approve, doc_row, found_ids, into_drive, upload_admin, upload_mine


@pytest.fixture()
def doc(admin_client, kbs, kb):
    d = upload_admin(admin_client, kbs["Private"], text="华东 分公司 报价口径")["docId"]
    assert admin_client.post("/api/documents/parse", json={"docIds": [d]}).status_code == 200
    return d


def share(client, doc_id, visibility: str, *depts):
    return client.put(f"/api/documents/{doc_id}/share",
                      json={"visibility": visibility, "shareDeptIds": [str(d) for d in depts]})


def test_library_file_can_be_limited_to_departments(org, admin_client, doc, audit_rows):
    everyone = [org["a"], org["b"], org["c"], org["loner"]]
    assert all(found_ids(c, "分公司 报价口径") == {doc} for c in everyone)              # 默认全公司

    assert share(admin_client, doc, "Departments", org["sales"]).status_code == 204
    assert found_ids(org["c"], "分公司 报价口径") == {doc}                               # 下级部门的人也算
    assert all(found_ids(c, "分公司 报价口径") == set() for c in (org["a"], org["b"], org["loner"]))
    assert org["a"].get(f"/api/files/{doc}").status_code == 403                           # 原件也打不开
    (row,) = admin_client.get("/api/documents").json()
    assert (row["visibility"], row["shareDepts"], row["inDrive"], row["kbTier"]) == (
        "Departments", [{"id": str(org["sales"]), "name": "销售中心"}], False, "Private")
    assert audit_rows("doc.share")[-1].detail == {"title": "手册", "visibility": "Departments", "shareDepts": 1}

    assert share(admin_client, doc, "Company").status_code == 204                         # 改回来
    assert all(found_ids(c, "分公司 报价口径") == {doc} for c in everyone)
    assert admin_client.get("/api/documents").json()[0]["shareDepts"] is None


def test_what_staff_put_in_the_library_can_be_limited_too(org, admin_client):
    d = upload_mine(org["a"], text="搅拌桨 选型")["docId"]
    assert approve(admin_client, d) == 1
    assert share(admin_client, d, "Departments", org["sales"]).status_code == 204
    assert found_ids(org["b"], "搅拌桨 选型") == set() and found_ids(org["c"], "搅拌桨 选型") == {d}


def test_bad_requests(org, admin_client, doc):
    def code(r) -> str:
        assert r.status_code == 422, r.text
        return r.json()["code"]

    assert code(share(admin_client, doc, "Departments")) == "SHARE_DEPTS_REQUIRED"
    assert code(share(admin_client, doc, "Departments", uuid.uuid4())) == "SHARE_DEPT_NOT_FOUND"
    assert code(share(admin_client, doc, "Owner")) == "VISIBILITY_INVALID"
    assert code(share(admin_client, uuid.uuid4(), "Company")) == "DOC_NOT_FOUND"
    assert share(org["boss"], doc, "Company").status_code == 403                          # 要资料管理的权限
    assert doc_row(doc).visibility == "Company"
    admin_client.delete(f"/api/drive/files/{doc}")
    assert code(share(admin_client, doc, "Company")) == "DOC_NOT_FOUND"


def test_drive_public_and_foreign_shared_files_are_left_alone(org, admin_client, kbs):
    d = upload_mine(org["a"])["docId"]
    into_drive(d)
    assert share(admin_client, d, "Company").json()["code"] == "DRIVE_SCOPE_BY_OWNER"     # 归上传的人自己定
    with_public = _public_doc(kbs["Public"])
    assert share(admin_client, with_public, "Departments", org["tech"]).json()["code"] == "PUBLIC_DOC_SCOPE"


def _public_doc(kb_id) -> str:
    from app.core import db as core_db
    from app.modules.documents.models import Document

    with core_db.session_scope() as s:
        row = Document(id=uuid.uuid4(), kb_id=kb_id, file_name="公开.txt", title="公开", file_key="k",
                       uploaded_by_id=uuid.uuid4())
        s.add(row)
        return str(row.id)


def test_department_tree_for_the_picker(org, admin_client):
    rows = {r["name"]: r for r in admin_client.get("/api/documents/share/departments").json()}
    assert rows["华东组"]["parentId"] == str(org["sales"]) and rows["技术部"]["members"] == 3
    assert org["a"].get("/api/documents/share/departments").status_code == 403
