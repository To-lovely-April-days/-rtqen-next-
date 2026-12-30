"""审批收件箱：谁是审批人、新增客户申请、接进来的文件审批。"""
import uuid

import pytest

from app.modules.org import hooks, service


@pytest.fixture()
def team(make_dept, make_user, put_in_dept):
    """销售中心（老板 boss）→ 售前部（主管 wang）：员工 zhang；另一个部门 综合部（没主管）：员工 lone。"""
    boss, wang = make_user("boss", display_name="老板"), make_user("wang", display_name="王建国")
    zhang, lone = make_user("zhang", display_name="张伟"), make_user("lone", display_name="孤零零")
    sales = make_dept("销售中心", head=boss)
    pre = make_dept("售前部", parent=sales, head=wang)
    other = make_dept("综合部")
    put_in_dept(zhang, pre)
    put_in_dept(lone, other)
    return {"boss": boss, "wang": wang, "zhang": zhang, "lone": lone, "pre": pre}


def _me(db, user):
    from app.core.deps import build_current_user

    return build_current_user(db, user.id, check_session=False)


def test_scope_and_approver_rules_for_other_modules(team, db):
    wang, zhang, boss, lone = (_me(db, team[k]) for k in ("wang", "zhang", "boss", "lone"))
    s = service.scope_of(db, wang)
    assert s.is_head and s.is_approver and not s.all
    assert s.covers(team["zhang"].id) and not s.covers(team["wang"].id) and not s.covers(team["lone"].id)
    assert service.scope_of(db, boss).covers(team["wang"].id) and service.scope_of(db, boss).covers(team["zhang"].id)
    assert not service.scope_of(db, zhang).is_approver

    assert service.approver_for(db, zhang) == service.ApproverInfo(False, "王建国")
    assert service.approver_for(db, wang) == service.ApproverInfo(True, None)          # 主管自己交的直接通过
    assert service.approver_for(db, lone) == service.ApproverInfo(False, None)         # 没主管可找：交系统管理员
    assert service.approver_for(db, wang, team["zhang"].id).approver_name == "王建国"
    assert service.is_head(db, team["wang"].id) and not service.is_head(db, team["zhang"].id)


def test_summary_says_who_is_an_approver(team, login_as, admin_client, client):
    assert client.get("/api/approvals/summary").status_code == 401
    assert login_as("zhang").get("/api/approvals/summary").json() == {
        "isApprover": False, "isHead": False, "files": 0, "customers": 0}
    assert login_as("wang").get("/api/approvals/summary").json() == {
        "isApprover": True, "isAdmin": False, "isHead": True, "files": 0, "customers": 0}
    assert admin_client.get("/api/approvals/summary").json() == {
        "isApprover": True, "isAdmin": True, "isHead": False, "files": 0, "customers": 0}


