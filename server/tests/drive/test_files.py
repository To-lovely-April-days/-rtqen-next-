"""资料夹里的文件：上传、重名、换新版本、改名、挪动、改分享范围、按名字找。"""
from __future__ import annotations

import uuid

from tests.documents.conftest import doc_row, download_status, found_ids, upload_mine
from tests.drive.conftest import items, mkdir, names, put, put_raw


def _approve(admin_client, *ids) -> None:
    r = admin_client.post("/api/documents/review/approve", json={"docIds": list(ids)})
    assert r.status_code == 200 and r.json()["approved"] == len(ids), r.text


# ── 上传 ──

def test_upload_is_private_by_default_and_needs_no_review(org, admin_client, kbs, audit_rows):
    a, b, boss = org["a"], org["b"], org["boss"]
    f = mkdir(a, "协议")
    row = put(a, "滨化250ml反应釜-技术协议 2024.txt", text="滨化 反应釜 技术 条款", folderId=f)
    # 返回的就是列表里的一行，字段和老接口一样
    assert set(row) == {
        "id", "folderId", "title", "fileName", "fileSize", "uploadedAt", "docCategory", "customerName", "review",
        "reviewNote", "reviewedAt", "reviewerName", "parseStatus", "parseError", "visibility", "classification",
        "version", "olderLive", "deletedAt", "folderPath", "shareDepts"}
    assert (row["folderId"], row["fileName"], row["title"]) == (f, "滨化250ml反应釜-技术协议 2024.txt",
                                                                "滨化250ml反应釜-技术协议 2024")
    assert (row["review"], row["visibility"], row["classification"], row["version"]) == ("Approved", "Owner", "Internal", 1)
    assert (row["olderLive"], row["deletedAt"], row["shareDepts"], row["folderPath"]) == (False, None, None, None)
    # 资料类型、客户按文件名先猜好
    assert (row["docCategory"], row["customerName"]) == ("技术协议", "未注明客户")
    d = doc_row(row["id"])
    assert d.in_drive and d.kb_id == kbs["Private"] and str(d.folder_id) == f
    # 操作记录里不写没分享的文件叫什么
    logged = audit_rows("doc.upload")[-1].detail
    assert logged["review"] == "Approved" and "滨化" not in str(logged)

    # 不用审，传完自己就能查；主管、资料管理员、同事都查不到
    assert found_ids(a, "滨化 反应釜") == {row["id"]}
    for who in (b, boss, admin_client):
        assert found_ids(who, "滨化 反应釜") == set()
        assert download_status(who, row["id"]) == (422, "DOC_NOT_FOUND")
    got = items(a, a.user.id, f)["files"][0]
    assert (got["review"], got["parseStatus"]) == ("Approved", "Parsed")
    assert got["reviewerName"] is None and got["reviewedAt"] is None


def test_head_upload_is_approved_at_once(org):
    boss = org["boss"]
    row = put(boss, "主管的.txt", text="主管 直接 入库", visibility="Department")
    assert (row["review"], row["visibility"], row["parseStatus"]) == ("Approved", "Department", "Parsed")
    assert found_ids(org["a"], "主管 直接") == {row["id"]}


def test_upload_rules(org, set_config):
    a = org["a"]
    r = a.post("/api/drive/files", data={"asCopy": "false"})
    assert r.status_code == 422 and r.json()["code"] == "FILE_REQUIRED"
    # 放进不存在的、别人的文件夹不行
    assert put_raw(a, folderId=str(uuid.uuid4())).json()["code"] == "FOLDER_NOT_FOUND"
    assert put_raw(a, folderId=mkdir(org["b"], "别人的")).json()["code"] == "FOLDER_NOT_FOUND"
    # 分享范围
    assert put_raw(a, "甲.txt", visibility="Everyone").json()["code"] == "VISIBILITY_INVALID"
    assert put_raw(a, "甲.txt", visibility="Departments").json()["code"] == "SHARE_DEPTS_REQUIRED"
    row = put(a, "甲.txt", visibility="Departments", shareDeptIds=[str(org["sales"]), str(org["tech"])])
    assert row["visibility"] == "Departments"
    assert sorted(s["name"] for s in row["shareDepts"]) == ["技术部", "销售中心"]
    # 没成功的那几次不留下文件
    assert names(items(a, a.user.id)) == ["甲.txt"]
    # 路径只留文件名
    assert put(a, "C:\\资料\\乙.txt")["fileName"] == "乙.txt"
    # 太大：代号是桌面端认的 FILE_TOO_LARGE
    set_config("upload.max_file_mb", "1")
    big = put_raw(a, "大.txt", text="长" * (400 * 1024))
    assert big.status_code == 422 and big.json()["code"] == "FILE_TOO_LARGE"


