"""文件夹：建、改名、挪、删；别人的只能看。"""
from __future__ import annotations

import uuid

from tests.documents.conftest import doc_row, found_ids
from tests.drive.conftest import items, mkdir, names, put


def test_create_list_and_name_rules(org):
    a = org["a"]
    me = a.user.id
    r = a.post("/api/drive/folders", json={"name": "  技术协议  "})
    assert r.status_code == 200
    top = r.json()
    assert (top["name"], top["parentId"], top["files"], top["pending"]) == ("技术协议", None, 0, 0)
    sub = mkdir(a, "2025", top["id"])
    # 同一层不能重名（不分大小写）；不同层可以
    mkdir(a, "ABC")
    dup = a.post("/api/drive/folders", json={"name": "abc"})
    assert dup.status_code == 422 and dup.json()["code"] == "FOLDER_NAME_TAKEN"
    assert "abc" in dup.json()["message"]
    mkdir(a, "abc", top["id"])
    # 名字：斜杠去掉；空的、只有点的不行；太长截到 60
    assert a.post("/api/drive/folders", json={"name": "x/y\\z"}).json()["name"] == "xyz"
    for bad in ("", "   ", ".", "..", "//"):
        r = a.post("/api/drive/folders", json={"name": bad})
        assert r.status_code == 422 and r.json()["code"] == "NAME_REQUIRED", bad
    assert len(a.post("/api/drive/folders", json={"name": "长" * 80}).json()["name"]) == 60
    # 上级文件夹得是自己的
    r = a.post("/api/drive/folders", json={"name": "x", "parentId": str(uuid.uuid4())})
    assert r.status_code == 422 and r.json()["code"] == "FOLDER_NOT_FOUND"
    other = mkdir(org["b"], "别人的")
    assert a.post("/api/drive/folders", json={"name": "x", "parentId": other}).json()["code"] == "FOLDER_NOT_FOUND"

    rows = a.get(f"/api/drive/{me}/folders").json()
    assert [f["name"] for f in rows] == sorted(f["name"] for f in rows)          # 按名字排
    by_id = {f["id"]: f for f in rows}
    assert by_id[sub]["parentId"] == top["id"]
    listing = items(a, me)
    assert listing["mine"] is True and listing["ownerId"] == str(me) and listing["ownerName"]
    assert {f["name"] for f in listing["folders"]} >= {"技术协议", "ABC"}       # 最外层只列最外层的
    assert all(f["parentId"] is None for f in listing["folders"])
    assert {f["name"] for f in items(a, me, top["id"])["folders"]} == {"2025", "abc"}


def test_folder_counts_files_and_pending(org, admin_client):
    a = org["a"]
    me = a.user.id
    f = mkdir(a, "方案")
    one = put(a, "一.txt", folderId=f, visibility="Department")
    put(a, "二.txt", folderId=f, visibility="Department")
    put(a, "外面.txt")
    row = next(x for x in a.get(f"/api/drive/{me}/folders").json() if x["id"] == f)
    assert (row["files"], row["pending"]) == (2, 2)
    admin_client.post("/api/documents/review/approve", json={"docIds": [one["id"]]})
    row = next(x for x in a.get(f"/api/drive/{me}/folders").json() if x["id"] == f)
    assert (row["files"], row["pending"]) == (2, 1)
    # 换新版本还在审：只算新的那一份
    put(a, "一.txt", text="第二版", replaceId=one["id"])
    row = next(x for x in a.get(f"/api/drive/{me}/folders").json() if x["id"] == f)
    assert (row["files"], row["pending"]) == (2, 2)
    assert names(items(a, me, f)) == ["一.txt", "二.txt"]
    assert names(items(a, me)) == ["外面.txt"]
    r = a.get(f"/api/drive/{me}/items", params={"folderId": str(uuid.uuid4())})
    assert r.status_code == 422 and r.json()["code"] == "FOLDER_NOT_FOUND"


def test_rename_and_move(org):
    a = org["a"]
    me = a.user.id
    x, y = mkdir(a, "甲"), mkdir(a, "乙")
    x1 = mkdir(a, "子", x)
    x2 = mkdir(a, "孙", x1)
    assert a.patch(f"/api/drive/folders/{x1}", json={"name": "子改"}).status_code == 204
    # 改成同层已有的名字不行
    assert a.patch(f"/api/drive/folders/{y}", json={"name": "甲"}).json()["code"] == "FOLDER_NAME_TAKEN"
    # 不能挪进自己或自己下面
    for target in (x, x1, x2):
        r = a.patch(f"/api/drive/folders/{x}", json={"parentId": target})
        if target == x:
            assert r.json()["code"] == "FOLDER_MOVE_INTO_SELF"
        else:
            assert r.status_code == 422 and r.json()["code"] == "FOLDER_MOVE_INTO_SELF"
    assert a.patch(f"/api/drive/folders/{x1}", json={"parentId": y}).status_code == 204
    by_id = {f["id"]: f for f in a.get(f"/api/drive/{me}/folders").json()}
    assert (by_id[x1]["name"], by_id[x1]["parentId"], by_id[x2]["parentId"]) == ("子改", y, x1)
    # 挪到最外层；那里有同名的就不行
    mkdir(a, "孙")
    assert a.patch(f"/api/drive/folders/{x2}", json={"toRoot": True}).json()["code"] == "FOLDER_NAME_TAKEN"
    assert a.patch(f"/api/drive/folders/{x1}", json={"toRoot": True}).status_code == 204
    assert {f["id"]: f for f in a.get(f"/api/drive/{me}/folders").json()}[x1]["parentId"] is None
    # 别人的动不了，按「不存在」处理
    b = org["b"]
    assert b.patch(f"/api/drive/folders/{x}", json={"name": "抢"}).json()["code"] == "FOLDER_NOT_FOUND"
    assert b.delete(f"/api/drive/folders/{x}").json()["code"] == "FOLDER_NOT_FOUND"
    assert a.patch(f"/api/drive/folders/{x}", json={"parentId": str(uuid.uuid4())}).json()["code"] == "FOLDER_NOT_FOUND"


