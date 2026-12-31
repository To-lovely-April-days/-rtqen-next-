"""已经发出去的桌面客户端认死的东西（老系统 client/internal/filesync/api.go）：地址、字段名、请求头、报错代号。

这里照它实际发的样子发请求、照它实际读的字段读返回。改接口之前先看这个文件。
"""
from __future__ import annotations

import uuid

from starlette.testclient import TestClient

from tests.drive.conftest import put

BOUNDARY = "5f1c2d3e4a5b6c7d8e9f"


def _go_upload(client, name: str, data: bytes, folder_id: str = "", replace_id: str = ""):
    """和 HTTPRemote.Upload 拼的一样：先 folderId / replaceId，再文件；文件名直接写 UTF-8；长度事先算准。"""
    head = b""
    for field, value in (("folderId", folder_id), ("replaceId", replace_id)):
        if value:
            head += (f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"{field}\"\r\n\r\n{value}\r\n").encode()
    head += (f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
             f"Content-Type: application/octet-stream\r\n\r\n").encode("utf-8")
    body = head + data + f"\r\n--{BOUNDARY}--\r\n".encode()
    return client.post("/api/drive/files", content=body, headers={
        "Content-Type": f"multipart/form-data; boundary={BOUNDARY}", "Content-Length": str(len(body))})


def test_desktop_client_round_trip(org, admin_client):
    a = org["a"]
    # Me()：GET /api/drive/people 读 me.id、me.name、autoApprove、approverName
    p = a.get("/api/drive/people").json()
    me = p["me"]["id"]
    assert me == str(a.user.id) and p["me"]["name"] == a.user.display_name
    assert p["autoApprove"] is False and p["approverName"] == org["boss"].user.display_name
    assert org["boss"].get("/api/drive/people").json()["autoApprove"] is True

    # CreateFolder()：POST /api/drive/folders {name, parentId?} → id、parentId、name、files
    top = a.post("/api/drive/folders", json={"name": "技术协议"}).json()
    assert {"id", "parentId", "name", "files"} <= set(top) and top["parentId"] is None
    sub = a.post("/api/drive/folders", json={"name": "2025", "parentId": top["id"]}).json()
    assert sub["parentId"] == top["id"]
    dup = a.post("/api/drive/folders", json={"name": "技术协议"})
    assert 400 <= dup.status_code < 500 and dup.json()["code"] == "FOLDER_NAME_TAKEN" and dup.json()["message"]

    # Upload()：POST /api/drive/files → id、folderId、fileName、fileSize、version
    data = "PK 假的 docx：2L 反应釜".encode()
    up = _go_upload(a, "2L 反应釜技术协议.docx", data, folder_id=sub["id"])
    assert up.status_code == 200, up.text
    f1 = up.json()
    assert (f1["folderId"], f1["fileName"], f1["fileSize"], f1["version"]) == (
        sub["id"], "2L 反应釜技术协议.docx", len(data), 1) and f1["id"]
    root = _go_upload(a, "散着放的说明.txt", b"hello").json()
    assert root["folderId"] is None
    clash = _go_upload(a, "2l 反应釜技术协议.DOCX", b"x", folder_id=sub["id"])
    assert 400 <= clash.status_code < 500 and clash.json()["code"] == "NAME_TAKEN"
    gone = _go_upload(a, "x.docx", b"x", folder_id=str(uuid.uuid4()))
    assert 400 <= gone.status_code < 500 and gone.json()["code"] == "FOLDER_NOT_FOUND"

    # Folders()：GET /api/drive/{我}/folders → [{id, parentId, name, files}]
    rows = {r["id"]: r for r in a.get(f"/api/drive/{me}/folders").json()}
    assert rows[sub["id"]]["files"] == 1 and rows[sub["id"]]["parentId"] == top["id"] and rows[top["id"]]["files"] == 0
    # Files()：GET /api/drive/{我}/items[?folderId=] → {files:[{id, folderId, fileName, fileSize, version}]}
    listing = a.get(f"/api/drive/{me}/items?folderId={sub['id']}").json()
    assert [(x["id"], x["folderId"], x["fileName"], x["fileSize"], x["version"]) for x in listing["files"]] == [
        (f1["id"], sub["id"], "2L 反应釜技术协议.docx", len(data), 1)]
    assert [x["id"] for x in a.get(f"/api/drive/{me}/items").json()["files"]] == [root["id"]]
    missing = a.get(f"/api/drive/{me}/items?folderId={uuid.uuid4()}")
    assert 400 <= missing.status_code < 500 and missing.json()["code"] == "FOLDER_NOT_FOUND"

    # Download()：GET /api/files/{id} 直接是文件内容（没审过的自己也下得到）
    got = a.get(f"/api/files/{f1['id']}")
    assert got.status_code == 200 and got.content == data

    # Upload(replaceID)：新版本是一个新编号的文件，名字、文件夹照旧，版本号加一
    v2 = _go_upload(a, "随便.docx", b"PK v2", replace_id=f1["id"]).json()
    assert v2["id"] != f1["id"] and (v2["fileName"], v2["folderId"], v2["version"]) == (f1["fileName"], sub["id"], 2)
    assert [x["id"] for x in a.get(f"/api/drive/{me}/items?folderId={sub['id']}").json()["files"]] == [v2["id"]]
    lost = _go_upload(a, "x.docx", b"x", replace_id=str(uuid.uuid4()))
    assert 400 <= lost.status_code < 500 and lost.json()["code"] == "DOC_NOT_FOUND"

    # MoveFile()：PATCH /api/drive/files/{id} {name, folderId} 或 {name, toRoot:true}；不读返回内容
    assert a.patch(f"/api/drive/files/{v2['id']}", json={"name": "改名.docx", "toRoot": True}).status_code == 204
    assert a.patch(f"/api/drive/files/{v2['id']}", json={"name": "改名.docx", "folderId": top["id"]}).status_code == 204
    put(a, "占着.docx", folderId=top["id"])
    taken = a.patch(f"/api/drive/files/{v2['id']}", json={"name": "占着.docx", "folderId": top["id"]})
    assert 400 <= taken.status_code < 500 and taken.json()["code"] == "NAME_TAKEN"
    nowhere = a.patch(f"/api/drive/files/{v2['id']}", json={"name": "改名.docx", "folderId": str(uuid.uuid4())})
    assert nowhere.json()["code"] == "FOLDER_NOT_FOUND"
    assert a.patch(f"/api/drive/files/{uuid.uuid4()}", json={"name": "x", "toRoot": True}).json()["code"] == "DOC_NOT_FOUND"

    # DeleteFile()：DELETE /api/drive/files/{id}；已经没了回 DOC_NOT_FOUND（客户端当成删好了）
    assert a.delete(f"/api/drive/files/{root['id']}").status_code == 204
    again = a.delete(f"/api/drive/files/{root['id']}")
    assert 400 <= again.status_code < 500 and again.json()["code"] == "DOC_NOT_FOUND"
    # DeleteFolder()：DELETE /api/drive/folders/{id}，2xx 就行
    assert a.delete(f"/api/drive/folders/{top['id']}").status_code == 200
    assert a.get(f"/api/drive/{me}/folders").json() == []