def test_customer_request_goes_to_the_head_and_can_be_renamed_on_approval(team, login_as, db, audit_rows):
    zhang = _me(db, team["zhang"])
    row = service.request_customer(db, zhang, " 某新材料科技有限公司 ", " 新客户，下周投标 ")
    assert (row["name"], row["reason"], row["status"], row["requesterName"], row["requesterDept"]) == \
        ("某新材料科技有限公司", "新客户，下周投标", "Pending", "张伟", "售前部")
    assert service.request_customer(db, zhang, "某新材料科技有限公司", None)["id"] == row["id"]    # 同名还在等的：不重复建
    assert [r["id"] for r in service.my_customer_requests(db, zhang)] == [row["id"]]
    with pytest.raises(Exception) as e:
        service.request_customer(db, zhang, "某", None)
    assert e.value.code == "CUSTOMER_NAME_REQUIRED"
    db.rollback()

    wang = login_as("wang")
    assert wang.get("/api/approvals/summary").json()["customers"] == 1
    pending = wang.get("/api/approvals/customers").json()
    assert len(pending) == 1 and pending[0]["similar"] == []
    assert set(pending[0]) == {"id", "name", "reason", "requestedById", "requesterName", "requesterDept", "requestedAt",
                               "status", "finalName", "reviewNote", "reviewedAt", "similar"}
    rid = pending[0]["id"]

    # 不归他审的人看不到，也批不了，还要留痕
    lone = login_as("lone")
    assert lone.get("/api/approvals/customers").json() == []
    r = lone.post(f"/api/approvals/customers/{rid}/approve", json={})
    assert (r.status_code, r.json()["code"]) == (403, "FORBIDDEN_APPROVAL")
    assert audit_rows("customer.review")[0].result == "Denied"

    assert wang.post(f"/api/approvals/customers/{rid}/approve", json={"name": " 某新材料有限公司 "}).status_code == 204
    r = wang.post(f"/api/approvals/customers/{rid}/approve", json={})
    assert (r.status_code, r.json()["code"]) == (422, "REQUEST_DONE")
    assert wang.get("/api/approvals/customers").json() == []
    assert audit_rows("customer.approve")[0].detail == {"Name": "某新材料科技有限公司", "finalName": "某新材料有限公司"}
    db.expire_all()
    assert service.customer_names(db, zhang) == ["某新材料有限公司"]
    with pytest.raises(Exception) as e:
        service.request_customer(db, zhang, "某新材料有限公司", None)
    assert e.value.code == "CUSTOMER_EXISTS"
    db.rollback()

    history = wang.get("/api/approvals/history").json()
    assert len(history) == 1
    assert {k: history[0][k] for k in ("kind", "title", "review", "note", "by")} == {
        "kind": "customer", "title": "某新材料有限公司", "review": "Approved", "note": None, "by": "张伟"}

    # 再提一个相近的名字：提醒别重复建
    service.request_customer(db, zhang, "某新材料股份公司", None)
    assert wang.get("/api/approvals/customers").json()[0]["similar"] == ["某新材料有限公司"]


def test_reject_needs_a_reason(team, login_as, db):
    zhang = _me(db, team["zhang"])
    rid = str(service.request_customer(db, zhang, "扬子石化", None)["id"])
    wang = login_as("wang")
    r = wang.post(f"/api/approvals/customers/{rid}/reject", json={"reason": " "})
    assert (r.status_code, r.json()["code"]) == (422, "REJECT_REASON_REQUIRED")
    assert wang.post(f"/api/approvals/customers/{rid}/reject", json={"reason": "写全称"}).status_code == 204
    mine = service.my_customer_requests(db, zhang)
    assert (mine[0]["status"], mine[0]["reviewNote"]) == ("Rejected", "写全称")
    r = wang.post(f"/api/approvals/customers/{uuid.uuid4()}/reject", json={"reason": "x"})
    assert (r.status_code, r.json()["code"]) == (422, "REQUEST_NOT_FOUND")


def test_heads_and_admins_add_customers_directly(team, login_as, admin_client, db, audit_rows):
    r = login_as("zhang").post("/api/approvals/customers", json={"name": "扬子石化"})
    assert (r.status_code, r.json()["code"]) == (403, "FORBIDDEN_CUSTOMER")
    assert audit_rows("customer.add")[0].result == "Denied"

    wang = login_as("wang")
    assert wang.post("/api/approvals/customers", json={"name": "扬子石化"}).status_code == 204
    assert wang.post("/api/approvals/customers", json={"name": "扬子石化"}).status_code == 204     # 已经有了：什么都不做
    assert admin_client.post("/api/approvals/customers", json={"name": "滨化集团"}).status_code == 204
    assert admin_client.post("/api/approvals/customers", json={"name": "滨"}).json()["code"] == "CUSTOMER_NAME_REQUIRED"
    assert service.customer_names(db, _me(db, team["zhang"])) == ["扬子石化", "滨化集团"]
    assert len([a for a in audit_rows("customer.add") if a.result == "Success"]) == 2

    # 主管自己提申请：直接进名单，不用等人审
    row = service.request_customer(db, _me(db, team["wang"]), "华东理工大学", None)
    assert row["status"] == "Approved" and row["id"] == uuid.UUID(int=0)
    assert "华东理工大学" in service.customer_names(db, _me(db, team["zhang"]))