def test_optional_kb_and_classification(org, kbs, auth_client):
    a = org["a"]
    row = put(a, "公开的.txt", classification="Public", kbId=str(kbs["Private"]))
    assert row["classification"] == "Public"
    assert put_raw(a, "乱.txt", classification="Top").json()["code"] == "CLASSIFICATION_INVALID"
    assert put_raw(a, "错库.txt", kbId=str(kbs["Public"])).json()["code"] == "KB_NOT_ALLOWED"


def test_same_name_asks_new_version_or_copy(org):
    a = org["a"]
    me = a.user.id
    f = mkdir(a, "报价")
    first = put(a, "报价单.txt", folderId=f)
    clash = put_raw(a, "报价单.TXT", folderId=f)                       # 不分大小写
    assert clash.status_code == 422 and clash.json()["code"] == "NAME_TAKEN"
    assert "当新版本，还是另存一份" in clash.json()["message"]
    copy = put(a, "报价单.txt", folderId=f, asCopy="true")
    assert copy["fileName"] == "报价单 (2).txt" and copy["title"] == "报价单 (2)" and copy["version"] == 1
    assert put(a, "报价单.txt", folderId=f, asCopy="true")["fileName"] == "报价单 (3).txt"
    # 别的文件夹、最外层里同名不碍事；asCopy 没撞名时名字不变
    assert put(a, "报价单.txt", asCopy="true")["fileName"] == "报价单.txt"
    assert names(items(a, me, f)) == ["报价单 (2).txt", "报价单 (3).txt", "报价单.txt"]
    # 删掉的不占名字
    assert a.delete(f"/api/drive/files/{first['id']}").status_code == 204
    assert put(a, "报价单.txt", folderId=f)["fileName"] == "报价单.txt"


def test_new_version_keeps_name_folder_share_and_waits_for_review(org, admin_client, kb):
    a, b = org["a"], org["b"]
    me = a.user.id
    f = mkdir(a, "规程")
    v1 = put(a, "操作规程.txt", text="规程 第一版 内容", folderId=f, visibility="Department")
    _approve(admin_client, v1["id"])
    v2 = put(a, "随便叫什么.md", text="规程 第二版 内容", replaceId=v1["id"], folderId=str(uuid.uuid4()))
    # 用原来的名字（扩展名变了按新的）、原来的文件夹、原来的分享范围和资料类型；版本号加一；还要再审
    assert (v2["fileName"], v2["folderId"], v2["version"], v2["visibility"], v2["review"]) == (
        "操作规程.md", f, 2, "Department", "Pending")
    assert v2["olderLive"] is True and v2["docCategory"] == v1["docCategory"]
    # 新版本没通过之前：旧版照常查得到；列表里只显示新的那份
    assert found_ids(b, "规程 内容") == {v1["id"]}
    assert [(x["id"], x["version"], x["olderLive"]) for x in items(a, me, f)["files"]] == [(v2["id"], 2, True)]
    _approve(admin_client, v2["id"])
    d1 = doc_row(v1["id"])
    assert d1.superseded_at is not None and d1.is_withdrawn and not kb.docs[d1.kb_doc_id].enabled
    assert found_ids(b, "规程 内容") == {v2["id"]}
    assert [(x["id"], x["olderLive"]) for x in items(a, me, f)["files"]] == [(v2["id"], False)]
    # 被换下来的旧版不能再当底子；别人的、不在资料夹里的也不行
    assert put_raw(a, "x.txt", replaceId=v1["id"]).json()["code"] == "DOC_NOT_FOUND"
    assert put_raw(b, "x.txt", replaceId=v2["id"]).json()["code"] == "DOC_NOT_FOUND"
    plain = upload_mine(a, name="库里的.txt")["docId"]
    assert put_raw(a, "x.txt", replaceId=plain).json()["code"] == "DOC_NOT_FOUND"


