"""没分享的文件只有本人能看：主管、资料管理员、同事都看不到、查不到、动不了，连名字也不露。

用户 2026-12-31 定的：没分享的不用审，传完自己马上能用；分享给部门或全公司时才交主管审，通过后别人才看得到。
"""
from __future__ import annotations

import uuid

import pytest

from tests.documents.conftest import approve, doc_row, download_status, found_ids
from tests.drive.conftest import items, mkdir, names, put

SECRET = "离职交接清单"


def SHARES(doc_id):  # noqa: N802
    from app.core import db as core_db
    from app.modules.documents.models import DocShare

    with core_db.session_scope() as s:
        return s.query(DocShare).filter(DocShare.document_id == uuid.UUID(str(doc_id))).count()


@pytest.fixture()
def private(org):
    """a 资料夹里一份没分享的，放在同样不该露名字的文件夹里。"""
    a = org["a"]
    return put(a, f"{SECRET}.txt", text="保密 交接 事项", folderId=mkdir(a, f"{SECRET}文件夹"))["id"]


def test_nobody_else_sees_it_anywhere(org, admin_client, private, audit_rows):
    a, b, boss = org["a"], org["b"], org["boss"]
    assert doc_row(private).review == "Approved" and found_ids(a, "保密 交接") == {private}
    assert download_status(a, private) == (200, None)

    for who in (b, boss, admin_client):
        assert found_ids(who, "保密 交接") == set()
        assert download_status(who, private) == (422, "DOC_NOT_FOUND")      # 和没有这份一样
    pages = ["/api/documents", "/api/documents?review=Approved", f"/api/documents?search={SECRET}", "/api/documents/queue",
             "/api/documents/stats", "/api/drive/people", f"/api/drive/{a.user.id}/folders", f"/api/drive/{a.user.id}/items",
             f"/api/drive/{a.user.id}/items?q={SECRET}", "/api/approvals/files", "/api/drive/shared"]
    for who in (boss, admin_client):
        seen = 0
        for url in pages:
            r = who.get(url)
            assert SECRET not in r.text and private not in r.text, url
            seen += r.status_code == 200
        assert seen >= 5
    # 操作记录里也没有名字
    a.patch(f"/api/drive/files/{private}", json={"name": f"{SECRET}改名.txt"})
    a.delete(f"/api/drive/files/{private}")
    a.post(f"/api/drive/trash/{private}/restore")
    for action in ("doc.upload", "drive.update", "drive.delete", "drive.restore"):
        rows = audit_rows(action)
        assert rows and all(SECRET not in str(r.detail) for r in rows), action


def test_admin_cannot_act_on_it_by_id(admin_client, private):
    """拿到编号也没用：和不存在一样。"""
    calls = [("GET", f"/api/documents/{private}", None), ("POST", f"/api/documents/{private}/withdraw", None),
             ("POST", f"/api/documents/{private}/reparse", {}), ("DELETE", f"/api/documents/{private}", None)]
    for method, url, body in calls:
        r = admin_client.request(method, url, json=body)
        assert r.status_code >= 400 and SECRET not in r.text, (method, url, r.text)
    d = doc_row(private)
    assert d is not None and not d.is_withdrawn
    assert approve(admin_client, private) == 0
    r = admin_client.patch(f"/api/drive/files/{private}", json={"docCategory": "合同"})
    assert r.json()["code"] == "DOC_NOT_FOUND"


def test_share_review_and_take_back(org, admin_client, private, kb):
    a, b, boss = org["a"], org["b"], org["boss"]

    def scope(v):
        assert a.patch(f"/api/drive/files/{private}", json={"visibility": v}).status_code == 204

    scope("Department")
    # 等审：主管打得开（要审），同事不行，自己照常能查
    assert doc_row(private).review == "Pending"
    assert download_status(boss, private) == (200, None) and download_status(b, private)[0] == 403
    assert found_ids(a, "保密 交接") == {private}
    assert found_ids(b, "保密 交接") == set() and found_ids(boss, "保密 交接") == set()
    # 审到一半收回来：立刻又只有自己，主管那边也没了
    scope("Owner")
    assert doc_row(private).review == "Approved" and download_status(boss, private)[0] == 422
    assert approve(admin_client, private) == 0

    scope("Department")
    assert approve(admin_client, private) == 1
    assert found_ids(b, "保密 交接") == {private}
    # 收回：立刻看不到；再分享要重新审
    scope("Owner")
    assert found_ids(b, "保密 交接") == set() and download_status(boss, private)[0] == 422
    assert found_ids(a, "保密 交接") == {private}
    scope("Company")
    assert doc_row(private).review == "Pending" and found_ids(b, "保密 交接") == set()