def test_customer_list_can_be_plugged_in_by_the_vocabulary_module(team, login_as, db):
    names, renamed = ["滨化集团"], []
    hooks.register_customer_directory(
        names=lambda db, me: list(names),
        add=lambda db, me, name: names.append(name),
        rename=lambda db, me, old, new, by: renamed.append((old, new, by)))
    zhang = _me(db, team["zhang"])
    rid = str(service.request_customer(db, zhang, "滨化股份有限公司", None)["id"])
    wang = login_as("wang")
    assert wang.get("/api/approvals/customers").json()[0]["similar"] == ["滨化集团"]
    assert wang.post(f"/api/approvals/customers/{rid}/approve", json={"name": "滨化股份"}).status_code == 204
    assert names == ["滨化集团", "滨化股份"]
    assert renamed == [("滨化股份有限公司", "滨化股份", team["zhang"].id)]    # 申请人用旧名交的文件跟着改名
    assert wang.post("/api/approvals/customers", json={"name": "扬子石化"}).status_code == 204
    assert names[-1] == "扬子石化"


def test_file_review_is_plugged_in_by_the_documents_module(team, login_as, admin_client, db):
    wang, zhang = login_as("wang"), login_as("zhang")
    # 没接上：待审是空的，点通过回 501
    assert wang.get("/api/approvals/files").json() == []
    r = wang.post("/api/approvals/files/approve", json={"docIds": [str(uuid.uuid4())]})
    assert (r.status_code, r.json()["code"]) == (501, "NOT_IMPLEMENTED")

    docs = [
        {"id": str(uuid.uuid4()), "title": "张伟交的", "uploadedById": str(team["zhang"].id), "customerName": "扬子石化"},
        {"id": str(uuid.uuid4()), "title": "别的部门交的", "uploadedById": team["lone"].id, "customerName": None},
        {"id": str(uuid.uuid4()), "title": "主管自己交的", "uploadedById": str(team["wang"].id)},
    ]
    done = []
    hooks.register_file_review(
        pending=lambda db, me: [dict(d) for d in docs],
        approve=lambda db, me, ids: done.append(("approve", me.username, ids)) or len(ids),
        reject=lambda db, me, ids, reason: done.append(("reject", me.username, ids, reason)) or len(ids),
        history=lambda db, me: [{"kind": "file", "id": docs[0]["id"], "title": "张伟交的", "review": "Approved",
                                 "note": None, "at": "2026-12-30T08:00:00+00:00", "by": "张伟"}])

    assert [d["title"] for d in wang.get("/api/approvals/files").json()] == ["张伟交的"]       # 只有本部门的
    assert wang.get("/api/approvals/summary").json()["files"] == 1
    assert [d["title"] for d in admin_client.get("/api/approvals/files").json()] == ["张伟交的", "别的部门交的", "主管自己交的"]
    assert zhang.get("/api/approvals/files").json() == []

    # 客户名还在申请里：提示先处理客户申请
    service.request_customer(db, _me(db, team["zhang"]), "扬子石化", None)
    assert wang.get("/api/approvals/files").json()[0]["reviewHint"] == "客户「扬子石化」待确认"

    assert wang.post("/api/approvals/files/approve", json={"docIds": [docs[0]["id"]]}).json() == {"approved": 1}
    assert wang.post("/api/approvals/files/reject", json={"docIds": [docs[0]["id"]], "reason": "不清楚"}).json() == {"rejected": 1}
    assert done == [("approve", "wang", [uuid.UUID(docs[0]["id"])]), ("reject", "wang", [uuid.UUID(docs[0]["id"])], "不清楚")]
    assert [h["kind"] for h in wang.get("/api/approvals/history").json()] == ["file"]