def test_head_new_version_replaces_at_once_and_keeps_chosen_departments(org):
    boss = org["boss"]
    v1 = put(boss, "台账.txt", text="台账 一月", visibility="Departments", shareDeptIds=[str(org["sales"])])
    assert found_ids(org["c"], "台账 一月") == {v1["id"]}
    v2 = put(boss, "台账.txt", text="台账 二月", replaceId=v1["id"])
    assert (v2["review"], v2["version"], v2["visibility"]) == ("Approved", 2, "Departments")
    assert [s["name"] for s in v2["shareDepts"]] == ["销售中心"]
    assert doc_row(v1["id"]).superseded_at is not None
    assert found_ids(org["c"], "台账 一月") == set() and found_ids(org["c"], "台账 二月") == {v2["id"]}


# ── 改名、挪动 ──

def test_rename_and_move_file(org, audit_rows):
    a = org["a"]
    me = a.user.id
    f, g = mkdir(a, "甲"), mkdir(a, "乙")
    doc = put(a, "方案.txt", folderId=f)["id"]
    put(a, "占着.txt", folderId=f)
    put(a, "方案.txt", folderId=g)
    # 改名：扩展名不让改丢；同一个文件夹里不能重名
    assert a.patch(f"/api/drive/files/{doc}", json={"name": "新方案"}).status_code == 204
    d = doc_row(doc)
    assert (d.file_name, d.title) == ("新方案.txt", "新方案")
    assert a.patch(f"/api/drive/files/{doc}", json={"name": "新方案.TXT"}).status_code == 204     # 只改大小写：不算撞自己
    assert doc_row(doc).file_name == "新方案.TXT"
    r = a.patch(f"/api/drive/files/{doc}", json={"name": "占着.txt"})
    assert r.status_code == 422 and r.json()["code"] == "NAME_TAKEN"
    assert a.patch(f"/api/drive/files/{doc}", json={"name": " / "}).json()["code"] == "NAME_REQUIRED"
    # 挪：那边有同名的先改名；挪到最外层用 toRoot
    assert a.patch(f"/api/drive/files/{doc}", json={"name": "方案.txt"}).status_code == 204
    r = a.patch(f"/api/drive/files/{doc}", json={"folderId": g})
    assert r.json()["code"] == "NAME_TAKEN" and "先改个名再挪" in r.json()["message"]
    assert a.patch(f"/api/drive/files/{doc}", json={"folderId": str(uuid.uuid4())}).json()["code"] == "FOLDER_NOT_FOUND"
    assert a.patch(f"/api/drive/files/{doc}", json={"toRoot": True}).status_code == 204
    assert doc_row(doc).folder_id is None and names(items(a, me)) == ["方案.txt"]
    # 桌面端一次带名字和去处
    assert a.patch(f"/api/drive/files/{doc}", json={"name": "挪过来的.txt", "folderId": g}).status_code == 204
    assert names(items(a, me, g)) == ["挪过来的.txt", "方案.txt"]
    last = audit_rows("drive.update")[-1].detail
    assert (last["name"], last["moved"], last["visibility"]) == ("（没分享的文件）", True, None)
    assert a.patch(f"/api/drive/files/{uuid.uuid4()}", json={"name": "x"}).json()["code"] == "DOC_NOT_FOUND"