def test_rejected_share_stays_usable_by_its_owner(org, admin_client, private):
    a, b = org["a"], org["b"]
    a.patch(f"/api/drive/files/{private}", json={"visibility": "Department"})
    r = admin_client.post("/api/documents/review/reject", json={"docIds": [private], "reason": "写错了"})
    assert r.status_code == 200
    assert found_ids(a, "保密 交接") == {private} and found_ids(b, "保密 交接") == set()


def test_shared_upload_taken_back_before_review_is_read_at_once(org):
    """直接选了分享传上来的，审之前没送去读；改回仅自己就马上读。"""
    a = org["a"]
    doc = put(a, "一.txt", text="收回 马上 能用", visibility="Company")["id"]
    assert found_ids(a, "收回 马上") == set()
    assert a.patch(f"/api/drive/files/{doc}", json={"visibility": "Owner"}).status_code == 204
    assert found_ids(a, "收回 马上") == {doc}


def test_new_version_of_a_private_file_replaces_at_once(org):
    a = org["a"]
    v1 = put(a, "笔记.txt", text="笔记 甲版")
    v2 = put(a, "笔记.txt", text="笔记 乙版", replaceId=v1["id"])
    assert (v2["review"], v2["visibility"], v2["olderLive"]) == ("Approved", "Owner", False)
    assert [f["id"] for f in items(a, a.user.id)["files"]] == [v2["id"]]
    assert found_ids(a, "笔记") == {v2["id"]}


def test_pending_new_version_taken_back_hides_the_old_one_too(org, admin_client):
    """分享着的换了新版本、还在审，这时收回：旧版也不能再留给同事看。"""
    a, b = org["a"], org["b"]
    v1 = put(a, "规程.txt", text="规程 甲版 内容", visibility="Department")["id"]
    assert approve(admin_client, v1) == 1
    v2 = put(a, "规程.txt", text="规程 乙版 内容", replaceId=v1)["id"]
    assert found_ids(b, "规程 内容") == {v1}
    assert a.patch(f"/api/drive/files/{v2}", json={"visibility": "Owner"}).status_code == 204
    assert found_ids(b, "规程 内容") == set() and download_status(b, v1)[0] == 422
    assert (doc_row(v1).visibility, SHARES(v1)) == ("Owner", 0)
    assert found_ids(a, "规程 内容") == {v2}


def test_restore_of_a_private_file_needs_no_review(org, private):
    a = org["a"]
    a.delete(f"/api/drive/files/{private}")
    assert found_ids(a, "保密 交接") == set()
    assert a.post(f"/api/drive/trash/{private}/restore").status_code == 204
    assert doc_row(private).review == "Approved" and found_ids(a, "保密 交接") == {private}


def test_head_shares_without_review(org):
    boss, a = org["boss"], org["a"]
    doc = put(boss, "主管笔记.txt", text="主管 自己 笔记")["id"]
    assert found_ids(a, "主管 自己") == set() and download_status(a, doc)[0] == 422
    assert boss.patch(f"/api/drive/files/{doc}", json={"visibility": "Department"}).status_code == 204
    assert doc_row(doc).review == "Approved" and found_ids(a, "主管 自己") == {doc}


