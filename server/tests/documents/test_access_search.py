"""查资料只查得到让看的：密级、公司、库的层级、部门可见、审核、下架。下载 / 预览按同一套规矩，拒绝的原因进操作记录。"""
from __future__ import annotations

import uuid

from app.modules.documents import access as acc
from app.modules.documents import review
from tests.documents.conftest import (
    approve, doc_row, download_status, found_ids, last_deny_reason, search, upload_admin, upload_mine,
)


def _approved(client, admin_client, **kw) -> str:
    r = upload_mine(client, **kw)
    assert approve(admin_client, r["docId"]) == 1
    return r["docId"]


# ── 密级 ──

def test_classification_limits_search_and_download(admin_client, auth_client, audit_rows):
    presales, aftersales = auth_client(role="presales"), auth_client(role="aftersales")
    secret = _approved(presales, admin_client, text="报价 合同 金额 条款", classification="Confidential")
    plain = _approved(presales, admin_client, text="报价 合同 流程 说明", classification="Internal")
    assert found_ids(presales, "报价 合同") == {secret, plain}
    assert found_ids(aftersales, "报价 合同") == {plain}        # 售后看不了机密
    assert download_status(aftersales, plain) == (200, None)
    assert download_status(aftersales, secret) == (403, "FORBIDDEN_DOCUMENT")
    assert last_deny_reason(audit_rows) == "classification_out_of_scope"
    # 对外只说一句含糊的话，不透露这份文件的情况
    assert aftersales.get(f"/api/files/{secret}").json()["message"] == "你没有查看该文档的权限。本次请求已被记录。"
    assert aftersales.get(f"/api/files/{secret}/images").status_code == 403
    assert last_deny_reason(audit_rows, "doc.images") == "classification_out_of_scope"


# ── 公司 ──

def test_other_company_cannot_search_or_download(admin_client, auth_client, other_company, audit_rows):
    ours = auth_client(role="presales")
    theirs = auth_client(role="presales", company_id=other_company["id"])
    doc = _approved(ours, admin_client, text="电机 轴承 型号 清单")
    assert found_ids(ours, "电机 轴承") == {doc}
    assert found_ids(theirs, "电机 轴承") == set()
    assert download_status(theirs, doc) == (403, "FORBIDDEN_DOCUMENT")
    assert last_deny_reason(audit_rows) == "company_out_of_scope"
    # 他们自己库里的，我们也查不到
    own = upload_mine(theirs, text="电机 轴承 他们的")
    assert doc_row(own["docId"]).kb_id == other_company["kb"]
    assert found_ids(ours, "电机 轴承") == {doc}


# ── 库的层级：客户只进公开库；总部审核人不进私有库 ──

def test_customer_only_reaches_the_public_kb(admin_client, auth_client, kbs, audit_rows):
    customer = auth_client(role="customer", kind="Customer")
    staff = auth_client(role="aftersales")
    private_public = upload_admin(admin_client, kbs["Private"], name="内.txt", text="保养 周期 内部版",
                                  classification="Public")["docId"]
    public = upload_admin(admin_client, kbs["Public"], name="外.txt", text="保养 周期 公开版",
                          classification="Public")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [private_public, public]})
    assert found_ids(staff, "保养 周期") == {private_public, public}
    assert found_ids(customer, "保养 周期") == {public}
    # 客户拿到编号也下不了私有库里密级标「公开」的文件：密级和库的层级是两回事
    assert download_status(customer, private_public) == (403, "FORBIDDEN_DOCUMENT")
    assert last_deny_reason(audit_rows) == "tier_out_of_scope"
    assert download_status(customer, public) == (200, None)


def test_hq_reviewer_has_no_way_into_private_kbs(admin_client, auth_client, kbs, audit_rows, monkeypatch):
    monkeypatch.setenv("NODE_IS_HEADQUARTERS", "true")
    reviewer = auth_client(role="hq_reviewer")
    private = upload_admin(admin_client, kbs["Private"], name="私.txt", text="故障 案例 私有")["docId"]
    shared = upload_admin(admin_client, kbs["Shared"], name="共.txt", text="故障 案例 共享")["docId"]
    admin_client.post("/api/documents/parse", json={"docIds": [private, shared]})
    assert found_ids(reviewer, "故障 案例") == {shared}
    assert download_status(reviewer, private) == (403, "FORBIDDEN_DOCUMENT")
    assert last_deny_reason(audit_rows) == "reviewer_no_private_access"
    assert download_status(reviewer, shared) == (200, None)