def test_only_the_owner_edits_but_the_approver_may_fix_the_guess(org, admin_client):
    a, b, boss = org["a"], org["b"], org["boss"]
    doc = put(a, "某某方案.txt", visibility="Department")["id"]
    # 同事：别人的资料夹只能看
    r = b.patch(f"/api/drive/files/{doc}", json={"docCategory": "合同"})
    assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN_DRIVE"
    assert b.delete(f"/api/drive/files/{doc}").json()["code"] == "DOC_NOT_FOUND"
    # 主管审核时能改资料类型和客户，别的不能动
    assert boss.patch(f"/api/drive/files/{doc}", json={"docCategory": "合同", "customerName": " 万华化学 "}).status_code == 204
    row = items(a, a.user.id)["files"][0]
    assert (row["docCategory"], row["customerName"]) == ("合同", "万华化学")
    for body in ({"name": "抢.txt"}, {"toRoot": True}, {"visibility": "Company"}, {"folderId": str(uuid.uuid4())}):
        r = boss.patch(f"/api/drive/files/{doc}", json=body)
        assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN_DRIVE", body
    assert a.patch(f"/api/drive/files/{doc}", json={"docCategory": "瞎写的"}).json()["code"] == "META_DOC_CATEGORY"
    assert a.patch(f"/api/drive/files/{doc}", json={"customerName": "  "}).json()["code"] == "META_CUSTOMER_REQUIRED"
    # 审过以后主管也不能改了
    _approve(admin_client, doc)
    assert boss.patch(f"/api/drive/files/{doc}", json={"docCategory": "方案"}).json()["code"] == "FORBIDDEN_DRIVE"


def test_guess_uses_registered_vocab(org):
    from app.modules.drive import vocab

    def source(db, me, key):
        return {
            vocab.DOC_CATEGORY: [("报价", None), ("资料", None)],
            vocab.CUSTOMER_NAME: [("万华化学集团股份有限公司", "万华、万华化学"), ("中科", None)],
            vocab.DEVICE_TYPE: [("反应釜", "高压釜"), ("通用", None)],
        }[key]

    vocab.register_source(source)
    a = org["a"]
    row = put(a, "万华化学-2L高压釜 报价单 2023.txt")
    assert (row["docCategory"], row["customerName"]) == ("报价", "万华化学集团股份有限公司")
    from app.core import db as core_db
    from app.modules.documents.models import DocMetadata

    with core_db.session_scope() as s:
        m = s.get(DocMetadata, uuid.UUID(row["id"]))
        assert (m.device_type, m.year) == ("反应釜", 2023)
    assert put(a, "技术协议.txt")["docCategory"] == "资料"                 # 词表里没有的类型不猜
    assert a.patch(f"/api/drive/files/{row['id']}", json={"docCategory": "技术协议"}).json()["code"] == "META_DOC_CATEGORY"
    assert a.patch(f"/api/drive/files/{row['id']}", json={"docCategory": "资料"}).status_code == 204


# ── 改分享范围 ──

def test_sharing_needs_review_then_scope_changes_take_effect_at_once(org, admin_client):
    a, b, c = org["a"], org["b"], org["c"]
    doc = put(a, text="配方 工艺 参数")["id"]
    assert found_ids(b, "配方 工艺") == set() and found_ids(c, "配方 工艺") == set()
    assert download_status(b, doc) == (422, "DOC_NOT_FOUND")

    # 分享出去：主管审过别人才看得到，这期间自己照常能查
    assert a.patch(f"/api/drive/files/{doc}", json={"visibility": "Department"}).status_code == 204
    assert doc_row(doc).review == "Pending"
    assert found_ids(b, "配方 工艺") == set() and found_ids(a, "配方 工艺") == {doc}
    assert download_status(b, doc) == (403, "FORBIDDEN_DOCUMENT")
    _approve(admin_client, doc)
    assert found_ids(b, "配方 工艺") == {doc} and found_ids(c, "配方 工艺") == set()
    assert download_status(b, doc) == (200, None)
    assert doc_row(doc).review == "Approved" and doc_row(doc).scope_changed_at is not None    # 之后换个范围不用再审

    assert a.patch(f"/api/drive/files/{doc}", json={"visibility": "Departments", "shareDeptIds": [str(org["east"])]}
                   ).status_code == 204
    assert found_ids(b, "配方 工艺") == set() and found_ids(c, "配方 工艺") == {doc}
    mine = items(a, a.user.id)["files"][0]
    assert (mine["visibility"], mine["shareDepts"]) == ("Departments", [{"id": str(org["east"]), "name": "华东组"}])

    none_picked = a.patch(f"/api/drive/files/{doc}", json={"visibility": "Departments", "shareDeptIds": []})
    assert none_picked.status_code == 422 and none_picked.json()["code"] == "SHARE_DEPTS_REQUIRED"
    unknown = a.patch(f"/api/drive/files/{doc}", json={"visibility": "Departments", "shareDeptIds": [str(uuid.uuid4())]})
    assert unknown.json()["code"] == "SHARE_DEPT_NOT_FOUND"
    assert a.patch(f"/api/drive/files/{doc}", json={"visibility": "Everyone"}).json()["code"] == "VISIBILITY_INVALID"
    assert b.patch(f"/api/drive/files/{doc}", json={"visibility": "Company"}).json()["code"] == "FORBIDDEN_DRIVE"
    assert a.patch(f"/api/drive/files/{doc}", json={"visibility": "Company"}).status_code == 204
    assert found_ids(b, "配方 工艺") == {doc}
    assert items(a, a.user.id)["files"][0]["shareDepts"] is None


