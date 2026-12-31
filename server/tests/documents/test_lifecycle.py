"""换新版本。"""
from __future__ import annotations

import uuid

from tests.documents.conftest import approve, doc_row, download_status, found_ids, upload_mine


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


# 回收站、找回、彻底删的测试在 tests/drive/test_trash.py（接口在资料夹那块）。