def test_delete_folder_trashes_everything_inside(org, admin_client, kb, audit_rows):
    a, b = org["a"], org["b"]
    me = a.user.id
    top = mkdir(a, "旧项目")
    sub = mkdir(a, "图纸", top)
    keep = mkdir(a, "留着")
    d1 = put(a, "一.txt", text="旧项目 总图 说明", folderId=top, visibility="Department")["id"]
    d2 = put(a, "二.txt", folderId=sub)["id"]
    d3 = put(a, "三.txt", folderId=keep)["id"]
    admin_client.post("/api/documents/review/approve", json={"docIds": [d1]})
    assert found_ids(b, "旧项目 总图") == {d1}
    gone_already = put(a, "早删的.txt", folderId=sub)["id"]
    assert a.delete(f"/api/drive/files/{gone_already}").status_code == 204

    r = a.delete(f"/api/drive/folders/{top}")
    assert r.status_code == 200 and r.json() == {"trashed": 2}
    assert {f["id"] for f in a.get(f"/api/drive/{me}/folders").json()} == {keep}
    for i in (d1, d2, gone_already):
        d = doc_row(i)
        assert d.deleted_at is not None and d.is_withdrawn and d.folder_id is None
    assert doc_row(d3).deleted_at is None
    assert found_ids(b, "旧项目 总图") == set()                                   # 库里同时下架
    assert not kb.docs[doc_row(d1).kb_doc_id].enabled
    assert {t["id"] for t in a.get("/api/drive/trash").json()} == {d1, d2, gone_already}
    assert audit_rows("drive.folder_delete")[-1].detail == {"folders": 2, "files": 2}
    # 找回：原来的文件夹没了，放回最外层
    assert a.post(f"/api/drive/trash/{d2}/restore").status_code == 204
    assert doc_row(d2).folder_id is None and names(items(a, me)) == ["二.txt"]


def test_others_drive_is_read_only_and_scoped(org, admin_client, audit_rows, other_company, auth_client):
    a, b, c, boss = org["a"], org["b"], org["c"], org["boss"]
    f = mkdir(a, "我的")
    put(a, "内部.txt", folderId=f, visibility="Department")
    put(a, "没分享.txt", folderId=f)
    mkdir(a, "私事")
    # 没分享的、里面没有分享文件的文件夹，主管都看不到
    assert [x["name"] for x in boss.get(f"/api/drive/{a.user.id}/folders").json()] == ["我的"]
    assert items(boss, a.user.id, q="没分享")["files"] == [] and items(boss, a.user.id, q="私事")["folders"] == []
    # 主管看得到本部门的人分享的；同事、别的部门的看不到
    assert boss.get(f"/api/drive/{a.user.id}/folders").status_code == 200
    listing = items(boss, a.user.id, f)
    assert listing["mine"] is False and names(listing) == ["内部.txt"] and listing["ownerName"] == a.user.display_name
    for who in (b, c):
        r = who.get(f"/api/drive/{a.user.id}/folders")
        assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN_DRIVE"
        assert who.get(f"/api/drive/{a.user.id}/items").json()["code"] == "FORBIDDEN_DRIVE"
    denied = audit_rows("drive.browse")
    assert len(denied) == 4 and denied[-1].result == "Denied" and denied[-1].target_id == str(a.user.id)
    assert boss.get(f"/api/drive/{c.user.id}/items").status_code == 403           # 主管只管自己部门
    # 资料管理员看得到全公司的，但别的公司的、不存在的人不行
    assert admin_client.get(f"/api/drive/{c.user.id}/items").status_code == 200
    outsider = auth_client(role="presales", username="outsider", company_id=other_company["id"])
    assert admin_client.get(f"/api/drive/{outsider.user.id}/items").status_code == 403
    assert admin_client.get(f"/api/drive/{uuid.uuid4()}/items").status_code == 403
    # 没有上传权限的（客户）整个资料夹都进不来
    customer = auth_client(role="customer", kind="Customer")
    assert customer.get("/api/drive/people").status_code == 403
    assert customer.post("/api/drive/folders", json={"name": "x"}).status_code == 403