# ── 按名字找 ──

def test_search_whole_drive_by_name(org):
    a = org["a"]
    me = a.user.id
    top = mkdir(a, "项目资料")
    sub = mkdir(a, "报价单", top)
    put(a, "LDPE 报价.txt", folderId=sub)
    put(a, "ldpe 方案.txt")
    put(a, "别的.txt", folderId=top)
    gone = put(a, "LDPE 旧的.txt")["id"]
    a.delete(f"/api/drive/files/{gone}")
    found = items(a, me, q=" ldpe ")
    assert {(f["fileName"], f["folderPath"]) for f in found["files"]} == {
        ("LDPE 报价.txt", "项目资料 / 报价单"), ("ldpe 方案.txt", None)}
    assert found["folders"] == []
    hit = items(a, me, q="报价")
    assert [f["name"] for f in hit["folders"]] == ["报价单"] and names(hit) == ["LDPE 报价.txt"]
    assert items(a, me, q="100%")["files"] == [] and items(a, me, q="_")["files"] == []      # 通配符按字面找


# ── 连着换两次版本（桌面客户端每次本地保存都拿列表里那份的 id 当 replaceId，那份常常还在待审） ──

def _pending_of(client, user_id) -> int:
    tree = client.get("/api/drive/people").json()
    if tree["me"]["id"] == str(user_id):
        return tree["me"]["pending"]
    return next(p["pending"] for g in tree["groups"] for p in g["people"] if p["id"] == str(user_id))


def test_replacing_a_pending_version_does_not_bring_the_first_one_back(org, admin_client, kb):
    a, b = org["a"], org["b"]
    me = a.user.id
    v1 = put(a, "规程.txt", text="规程 甲版 内容", visibility="Department")
    _approve(admin_client, v1["id"])
    v2 = put(a, "规程.txt", text="规程 乙版 内容", replaceId=v1["id"])
    v3 = put(a, "规程.txt", text="规程 丙版 内容", replaceId=v2["id"])
    assert (v3["version"], v3["review"], v3["olderLive"], v3["visibility"]) == (3, "Pending", True, "Department")
    # 中间那版当场作废：不再待审、审批人点不了它；新版本接在还在用的第一版后面
    d2, d3 = doc_row(v2["id"]), doc_row(v3["id"])
    assert d2.superseded_at is not None and d2.is_withdrawn and str(d3.replaces_id) == v1["id"]
    assert _pending_of(a, me) == 1
    queue = {r["id"] for r in admin_client.get("/api/documents", params={"review": "Pending"}).json()}
    assert v3["id"] in queue and v2["id"] not in queue
    assert admin_client.post("/api/documents/review/approve", json={"docIds": [v2["id"]]}).json()["approved"] == 0
    assert doc_row(v2["id"]).review == "Pending" and doc_row(v1["id"]).superseded_at is None
    # 没通过之前第一版照常能查
    assert [x["id"] for x in items(a, me)["files"]] == [v3["id"]]
    assert found_ids(b, "规程 内容") == {v1["id"]}

    _approve(admin_client, v3["id"])
    d1 = doc_row(v1["id"])
    assert d1.superseded_at is not None and d1.is_withdrawn and not kb.docs[d1.kb_doc_id].enabled
    assert [(x["id"], x["version"], x["olderLive"]) for x in items(a, me)["files"]] == [(v3["id"], 3, False)]
    assert found_ids(b, "规程 内容") == {v3["id"]}
    assert _pending_of(a, me) == 0