def test_only_folders_with_shared_files_show_to_the_head(org, private):
    a, boss = org["a"], org["boss"]
    top = mkdir(a, "对外")
    put(a, "共享.txt", folderId=mkdir(a, "里层", top), visibility="Department")
    rows = boss.get(f"/api/drive/{a.user.id}/folders").json()
    assert {r["name"] for r in rows} == {"对外", "里层"}
    assert len(a.get(f"/api/drive/{a.user.id}/folders").json()) == 3
    assert names(items(boss, a.user.id)) == []
    assert boss.get(f"/api/drive/{a.user.id}/items", params={"folderId": str(uuid.uuid4())}).status_code == 422


def _set(doc_id, **cols):
    from app.core import db as core_db
    from app.modules.documents.models import Document

    with core_db.session_scope() as s:
        d = s.get(Document, uuid.UUID(str(doc_id)))
        for k, v in cols.items():
            setattr(d, k, v)


def _scope(client, doc, v, **more):
    r = client.patch(f"/api/drive/files/{doc}", json={"visibility": v, **more})
    assert r.status_code == 204, r.text


def test_old_version_skipped_in_review_is_hidden_too(org, admin_client):
    """甲通过、乙没审完就被丙顶掉，丙收回：甲、乙都收回；反过来还在审的新版本不受旧版影响。"""
    a = org["a"]
    v1 = put(a, "规程.txt", text="甲", visibility="Department")["id"]
    assert approve(admin_client, v1) == 1
    v2 = put(a, "规程.txt", text="乙", replaceId=v1)["id"]
    v3 = put(a, "规程.txt", text="丙", replaceId=v2)["id"]
    _scope(a, v3, "Owner")
    assert [doc_row(x).visibility for x in (v1, v2, v3)] == ["Owner"] * 3
    assert doc_row(v3).review == "Approved" and doc_row(v3).superseded_at is None


def test_replacing_with_an_unshared_version_hides_the_shared_one(org, admin_client):
    a, b = org["a"], org["b"]
    v1 = put(a, "规程.txt", text="规程 甲版 内容", visibility="Department")["id"]
    assert approve(admin_client, v1) == 1
    v2 = put(a, "规程.txt", text="规程 乙版 内容", replaceId=v1, visibility="Owner")["id"]
    assert doc_row(v1).visibility == "Owner" and doc_row(v2).review == "Approved"
    assert found_ids(b, "规程 内容") == set() and found_ids(a, "规程 内容") == {v2}


def test_scope_change_while_a_new_version_waits_reaches_the_live_one(org, admin_client):
    a, b, c = org["a"], org["b"], org["c"]
    v1 = put(a, "规程.txt", text="规程 甲版 内容", visibility="Company")["id"]
    assert approve(admin_client, v1) == 1
    v2 = put(a, "规程.txt", text="规程 乙版 内容", replaceId=v1)["id"]
    assert found_ids(c, "规程 内容") == {v1}
    _scope(a, v2, "Department")
    assert found_ids(c, "规程 内容") == set() and found_ids(b, "规程 内容") == {v1}


def test_new_version_of_a_file_in_review_stays_usable_by_its_owner(org, private):
    a, b = org["a"], org["b"]
    _scope(a, private, "Department")
    v2 = put(a, f"{SECRET}.txt", text="保密 交接 新版", replaceId=private)["id"]
    assert doc_row(v2).review == "Pending"
    assert found_ids(a, "保密 交接") == {v2} and found_ids(b, "保密 交接") == set()


def test_taken_down_by_admin_then_taken_back_works_for_its_owner(org, admin_client):
    a, b = org["a"], org["b"]
    doc = put(a, "规程.txt", text="规程 甲版", visibility="Department")["id"]
    assert approve(admin_client, doc) == 1
    assert admin_client.post(f"/api/documents/{doc}/withdraw").status_code < 300
    _scope(a, doc, "Owner")
    assert found_ids(a, "规程 甲版") == {doc} and found_ids(b, "规程 甲版") == set()


def test_superseded_file_cannot_come_back_from_trash(org):
    from app.core.db import utcnow

    a = org["a"]
    doc = put(a, "旧.txt")["id"]
    a.delete(f"/api/drive/files/{doc}")
    _set(doc, superseded_at=utcnow())
    assert a.post(f"/api/drive/trash/{doc}/restore").json()["code"] == "DOC_SUPERSEDED"