def test_no_qa_permission_means_no_search(auth_client, admin_client, audit_rows):
    uploader_only = auth_client(permissions=["corpus.upload"])
    r = uploader_only.post("/api/retrieve", json={"query": "x"})
    assert r.status_code == 403 and r.json()["message"] == "你的角色没有检索权限。本次请求已被记录。"
    assert audit_rows("authz.denied")[-1].detail == {"permission": "qa.*", "path": "/api/retrieve"}
    # 开着「只开资料夹」时就是这样的人：查不了，但自己交的和别人对全公司的内部资料照样打得开
    doc = _approved(auth_client(role="presales"), admin_client)
    assert download_status(uploader_only, doc) == (200, None)


# ── 部门可见 ──

def test_department_visibility(org, admin_client, audit_rows):
    a, b, c, boss, loner = (org[k] for k in ("a", "b", "c", "boss", "loner"))
    owner_only = _approved(a, admin_client, text="试验 记录 仅本人", visibility="Owner")
    dept = _approved(a, admin_client, text="试验 记录 本部门", visibility="Department")
    shared = _approved(a, admin_client, text="试验 记录 给销售", visibility="Departments",
                       shareDeptIds=[str(org["sales"])])
    everyone = _approved(a, admin_client, text="试验 记录 全公司")

    assert found_ids(a, "试验 记录") == {owner_only, dept, shared, everyone}
    assert found_ids(boss, "试验 记录") == {owner_only, dept, shared, everyone}    # 主管看得到下面的人交的
    assert found_ids(b, "试验 记录") == {dept, everyone}                           # 同部门同事
    assert found_ids(c, "试验 记录") == {shared, everyone}                         # 分享给销售中心，华东组在它下面
    assert found_ids(loner, "试验 记录") == {everyone}
    # 资料管理员不是主管：查不到别人「只给本人和主管」的（老系统就是这样），但管资料要看，能直接打开
    assert found_ids(admin_client, "试验 记录") == {everyone}
    assert download_status(admin_client, owner_only) == (200, None)

    assert download_status(b, owner_only) == (403, "FORBIDDEN_DOCUMENT")
    assert last_deny_reason(audit_rows) == "visibility"
    assert download_status(b, dept) == (200, None)
    assert download_status(b, shared) == (403, "FORBIDDEN_DOCUMENT")
    assert download_status(c, shared) == (200, None)
    assert download_status(boss, owner_only) == (200, None)
    row = next(r for r in admin_client.get("/api/documents").json() if r["id"] == shared)
    assert (row["visibility"], row["shareDeptNames"]) == ("Departments", ["销售中心"])


def test_changing_the_share_scope_takes_effect_at_once(org, admin_client, db, audit_rows):
    a, b, c = org["a"], org["b"], org["c"]
    doc = _approved(a, admin_client, text="配方 工艺 参数", visibility="Owner")
    assert found_ids(b, "配方 工艺") == set() and found_ids(c, "配方 工艺") == set()

    assert a.patch(f"/api/my-files/{doc}", json={"visibility": "Department"}).status_code == 204
    assert found_ids(b, "配方 工艺") == {doc} and found_ids(c, "配方 工艺") == set()
    assert doc_row(doc).review == "Approved" and doc_row(doc).scope_changed_at is not None    # 改范围不用再审

    assert a.patch(f"/api/my-files/{doc}", json={"visibility": "Departments", "shareDeptIds": [str(org["east"])]}
                   ).status_code == 204
    assert found_ids(b, "配方 工艺") == set() and found_ids(c, "配方 工艺") == {doc}
    mine = next(m for m in a.get("/api/my-files").json() if m["id"] == doc)
    assert (mine["visibility"], mine["shareDepts"]) == ("Departments", [{"id": str(org["east"]), "name": "华东组"}])

    none_picked = a.patch(f"/api/my-files/{doc}", json={"visibility": "Departments", "shareDeptIds": []})
    assert none_picked.status_code == 422 and none_picked.json()["code"] == "SHARE_DEPTS_REQUIRED"
    unknown = a.patch(f"/api/my-files/{doc}", json={"visibility": "Departments", "shareDeptIds": [str(uuid.uuid4())]})
    assert unknown.json()["code"] == "SHARE_DEPT_NOT_FOUND"
    assert a.patch(f"/api/my-files/{doc}", json={"visibility": "Everyone"}).json()["code"] == "VISIBILITY_INVALID"
    # 别人的文件改不了，按「不存在」处理
    assert b.patch(f"/api/my-files/{doc}", json={"visibility": "Company"}).json()["code"] == "DOC_NOT_FOUND"
    assert a.patch(f"/api/my-files/{doc}", json={"visibility": "Company"}).status_code == 204
    assert found_ids(b, "配方 工艺") == {doc}