def test_replacing_a_rejected_version_does_not_bring_the_first_one_back(org, admin_client):
    a = org["a"]
    me = a.user.id
    v1 = put(a, "台账.txt", text="台账 甲版", visibility="Department")
    _approve(admin_client, v1["id"])
    v2 = put(a, "台账.txt", text="台账 乙版", replaceId=v1["id"])
    r = admin_client.post("/api/documents/review/reject", json={"docIds": [v2["id"]], "reason": "数不对"})
    assert r.status_code == 200, r.text
    v3 = put(a, "台账.txt", text="台账 丙版", replaceId=v2["id"])
    _approve(admin_client, v3["id"])
    assert [x["id"] for x in items(a, me)["files"]] == [v3["id"]]
    assert doc_row(v1["id"]).superseded_at is not None


def test_replacing_a_first_version_that_was_never_approved(org, admin_client):
    a = org["a"]
    me = a.user.id
    v1 = put(a, "草稿.txt", text="草稿 甲版", visibility="Department")
    v2 = put(a, "草稿.txt", text="草稿 乙版", replaceId=v1["id"])
    assert (v2["version"], v2["olderLive"]) == (2, False) and _pending_of(a, me) == 1
    _approve(admin_client, v2["id"])
    assert [x["id"] for x in items(a, me)["files"]] == [v2["id"]]


def test_supersede_walks_the_whole_chain(org, admin_client):
    """老数据里可能有「中间那版已经被换下来、最早那版还挂着」的链：通过最新一版时一路换到底。"""
    from app.core import db as core_db
    from app.modules.documents.models import Document

    a = org["a"]
    me = a.user.id
    v1 = put(a, "链.txt", text="链 甲版", visibility="Department")
    _approve(admin_client, v1["id"])
    v2 = put(a, "链.txt", text="链 乙版", replaceId=v1["id"])
    v3 = put(a, "链.txt", text="链 丙版", replaceId=v2["id"])
    with core_db.session_scope() as s:      # 摆成修之前会留下的样子：丙接在乙后面
        s.get(Document, uuid.UUID(v3["id"])).replaces_id = uuid.UUID(v2["id"])
    _approve(admin_client, v3["id"])
    assert doc_row(v1["id"]).superseded_at is not None and doc_row(v1["id"]).is_withdrawn
    assert [x["id"] for x in items(a, me)["files"]] == [v3["id"]]


# ── 资料类型、客户、设备认的是词表那块（/api/vocab） ──

def test_category_follows_the_real_vocabulary(org, admin_client):
    a = org["a"]
    row = put(a, "出厂检验报告.txt")
    assert row["docCategory"] == "资料"
    assert a.patch(f"/api/drive/files/{row['id']}", json={"docCategory": "检验报告"}).json()["code"] == "META_DOC_CATEGORY"
    r = admin_client.post("/api/vocab/doc_category", json={"value": "检验报告"})
    assert r.status_code in (200, 201), r.text
    assert a.patch(f"/api/drive/files/{row['id']}", json={"docCategory": "检验报告"}).status_code == 204
    assert items(a, a.user.id)["files"][0]["docCategory"] == "检验报告"

    # 停用的不再认，也不再猜
    terms = admin_client.get("/api/vocab/doc_category").json()
    tid = next(t["id"] for t in terms if t["value"] == "技术协议")
    assert admin_client.delete(f"/api/vocab/items/{tid}").status_code in (200, 204)
    assert a.patch(f"/api/drive/files/{row['id']}", json={"docCategory": "技术协议"}).json()["code"] == "META_DOC_CATEGORY"
    assert put(a, "某某技术协议.txt")["docCategory"] == "资料"


def test_customer_and_device_guess_use_vocabulary_aliases(org, admin_client):
    from app.core import db as core_db
    from app.modules.documents.models import DocMetadata

    a = org["a"]
    assert admin_client.post("/api/vocab/customer_name", json={
        "value": "万华化学集团股份有限公司", "aliases": "万华、万华化学"}).status_code in (200, 201)
    row = put(a, "万华-2L反应釜 方案 2023.txt")
    assert (row["docCategory"], row["customerName"]) == ("方案", "万华化学集团股份有限公司")
    with core_db.session_scope() as s:
        m = s.get(DocMetadata, uuid.UUID(row["id"]))
        assert (m.device_type, m.year) == ("反应釜", 2023)
