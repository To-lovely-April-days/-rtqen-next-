"""上传和审核：谁能传、传到哪、谁来审、通过才送去知识库、驳回、撤回。"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.modules.documents import review
from tests.documents.conftest import approve, doc_row, found_ids, upload_admin, upload_mine


# ── 上传只认：文件、放哪个库、密级 ──

def test_upload_ignores_the_old_metadata_form(auth_client, kbs, db, audit_rows):
    from app.modules.documents.models import DocMetadata

    emp = auth_client(role="presales")
    r = upload_mine(emp, name="滨化250ml反应釜-技术协议.txt", customerName="滨化集团", year="2026",
                    deviceType="反应釜", docCategory="技术协议", projectNo="P-001")
    d = doc_row(r["docId"])
    assert d.title == "滨化250ml反应釜-技术协议"            # 标题默认取文件名
    assert d.file_name == "滨化250ml反应釜-技术协议.txt"
    assert d.kb_id == kbs["Private"]                         # 不选库：最早建的那个内部库
    assert d.classification == "Internal"                    # 不选密级：默认值
    assert (d.review, d.parse_status, d.visibility, d.version) == ("Pending", "NotParsed", "Company", 1)
    assert d.sha256 and d.file_size > 0
    assert db.scalars(select(DocMetadata)).all() == []       # 那张信息表不再写
    assert audit_rows("doc.upload")[-1].detail == {
        "fileName": "滨化250ml反应釜-技术协议.txt", "kb": "本公司私有库", "classification": "Internal",
        "review": "Pending"}


def test_default_classification_comes_from_config_and_can_be_picked(auth_client, set_config):
    emp = auth_client(role="presales")
    assert doc_row(upload_mine(emp, classification="Confidential")["docId"]).classification == "Confidential"
    set_config("upload.default_classification", "Public")
    assert doc_row(upload_mine(emp)["docId"]).classification == "Public"
    assert emp.get("/api/my-files/context").json()["defaultClassification"] == "Public"

    bad = emp.post("/api/my-files", files={"file": ("a.txt", b"x", "text/plain")}, data={"classification": "Top"})
    assert bad.status_code == 422 and bad.json()["code"] == "CLASSIFICATION_INVALID"


def test_employee_cannot_pick_a_level_they_cannot_see(auth_client):
    emp = auth_client(role="aftersales")   # 售后看不了机密
    r = emp.post("/api/my-files", files={"file": ("a.txt", b"x", "text/plain")}, data={"classification": "Confidential"})
    assert r.status_code == 422 and r.json()["code"] == "CLASSIFICATION_NOT_ALLOWED"
    assert emp.get("/api/my-files/context").json()["classifications"] == ["Internal", "Public"]


def test_employee_can_only_use_own_companys_active_private_kbs(auth_client, kbs, other_company, admin_client):
    emp = auth_client(role="presales")
    for kb_id in (kbs["Public"], kbs["Shared"], other_company["kb"], uuid.uuid4()):
        r = emp.post("/api/my-files", files={"file": ("a.txt", b"x", "text/plain")}, data={"kbIds": [str(kb_id)]})
        assert r.status_code == 422 and r.json() == {"code": "KB_NOT_ALLOWED", "message": "只能放进本公司的内部资料库"}
    # 没有可用的内部库
    admin_client.put(f"/api/kbs/{kbs['Private']}", json={"name": "本公司私有库", "isActive": False})
    r = emp.post("/api/my-files", files={"file": ("a.txt", b"x", "text/plain")})
    assert r.status_code == 422 and r.json()["code"] == "NO_INTERNAL_KB"


def test_upload_needs_a_file_and_the_upload_permission(auth_client):
    emp = auth_client(role="presales")
    r = emp.post("/api/my-files", data={"title": "x"})
    assert r.status_code == 422 and r.json()["code"] == "FILE_REQUIRED"
    customer = auth_client(role="customer", kind="Customer")
    assert customer.post("/api/my-files", files={"file": ("a.txt", b"x", "text/plain")}).status_code == 403
    assert customer.get("/api/my-files").status_code == 403


def test_file_over_the_limit_is_refused_and_not_kept(auth_client, set_config, files_root):
    set_config("upload.max_file_mb", "0")
    emp = auth_client(role="presales")
    r = emp.post("/api/my-files", files={"file": ("a.txt", b"x", "text/plain")})
    assert r.status_code == 422 and r.json()["code"] == "FILE_TOO_LARGE"
    assert [p for p in files_root.rglob("*") if p.is_file()] == []


def test_several_files_in_one_request(auth_client):
    emp = auth_client(role="presales")
    r = emp.post("/api/my-files", files=[("file", ("一.txt", b"a", "text/plain")), ("file", ("二.txt", b"b", "text/plain"))])
    assert r.status_code == 200
    assert [i["fileName"] for i in r.json()["items"]] == ["一.txt", "二.txt"]
    assert len(emp.get("/api/my-files").json()) == 2


# ── 后台上传 ──

def test_admin_upload_is_approved_but_not_sent_until_asked(admin_client, auth_client, kbs, kb):
    r = upload_admin(admin_client, kbs["Private"], classification="Confidential", title="安全阀手册",
                     customerName="某客户", docCategory="手册", registerProject="true")
    assert set(r) == {"docId", "fileKey"}
    d = doc_row(r["docId"])
    assert (d.review, d.parse_status, d.classification, d.title) == ("Approved", "NotParsed", "Confidential", "安全阀手册")
    assert kb.docs == {}
    emp = auth_client(role="presales")
    assert found_ids(emp, "安全阀 校验") == set()

    assert admin_client.post("/api/documents/parse", json={"docIds": [r["docId"]]}).json() == {"queued": 1}
    d = doc_row(r["docId"])
    assert d.parse_status == "Parsed" and d.chunk_count == 1 and d.kb_enabled and d.parsed_at is not None
    assert found_ids(emp, "高压釜安全阀校验周期") == {r["docId"]}
    assert auth_client(role="presales").post("/api/documents", files={"file": ("a.txt", b"x")},
                                             data={"kbId": str(kbs["Private"])}).status_code == 403


def test_admin_upload_kb_rules(admin_client, kbs, other_company):
    def post(**data):
        return admin_client.post("/api/documents", files={"file": ("a.txt", b"x", "text/plain")}, data=data)

    assert post().json()["code"] == "KB_NOT_FOUND"
    assert post(kbId=str(uuid.uuid4())).json()["code"] == "KB_NOT_FOUND"
    assert post(kbId=str(kbs["Shared"])).json()["code"] == "SHARED_KB_READONLY"
    # 同时放进多个库：只能都是本公司的内部库
    assert post(kbId=str(kbs["Public"]), extraKbIds=[str(kbs["Private"])]).json()["code"] == "MULTI_KB_PRIVATE_ONLY"
    assert post(kbId=str(kbs["Private"]), extraKbIds=[str(other_company["kb"])]).json()["code"] == "MULTI_KB_PRIVATE_ONLY"
    assert post(kbId=str(kbs["Public"])).status_code == 200
    admin_client.put(f"/api/kbs/{kbs['Public']}", json={"name": "对外公开库", "isActive": False})
    assert post(kbId=str(kbs["Public"])).json()["code"] == "KB_INACTIVE"


def test_headquarters_may_write_the_shared_kb(admin_client, kbs, monkeypatch):
    monkeypatch.setenv("NODE_IS_HEADQUARTERS", "true")
    assert upload_admin(admin_client, kbs["Shared"])["docId"]


# ── 审核 ──

def test_pending_file_is_not_in_the_kb_until_approved(admin_client, auth_client, kb, audit_rows):
    emp = auth_client(role="presales")
    r = upload_mine(emp, text="离心机 转鼓 动平衡")
    assert kb.docs == {} and found_ids(emp, "转鼓 动平衡") == set()
    assert admin_client.get("/api/documents/review/count").json() == {"pending": 1}
    pending = admin_client.get("/api/documents?review=Pending").json()
    assert [(p["id"], p["review"], p["uploaderName"], p["uploaderRole"]) for p in pending] == [
        (r["docId"], "Pending", emp.user.display_name, "售前工程师")]
    # 没审过的不能送去读
    refused = admin_client.post("/api/documents/parse", json={"docIds": [r["docId"]]})
    assert refused.status_code == 422 and refused.json()["code"] == "DOC_NOT_APPROVED"

    assert approve(admin_client, r["docId"]) == 1
    d = doc_row(r["docId"])
    assert (d.review, d.parse_status, d.kb_enabled) == ("Approved", "Parsed", True)
    assert d.reviewed_at is not None and d.kb_doc_id in kb.docs and d.kb_dataset_id in kb.datasets
    assert kb.docs[d.kb_doc_id].enabled and kb.docs[d.kb_doc_id].meta["rtqen_doc_id"] == r["docId"]
    assert found_ids(emp, "转鼓 动平衡") == {r["docId"]}
    assert audit_rows("doc.approve")[-1].detail == {"count": 1, "titles": ["说明"]}
    assert approve(admin_client, r["docId"]) == 0            # 已经审过的再点不算
    assert admin_client.get("/api/documents/review/count").json() == {"pending": 0}
    mine = emp.get("/api/my-files").json()
    assert [(m["review"], m["parseStatus"], m["chunkCount"], m["kbName"]) for m in mine] == [
        ("Approved", "Parsed", 1, "本公司私有库")]


def test_reject_needs_a_reason_and_the_uploader_sees_it(admin_client, auth_client, kb):
    emp = auth_client(role="presales")
    r = upload_mine(emp)
    no_reason = admin_client.post("/api/documents/review/reject", json={"docIds": [r["docId"]], "reason": "  "})
    assert no_reason.status_code == 422 and no_reason.json() == {
        "code": "REJECT_REASON_REQUIRED", "message": "驳回要写原因，上传人能看到"}
    ok = admin_client.post("/api/documents/review/reject", json={"docIds": [r["docId"]], "reason": "乙" * 600})
    assert ok.json() == {"rejected": 1}
    mine = emp.get("/api/my-files").json()[0]
    assert mine["review"] == "Rejected" and mine["reviewNote"] == "乙" * 500     # 原因最多留 500 字
    assert kb.docs == {}
    assert admin_client.post("/api/documents/parse", json={"docIds": [r["docId"]]}).json()["code"] == "DOC_NOT_APPROVED"


def test_review_hints_point_out_duplicates(admin_client, auth_client):
    emp = auth_client(role="presales")
    first = upload_mine(emp, name="协议.txt", text="一样的内容")
    approve(admin_client, first["docId"])
    same = upload_mine(emp, name="另一个名字.txt", text="一样的内容")
    named = upload_mine(emp, name="协议.txt", text="内容不一样")
    fresh = upload_mine(emp, name="全新.txt", text="全新的内容")
    hints = {p["id"]: p["reviewHint"] for p in admin_client.get("/api/documents?review=Pending").json()}
    assert hints == {same["docId"]: "内容与库里已有文件完全相同", named["docId"]: "库里有同名文件（可能是旧版本）",
                     fresh["docId"]: None}


def test_who_may_review(org, admin_client, db, me_of, kb, files_root, audit_rows):
    from app.core.errors import ApiError
    from app.modules.documents.storage import FileStorage

    storage = FileStorage(files_root)
    by_a = upload_mine(org["a"])["docId"]
    by_c = upload_mine(org["c"])["docId"]
    by_loner = upload_mine(org["loner"])["docId"]
    ids = [uuid.UUID(x) for x in (by_a, by_c, by_loner)]

    # 普通员工不是审批人：拒绝并记录
    try:
        review.approve(db, me_of(org["b"].user), kb, storage, ids)
        raise AssertionError("应该被拒绝")
    except ApiError as e:
        assert (e.status, e.code) == (403, "FORBIDDEN_APPROVAL")
    assert audit_rows("authz.denied")[-1].username == "b"

    # 部门主管只管本部门（和下级部门）的人交的：别人的悄悄跳过，不报错
    boss = me_of(org["boss"].user)
    assert [str(p["id"]) for p in review.pending_for(db, boss)] == [by_a]
    assert review.summary(db, boss) == {"isApprover": True, "isAdmin": False, "isHead": True, "files": 1}
    assert review.approve(db, boss, kb, storage, ids) == 1
    db.expire_all()
    assert doc_row(by_a).review == "Approved" and doc_row(by_a).reviewed_by_id == org["boss"].user.id
    assert doc_row(by_c).review == "Pending" and doc_row(by_loner).review == "Pending"
    assert review.reject(db, boss, ids, "不归我审的不该动") == 0
    assert [h["id"] for h in review.history(db, boss)] == [uuid.UUID(by_a)]

    # 没部门、或一路往上没主管的：只有资料管理员能审
    assert approve(admin_client, by_c, by_loner) == 2
    # 主管没有资料管理权限，进不了后台那两个接口
    assert org["boss"].post("/api/documents/review/approve", json={"docIds": [by_a]}).status_code == 403
    assert review.summary(db, me_of(org["b"].user)) == {"isApprover": False, "isHead": False, "files": 0}


def test_department_head_upload_is_approved_at_once(org, kb):
    ctx = org["boss"].get("/api/my-files/context").json()
    assert (ctx["autoApprove"], ctx["approverName"]) == (True, None)
    r = upload_mine(org["boss"], text="主管自己传的 减速机 润滑")
    assert (r["review"], r["parseStatus"]) == ("Approved", "Parsed")
    assert found_ids(org["a"], "减速机 润滑") == {r["docId"]}
    # 普通员工：交给最近的主管；没主管可找的交管理员
    assert org["a"].get("/api/my-files/context").json()["approverName"] == "boss"
    ctx = org["c"].get("/api/my-files/context").json()
    assert (ctx["autoApprove"], ctx["approverName"], ctx["customerRequests"]) == (False, None, [])


# ── 上传人撤回 ──

def test_uploader_withdraws_only_unapproved_own_files(admin_client, auth_client, files_root, audit_rows):
    emp, other = auth_client(role="presales"), auth_client(role="presales")
    pending = upload_mine(emp, name="待审.txt")["docId"]
    approved = upload_mine(emp, name="已过.txt")["docId"]
    approve(admin_client, approved)

    # 别人的文件按「不存在」处理，不透露有这份文件
    r = other.delete(f"/api/my-files/{pending}")
    assert r.status_code == 422 and r.json() == {"code": "DOC_NOT_FOUND", "message": "文件不存在"}
    r = emp.delete(f"/api/my-files/{approved}")
    assert r.status_code == 422 and r.json()["code"] == "DOC_ALREADY_APPROVED"

    key = doc_row(pending).file_key
    assert (files_root / key).is_file()
    assert emp.delete(f"/api/my-files/{pending}").status_code == 204
    assert doc_row(pending) is None and not (files_root / key).exists()     # 原件一起删
    assert audit_rows("doc.withdraw")[-1].detail == {"title": "待审", "review": "Pending"}
    assert [m["id"] for m in emp.get("/api/my-files").json()] == [approved]


# ── 送去读：只存档、加过密、知识库连不上、还没读完 ──

def test_unreadable_formats_are_stored_only(admin_client, kbs, kb):
    r = upload_admin(admin_client, kbs["Private"], name="总装图.dwg")
    assert admin_client.post(f"/api/documents/{r['docId']}/parse").json() == {"queued": 0}
    assert doc_row(r["docId"]).parse_status == "StoredOnly" and kb.docs == {}
    refused = admin_client.post(f"/api/documents/{r['docId']}/reparse", json={"newStrategy": None})
    assert refused.status_code == 422 and refused.json()["code"] == "DOC_STORED_ONLY"


def test_encrypted_file_fails_with_a_reason_before_reaching_the_kb(admin_client, kbs, kb):
    head = bytes([0, 0, 0x5B, 0, 0xE5, 0x8B, 0x87, 0x65]) + b"..."
    r = admin_client.post("/api/documents", files={"file": ("协议.pdf", head, "application/pdf")},
                          data={"kbId": str(kbs["Private"])}).json()
    admin_client.post("/api/documents/parse", json={"docIds": [r["docId"]]})
    d = doc_row(r["docId"])
    assert d.parse_status == "Failed" and d.parse_error.startswith("文件被加密软件加过密")
    assert kb.docs == {}
    job = admin_client.get("/api/documents/queue").json()[0]
    assert (job["docId"], job["status"], job["kind"], job["attempts"]) == (r["docId"], "Failed", "Parse", 1)
    assert job["lastError"].startswith("文件被加密软件加过密") and job["docTitle"] == "协议"


def test_kb_unreachable_means_waiting_then_retried(admin_client, auth_client, kb):
    emp = auth_client(role="presales")
    r = upload_mine(emp, text="联轴器 对中 步骤")

    def down(*a, **k):
        raise ConnectionError("知识库连不上")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(kb, "upload_document", down)
        assert approve(admin_client, r["docId"]) == 1           # 审核照常算数
        d = doc_row(r["docId"])
        assert (d.review, d.parse_status, d.parse_error) == ("Approved", "Waiting", None)   # 等着，不算失败
        assert admin_client.get("/api/documents/queue").json()[0]["status"] == "Waiting"
        assert found_ids(emp, "联轴器 对中") == set()

    assert admin_client.post("/api/documents/sync").json() == {"updated": 1}
    assert doc_row(r["docId"]).parse_status == "Parsed"
    assert found_ids(emp, "联轴器 对中") == {r["docId"]}
    assert admin_client.get("/api/documents/queue").json()[0]["status"] == "Succeeded"


def test_parse_progress_is_tracked_until_done(admin_client, auth_client, kb, monkeypatch):
    emp = auth_client(role="presales")
    r = upload_mine(emp, text="换热器 结垢 清洗")
    real_parse = kb.parse
    monkeypatch.setattr(kb, "parse", lambda dataset_id, doc_ids: None)     # 知识库收下了，还没读完
    approve(admin_client, r["docId"])
    d = doc_row(r["docId"])
    assert d.parse_status == "Queued" and not d.kb_enabled and not kb.docs[d.kb_doc_id].enabled
    assert found_ids(emp, "换热器 结垢") == set()
    assert admin_client.get(f"/api/documents/{r['docId']}").json()["searchable"] is False

    real_parse(d.kb_dataset_id, [d.kb_doc_id])                            # 那边读完了
    detail = admin_client.get(f"/api/documents/{r['docId']}").json()       # 看详情时顺手对进度
    assert (detail["parseStatus"], detail["searchable"], detail["chunkCount"]) == ("Parsed", True, 1)
    assert kb.docs[d.kb_doc_id].enabled
    assert found_ids(emp, "换热器 结垢") == {r["docId"]}


def test_reparse_and_reparse_all(admin_client, auth_client, kbs, kb):
    done = upload_admin(admin_client, kbs["Private"], name="一.txt", text="第一版 内容")["docId"]
    fresh = upload_admin(admin_client, kbs["Private"], name="二.txt")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [done]})
    kb_doc_id = doc_row(done).kb_doc_id
    assert admin_client.post(f"/api/documents/{done}/reparse", json={"newStrategy": "ByClause"}).status_code == 204
    d = doc_row(done)
    assert (d.parse_status, d.kb_doc_id, d.chunk_strategy_override, d.parse_version) == ("Parsed", kb_doc_id, "ByClause", 2)
    # 全部重新读：只动已经读过（或没读成）的，没送过的不动
    assert admin_client.post("/api/documents/reparse-all").json() == {"queued": 1}
    assert doc_row(fresh).parse_status == "NotParsed"
    kinds = [j["kind"] for j in admin_client.get("/api/documents/queue").json()]
    assert sorted(kinds) == ["Parse", "Reparse", "Reparse"]


def test_parse_batch_limit(admin_client, kbs, set_config):
    set_config("upload.max_batch", "1")
    ids = [upload_admin(admin_client, kbs["Private"], name=f"{i}.txt")["docId"] for i in range(2)]
    r = admin_client.post("/api/documents/parse", json={"docIds": ids})
    assert r.status_code == 422 and r.json() == {"code": "BATCH_TOO_LARGE", "message": "一次最多提交 1 份"}


# ── 后台列表、统计、删除 ──

def test_list_filters_and_stats(admin_client, auth_client, kbs, make_dept):
    dept = make_dept("技术部")
    emp = auth_client(role="presales", username="zhang", display_name="张工", department_id=dept)
    one = upload_mine(emp, name="泵 说明.txt")["docId"]
    two = upload_mine(emp, name="阀门.txt")["docId"]
    approve(admin_client, one)
    by_admin = upload_admin(admin_client, kbs["Public"], name="宣传册.txt")["docId"]

    def ids(query=""):
        return {r["id"] for r in admin_client.get(f"/api/documents{query}").json()}

    assert ids() == {one, two, by_admin}
    assert ids(f"?kbId={kbs['Public']}") == {by_admin}
    assert ids("?status=Parsed") == {one}
    assert ids("?review=Pending") == {two}
    assert ids("?search=阀") == {two}
    assert admin_client.get("/api/documents?status=Nope").json()["code"] == "STATUS_INVALID"
    row = next(r for r in admin_client.get("/api/documents").json() if r["id"] == one)
    assert {"id", "title", "fileName", "kbId", "kbName", "classification", "parseStatus", "parseError", "fileSize",
            "uploadedAt", "docCategory", "customerName", "projectNo", "uploadedById", "review", "reviewNote",
            "uploaderName", "uploaderRole", "reviewHint", "kbNames", "visibility", "shareDeptNames"} <= set(row)
    assert (row["uploaderName"], row["kbNames"], row["docCategory"]) == ("张工", ["本公司私有库"], None)

    stats = admin_client.get("/api/documents/stats").json()
    total = stats["total"]
    assert (total["count"], total["done"], total["pending"], total["working"], total["recent"]) == (3, 1, 1, 1, 3)
    assert total["count"] == sum(total[k] for k in ("done", "stored", "working", "failed", "pending", "rejected"))
    first = stats["users"][0]
    assert (first["userId"], first["name"], first["dept"], first["tally"]["count"]) == (str(emp.user.id), "张工", "技术部", 2)
    assert emp.get("/api/documents").status_code == 403


def test_delete_removes_row_original_and_kb_copy(admin_client, kbs, kb, files_root, audit_rows):
    r = upload_admin(admin_client, kbs["Private"])
    admin_client.post("/api/documents/parse", json={"docIds": [r["docId"]]})
    d = doc_row(r["docId"])
    assert d.kb_doc_id in kb.docs and (files_root / d.file_key).is_file()
    assert admin_client.delete(f"/api/documents/{r['docId']}").status_code == 204
    assert doc_row(r["docId"]) is None and d.kb_doc_id not in kb.docs and not (files_root / d.file_key).exists()
    assert audit_rows("doc.delete")[-1].detail == {"title": "手册", "kb": "本公司私有库", "files": 1}
    assert admin_client.get("/api/documents/queue").json() == []
    gone = admin_client.delete(f"/api/documents/{r['docId']}")
    assert gone.status_code == 422 and gone.json() == {"code": "DOC_NOT_FOUND", "message": "文档不存在"}


# ── 批量修正元数据 ──

@pytest.fixture()
def metas(admin_client, kbs, db):
    """私有库两份、共享库一份，都带着信息表；词表里有这几个词，台账里有一个项目。返回 {名字: 文件编号}。"""
    from app.modules.documents.models import DocMetadata, Document, KnowledgeBase
    from app.modules.projects.models import Project
    from app.modules.vocab.models import VocabTerm

    for key, value, on in (("device_type", "测试釜", True), ("doc_category", "测试协议", True), ("doc_category", "停用类", False)):
        db.add(VocabTerm(vocab_key=key, value=value, is_active=on))
    ids = {n: uuid.UUID(upload_admin(admin_client, kbs["Private"], name=f"{n}.txt", text=n)["docId"]) for n in ("甲", "乙", "丙")}
    db.get(Document, ids["丙"]).kb_id = kbs["Shared"]
    for n, customer, year in (("甲", "滨化", 2024), ("乙", "万华", 2024), ("丙", "滨化", 2024)):
        db.add(DocMetadata(document_id=ids[n], customer_name=customer, year=year, device_type="旧类型", doc_category="旧类别"))
    db.add(Project(project_no="P-2024-001", company_id=db.get(KnowledgeBase, kbs["Private"]).company_id or uuid.uuid4(),
                   customer_name="滨化", year=2024, device_type="测试釜"))
    db.commit()
    return ids


def _batch(client, where: dict, to: dict):
    r = client.post("/api/documents/metadata/batch", json={"filter": where, "set": to})
    return r.status_code, r.json()


def test_metadata_batch_changes_only_what_matches(admin_client, metas, kbs, db, audit_rows):
    from app.modules.documents.models import DocMetadata

    # 和页面发的一样：没填的是 null
    status, body = _batch(admin_client, {"customerName": "滨化", "docCategory": None, "year": 2024},
                          {"deviceType": None, "docCategory": "测试协议", "projectNo": "P-2024-001"})
    assert (status, body) == (200, {"affected": 1})
    rows = {n: db.get(DocMetadata, i) for n, i in metas.items()}
    assert (rows["甲"].doc_category, rows["甲"].project_no, rows["甲"].device_type) == ("测试协议", "P-2024-001", "旧类型")
    assert rows["乙"].doc_category == "旧类别"
    assert rows["丙"].doc_category == "旧类别"                    # 共享库由总部下发，不是总部的不碰
    (log,) = audit_rows("meta.batch_update")
    assert log.detail["affected"] == 1 and log.detail["filter"]["customerName"] == "滨化"
    assert log.detail["set"]["docCategory"] == "测试协议"
    assert _batch(admin_client, {"kbId": str(kbs["Private"])}, {"year": 2020, "customerName": "新名"})[1] == {"affected": 2}
    db.expire_all()
    assert {db.get(DocMetadata, metas[n]).year for n in ("甲", "乙")} == {2020}
    assert _batch(admin_client, {"customerName": "没有这家"}, {"year": 2020})[1] == {"affected": 0}


def test_headquarters_may_batch_change_the_shared_library(admin_client, metas, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "node_is_headquarters", True)
    assert _batch(admin_client, {"customerName": "滨化"}, {"docCategory": "测试协议"})[1] == {"affected": 2}


def test_metadata_batch_refusals(admin_client, auth_client, metas, audit_rows):
    for where, to, code, message in (
        ({"customerName": " ", "year": None}, {"docCategory": "测试协议"}, "BATCH_FILTER_EMPTY", "批量修正必须至少给一个筛选条件，不允许全库改写"),
        ({"year": 2024}, {"docCategory": "", "projectNo": None}, "BATCH_SET_EMPTY", "没有要写入的值"),
        ({"year": 2024}, {"deviceType": "飞船"}, "META_DEVICE_TYPE", "设备类型「飞船」不在受控词表中"),
        ({"year": 2024}, {"docCategory": "停用类"}, "META_DOC_CATEGORY", "文档类别「停用类」不在受控词表中"),
        ({"year": 2024}, {"projectNo": "P-9"}, "META_PROJECT_NOT_FOUND", "项目编号 P-9 不在台账中"),
    ):
        assert _batch(admin_client, where, to) == (422, {"code": code, "message": message})
    # 两项权限都要有，和老系统一样
    for perms, status in ((["corpus.manage"], 403), (["meta.manage"], 403), (["corpus.manage", "meta.manage"], 200)):
        assert _batch(auth_client(permissions=perms), {"customerName": "没有"}, {"year": 2020})[0] == status
    assert len(audit_rows("meta.batch_update")) == 1