def test_desktop_client_headers_and_auth(app, org, set_config):
    a = org["a"]
    # 只带 Authorization 和 X-Terminal-Id 两个头就能用
    bare = TestClient(app)
    headers = {"Authorization": f"Bearer {a.token}", "X-Terminal-Id": a.terminal_id}
    assert bare.get("/api/drive/people", headers=headers).status_code == 200
    # 没登录、令牌不对：401（客户端一律当登录失效），返回里有 code、message
    for h in ({}, {"Authorization": "Bearer nope", "X-Terminal-Id": a.terminal_id}):
        r = bare.get("/api/drive/people", headers=h)
        assert r.status_code == 401 and r.json()["code"] and r.json()["message"]
        assert bare.get(f"/api/files/{uuid.uuid4()}", headers=h).status_code == 401
    # 开着「只开资料夹」时资料夹照样能用
    set_config("app.drive_only", "on")
    assert a.get("/api/drive/people").status_code == 200
    row = put(a, "只开资料夹.txt")
    assert a.get(f"/api/files/{row['id']}").status_code == 200


def test_file_too_large_code(org, set_config):
    set_config("upload.max_file_mb", "1")
    r = _go_upload(org["a"], "大.bin", b"0" * (1024 * 1024 + 1))
    assert 400 <= r.status_code < 500 and r.status_code not in (408, 429) and r.json()["code"] == "FILE_TOO_LARGE"