# ── 审核、下架 ──

def test_unreviewed_file_opens_only_for_uploader_approver_and_manager(org, admin_client, audit_rows):
    doc = upload_mine(org["a"], visibility="Owner")["docId"]
    assert download_status(org["a"], doc) == (200, None)           # 自己传的总能打开
    assert download_status(org["boss"], doc) == (200, None)        # 审批人要看原件才能审
    assert download_status(admin_client, doc) == (200, None)       # 资料管理员
    assert download_status(org["b"], doc) == (403, "FORBIDDEN_DOCUMENT")
    assert last_deny_reason(audit_rows) == "not_reviewed"
    assert download_status(org["c"], doc) == (403, "FORBIDDEN_DOCUMENT")
    ok = [r for r in audit_rows("doc.download") if r.result == "Success"]
    assert {r.username for r in ok} == {"a", "boss", "admin"}


def test_admin_withdraw_disables_everywhere_and_unwithdraw_restores(admin_client, auth_client, kb, audit_rows):
    emp = auth_client(role="presales")
    doc = _approved(emp, admin_client, text="过期 规程 版本")
    kb_doc_id = doc_row(doc).kb_doc_id
    assert found_ids(emp, "过期 规程") == {doc}

    assert admin_client.post(f"/api/documents/{doc}/withdraw").status_code == 204
    d = doc_row(doc)
    assert d.is_withdrawn and not d.kb_enabled and not kb.docs[kb_doc_id].enabled     # 知识库那边也关了
    assert found_ids(emp, "过期 规程") == set()
    assert download_status(emp, doc) == (403, "FORBIDDEN_DOCUMENT")                   # 连上传人自己也打不开
    assert last_deny_reason(audit_rows) == "withdrawn"
    assert download_status(admin_client, doc) == (403, "FORBIDDEN_DOCUMENT")

    assert admin_client.post(f"/api/documents/{doc}/unwithdraw").status_code == 204
    assert kb.docs[kb_doc_id].enabled and found_ids(emp, "过期 规程") == {doc}
    assert emp.post(f"/api/documents/{doc}/withdraw").status_code == 403


def test_withdrawn_file_stays_hidden_even_if_the_kb_did_not_switch_it_off(admin_client, auth_client, kb, monkeypatch):
    """知识库那边没关掉（连不上）也不会漏：范围和逐条复核都按我们自己库里的状态算。"""
    emp = auth_client(role="presales")
    keep = _approved(emp, admin_client, name="留.txt", text="阀门 选型 留着")
    gone = _approved(emp, admin_client, name="撤.txt", text="阀门 选型 撤掉")

    def down(*a, **k):
        raise ConnectionError("连不上")

    with monkeypatch.context() as mp:
        mp.setattr(kb, "set_enabled", down)
        assert admin_client.post(f"/api/documents/{gone}/withdraw").status_code == 204
    d = doc_row(gone)
    assert d.is_withdrawn and d.kb_enabled and kb.docs[d.kb_doc_id].enabled     # 那边还开着
    assert found_ids(emp, "阀门 选型") == {keep}
    # 后台下一轮把开关对上
    assert admin_client.post("/api/documents/sync").json() == {"updated": 1}
    assert not kb.docs[d.kb_doc_id].enabled and not doc_row(gone).kb_enabled


def test_inactive_kb_is_not_searched(admin_client, auth_client, kbs):
    emp = auth_client(role="presales")
    doc = _approved(emp, admin_client, text="停用 的 库")
    assert found_ids(emp, "停用 的 库") == {doc}
    admin_client.put(f"/api/kbs/{kbs['Private']}", json={"name": "本公司私有库", "isActive": False})
    assert found_ids(emp, "停用 的 库") == set()


# ── 一份文件放进多个库、只在指定的库里查 ──

def test_file_in_two_kbs_is_found_through_either(admin_client, auth_client, kbs):
    second = admin_client.post("/api/kbs", json={"name": "标准规范库", "tier": "Private"}).json()["id"]
    emp = auth_client(role="presales")
    both = _approved(emp, admin_client, name="两库.txt", text="法兰 标准 两个库", kbIds=[str(kbs["Private"]), second])
    first_only = _approved(emp, admin_client, name="一库.txt", text="法兰 标准 一个库")
    assert found_ids(emp, "法兰 标准") == {both, first_only}
    assert found_ids(emp, "法兰 标准", kbIds=[second]) == {both}
    assert found_ids(emp, "法兰 标准", kbIds=[str(kbs["Private"])]) == {both, first_only}
    assert found_ids(emp, "法兰 标准", kbIds=[str(kbs["Public"])]) == set()
    row = next(r for r in admin_client.get("/api/documents").json() if r["id"] == both)
    assert row["kbNames"] == ["本公司私有库", "标准规范库"]
    assert {r["id"] for r in admin_client.get(f"/api/documents?kbId={second}").json()} == {both}