def test_waiting_file_is_retried_while_in_review(org, private, kb):
    """自己先用着、后来分享出去的，碰上知识库断线：等审的时候也要接着读完。"""
    from app.core import db as core_db
    from app.modules.documents import kbsync
    from app.modules.documents.storage import get_storage

    _scope(org["a"], private, "Department")
    _set(private, parse_status="Waiting")
    with core_db.session_scope() as s:
        kbsync.sync_pending(s, kb, get_storage(), force=True)
    assert doc_row(private).parse_status != "Waiting"


def test_names_do_not_stay_in_cached_home_cards(org, admin_client):
    """首页会把文件名缓存一阵子：一收回，同事那边立刻换掉。"""
    a, b = org["a"], org["b"]
    doc = put(a, "独家配方.txt", text="独家 配方", visibility="Company")["id"]
    assert approve(admin_client, doc) == 1
    found_ids(b, "独家 配方")
    assert "独家配方" in b.get("/api/home/today").text
    _scope(a, doc, "Owner")
    assert "独家配方" not in b.get("/api/home/today").text


def test_consistency_only_counts_private_files(admin_client, private):
    _set(private, kb_enabled=False)
    r = admin_client.get("/api/ops/kb-consistency")
    assert r.status_code == 200 and r.json()["private"] == 1 and r.json()["inconsistent"] == 1
    assert private not in r.text and SECRET not in r.text


def test_takedown_is_remembered_across_unsharing(org, admin_client):
    """资料管理员下架过的，主管收回来再分享（不用审），不能就这样又上架了；中间进过回收站也一样。"""
    boss, a = org["boss"], org["a"]
    doc = put(boss, "规程.txt", text="规程 甲版", visibility="Department")["id"]
    assert found_ids(a, "规程 甲版") == {doc}
    assert admin_client.post(f"/api/documents/{doc}/withdraw").status_code < 300
    _scope(boss, doc, "Owner")
    assert found_ids(boss, "规程 甲版") == {doc}
    boss.delete(f"/api/drive/files/{doc}")
    assert boss.post(f"/api/drive/trash/{doc}/restore").status_code == 204
    assert found_ids(boss, "规程 甲版") == {doc}
    _scope(boss, doc, "Department")
    assert found_ids(a, "规程 甲版") == set() and doc_row(doc).is_withdrawn


def test_newer_version_in_the_trash_is_hidden_too(org, admin_client):
    a, boss = org["a"], org["boss"]
    v1 = put(a, "规程.txt", text="甲", visibility="Department")["id"]
    assert approve(admin_client, v1) == 1
    v2 = put(a, "规程.txt", text="乙", replaceId=v1)["id"]
    a.delete(f"/api/drive/files/{v2}")
    _scope(a, v1, "Owner")
    assert a.post(f"/api/drive/trash/{v2}/restore").status_code == 204
    d = doc_row(v2)
    assert (d.visibility, d.review) == ("Owner", "Approved") and v2 not in boss.get("/api/approvals/files").text


def test_approving_while_still_being_read_does_not_send_it_twice(org, admin_client, private, kb, monkeypatch):
    sent = []
    real = kb.parse
    monkeypatch.setattr(kb, "parse", lambda ds, ids: (sent.append(ids), real(ds, ids))[1])
    _scope(org["a"], private, "Department")
    _set(private, parse_status="Parsing")
    assert approve(admin_client, private) == 1
    assert sent == [] and doc_row(private).parse_status == "Parsed"
    assert found_ids(org["b"], "保密 交接") == {private}


def test_purging_does_not_bring_back_old_cached_cards(org, admin_client):
    a, b = org["a"], org["b"]
    doc = put(a, "独家配方.txt", text="独家 配方", visibility="Company")["id"]
    assert approve(admin_client, doc) == 1
    assert "独家配方" in b.get("/api/home/today").text
    _scope(a, doc, "Owner")
    a.delete(f"/api/drive/files/{doc}")
    assert a.delete(f"/api/drive/trash/{doc}").status_code == 204
    assert "独家配方" not in b.get("/api/home/today").text