# ── 给工具那块用的入口 ──

def test_allowed_scope_for_tools(org, admin_client, db, me_of, kb):
    a = org["a"]
    owner_only = _approved(a, admin_client, text="密封 结构 仅本人", visibility="Owner")
    everyone = _approved(a, admin_client, text="密封 结构 全公司")
    d_owner, d_all = doc_row(owner_only), doc_row(everyone)

    # a 自己：这个库里的文件全能查 → 不用一份份点名
    datasets, documents, check = acc.allowed_scope(db, me_of(a.user))
    assert datasets == [d_all.kb_dataset_id] and documents is None
    hits = kb.retrieve("密封 结构", datasets, documents)
    assert {c.doc_id for c in hits if check(c)} == {d_owner.kb_doc_id, d_all.kb_doc_id}

    # b：只能查其中一份 → 点名；就算知识库多给了，逐条复核也挡得住
    datasets, documents, check = acc.allowed_scope(db, me_of(org["b"].user))
    assert documents == [d_all.kb_doc_id]
    leaked = kb.retrieve("密封 结构", datasets, None)
    assert {c.doc_id for c in leaked} == {d_owner.kb_doc_id, d_all.kb_doc_id}
    assert {c.doc_id for c in leaked if check(c)} == {d_all.kb_doc_id}

    # 复核是当场查库的：算完范围之后文件被下架，照样挡住
    datasets, documents, check = acc.allowed_scope(db, me_of(a.user))
    admin_client.post(f"/api/documents/{everyone}/withdraw")
    db.expire_all()
    stale = [c for c in kb.docs[d_all.kb_doc_id].chunks]
    assert stale and not check(type("C", (), {"doc_id": d_all.kb_doc_id})())
    assert not check(type("C", (), {"doc_id": "不认识的编号"})())

    # 没有问答权限、或者客户：什么都查不到
    me = me_of(a.user)
    assert acc.can_read(db, me, doc_row(owner_only)) is True
    assert acc.can_read(db, me_of(org["b"].user), doc_row(owner_only)) is False
    assert acc.read_deny_reason(db, me_of(org["b"].user), doc_row(owner_only)) == "visibility"


def test_allowed_scope_is_empty_without_a_way_in(auth_client, admin_client, db, me_of):
    _approved(auth_client(role="presales"), admin_client)
    customer = auth_client(role="customer", kind="Customer")
    datasets, documents, check = acc.allowed_scope(db, me_of(customer.user))
    assert (datasets, documents) == ([], [])
    assert check(type("C", (), {"doc_id": "x"})()) is False


def test_search_threshold_and_audit(admin_client, auth_client, audit_rows, set_config):
    emp = auth_client(role="presales")
    doc = _approved(emp, admin_client, name="搅拌器手册.txt", text="搅拌器 转速 设定")
    weak = search(emp, "搅拌器 完全 无关 的 别的 词")
    assert (weak["aboveThreshold"], weak["chunks"], weak["possiblyRelatedDocs"]) == (False, [], ["搅拌器手册"])
    assert found_ids(emp, "搅拌器 完全 无关 的 别的 词", allowBelowThreshold=True) == {doc}
    good = search(emp, "搅拌器 转速")
    assert good["aboveThreshold"] and good["topScore"] == 1.0 and good["rewrittenQuery"] == "搅拌器 转速"
    chunk = good["chunks"][0]
    assert set(chunk) == {"chunkId", "docId", "docTitle", "sectionPath", "pageNo", "text", "fusedScore",
                          "rerankScore", "classification", "projectNo"}
    assert (chunk["docTitle"], chunk["classification"], chunk["text"]) == ("搅拌器手册", "Internal", "搅拌器 转速 设定")
    last = audit_rows("retrieve.query")[-1]
    assert last.detail == {"query": "搅拌器 转速", "hits": 1, "aboveThreshold": True, "topScore": 1.0}


def test_head_approving_through_the_service_makes_it_searchable(org, db, me_of, kb, files_root):
    from app.modules.documents.storage import FileStorage

    doc = upload_mine(org["a"], text="主管 审过 的 资料", visibility="Department")["docId"]
    assert review.approve(db, me_of(org["boss"].user), kb, FileStorage(files_root), [uuid.UUID(doc)]) == 1
    assert found_ids(org["b"], "主管 审过") == {doc}
    assert found_ids(org["c"], "主管 审过") == set()
