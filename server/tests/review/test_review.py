"""总部审核故障案例：两套之间收案例的通道、审核台、只有一套时的走法、通过后进集团共享案例库。"""
from __future__ import annotations

import uuid

import pytest

from app.core.beijing import to_beijing
from app.modules.cases import kbpush
from tests.cases.conftest import body, case_row, new_case

TOKEN = "hq-accept-token-000001"
H = {"X-Sync-Token": TOKEN}


def submitted(case_id: str | None = None, **over) -> dict:
    s = {"caseId": case_id or str(uuid.uuid4()), "caseNo": "NJ-2026-0007", "sourceCompany": "南京公司",
         "submitterName": "li", "deviceModel": "CJF-5L", "alarmCode": "E-17", "phenomenon": "搅拌电机过载停机",
         "causeAnalysis": "磁力耦合卡滞", "steps": "1. 泄压\n2. 清洗", "spareParts": None, "result": "已解决",
         "extra": '{"现场温度": "-10℃"}', "createdAt": "2026-11-02T03:04:05+00:00"}
    s.update(over)
    return s


@pytest.fixture()
def token(set_config):
    set_config("sync.accept_token", TOKEN)


@pytest.fixture()
def reviewer(auth_client):
    return auth_client(role="hq_reviewer")


# ── 不是总部 ─────────────────────────────────────────────

def test_not_headquarters_refuses_everything(client, reviewer, token):
    case_id = str(uuid.uuid4())
    for r in (reviewer.get("/api/review/cases"), reviewer.get(f"/api/review/cases/{case_id}"),
              reviewer.get(f"/api/review/cases/{case_id}/similar"),
              reviewer.post(f"/api/review/cases/{case_id}/approve", json={}),
              reviewer.post(f"/api/review/cases/{case_id}/reject", json={"reason": "x"}),
              client.post("/api/sync/cases", json=submitted(), headers=H),
              client.post(f"/api/sync/cases/{case_id}/withdraw", headers=H),
              client.get("/api/sync/cases/status", params={"ids": case_id}, headers=H)):
        assert (r.status_code, r.json()["code"]) == (422, "NOT_HQ"), r.text


def test_review_needs_permission(as_hq, auth_client, client):
    assert client.get("/api/review/cases").status_code == 401
    for role in ("presales", "aftersales", "admin"):
        assert auth_client(role=role).get("/api/review/cases").status_code == 403


# ── 两套之间的通道 ───────────────────────────────────────

def test_channel_needs_node_token(as_hq, client, set_config, audit_rows):
    r = client.post("/api/sync/cases", json=submitted())            # 总部还没设令牌：谁也进不来
    assert (r.status_code, r.json()) == (403, {"code": "SYNC_TOKEN_INVALID", "message": "节点令牌无效。本次请求已被记录。"})
    set_config("sync.accept_token", "short")                         # 不够 16 个字符的令牌不算数
    assert client.post("/api/sync/cases", json=submitted(), headers={"X-Sync-Token": "short"}).status_code == 403
    set_config("sync.accept_token", TOKEN)
    assert client.post("/api/sync/cases", json=submitted(), headers={"X-Sync-Token": TOKEN + "x"}).status_code == 403
    assert client.get("/api/sync/cases/status", params={"ids": ""}).status_code == 403
    assert client.post(f"/api/sync/cases/{uuid.uuid4()}/withdraw").status_code == 403
    denied = audit_rows("case.receive")
    assert len(denied) == 5 and all(a.result == "Denied" and a.username == "sync-node" for a in denied)
    assert client.post("/api/sync/cases", json=submitted(), headers=H).status_code == 204


def test_receive_review_and_status(as_hq, client, token, reviewer, kb, audit_rows):
    s = submitted()
    case_id = s["caseId"]
    assert client.post("/api/sync/cases", json=s, headers=H).status_code == 204
    assert audit_rows("case.receive")[-1].username == "sync-node(南京公司)"

    pending = reviewer.get("/api/review/cases").json()
    assert [(p["id"], p["caseNo"], p["syncStatus"], p["sourceCompany"]) for p in pending] == [
        (case_id, "NJ-2026-0007", "Pending", "南京公司")]
    d = reviewer.get(f"/api/review/cases/{case_id}").json()
    assert d["extra"] == {"现场温度": "-10℃"} and d["createdAt"].startswith("2026-11-02T03:04:05")
    assert d["createdById"] == "00000000-0000-0000-0000-000000000000"
    assert reviewer.get(f"/api/review/cases/{uuid.uuid4()}").status_code == 404
    assert kb.docs == {}                                    # 还没通过：知识库里什么都没有

    st = client.get("/api/sync/cases/status", params={"ids": f"{case_id},不是编号,{uuid.uuid4()}"}, headers=H).json()
    assert st == [{"caseId": case_id, "syncStatus": "Pending", "rejectReason": None}]

    # 审核的人改了再通过
    r = reviewer.post(f"/api/review/cases/{case_id}/approve", json={"edited": body(result="更换轴承后恢复", alarmCode="")})
    assert r.status_code == 204
    row = case_row(case_id)
    assert row.sync_status == "Shared" and row.reviewed_by == reviewer.user.id and row.reviewed_at is not None
    assert row.result == "更换轴承后恢复" and row.alarm_code is None
    assert row.extra == {"现场温度": "-10℃"}               # 改的时候没带另外加的栏：原来的留着
    assert row.kb_doc_id is None                            # 别家交来的不进总部自己公司的案例库
    doc = kb.docs[row.shared_kb_doc_id]
    assert kb.datasets[doc.dataset_id] == {"key": kbpush.SHARED_KEY, "name": "集团共享故障案例"}
    text = doc.data.decode()
    assert text.startswith("【故障案例 NJ-2026-0007】设备型号：CJF-5L\n")
    assert text.endswith("来源公司：南京公司　录入时间：2026-11-02")
    assert "更换轴承后恢复" in text and doc.meta["scope"] == "shared" and doc.meta["source_company"] == "南京公司"
    assert audit_rows("case.approve")[0].detail == {"caseNo": "NJ-2026-0007", "edited": True}

    assert reviewer.get("/api/review/cases").json() == []
    st = client.get("/api/sync/cases/status", params={"ids": case_id}, headers=H).json()
    assert st[0]["syncStatus"] == "Shared"
    # 有结论了：不能再审、公司也撤不回
    assert reviewer.post(f"/api/review/cases/{case_id}/approve", json={}).json()["code"] == "CASE_NOT_PENDING"
    assert reviewer.post(f"/api/review/cases/{case_id}/reject", json={"reason": "x"}).json()["code"] == "CASE_NOT_PENDING"
    r = client.post(f"/api/sync/cases/{case_id}/withdraw", headers=H)
    assert (r.status_code, r.json()["code"]) == (422, "REVIEW_ALREADY_DECIDED")


def test_reject_needs_reason_and_reason_goes_back(as_hq, client, token, reviewer, kb):
    s = submitted()
    case_id = s["caseId"]
    client.post("/api/sync/cases", json=s, headers=H)
    for bad in ({}, {"reason": "  "}):
        r = reviewer.post(f"/api/review/cases/{case_id}/reject", json=bad)
        assert (r.status_code, r.json()["code"]) == (422, "REJECT_REASON_REQUIRED")
    assert reviewer.post(f"/api/review/cases/{case_id}/reject", json={"reason": " 处理步骤里有客户名称 "}).status_code == 204
    st = client.get("/api/sync/cases/status", params={"ids": case_id}, headers=H).json()
    assert st == [{"caseId": case_id, "syncStatus": "Rejected", "rejectReason": "处理步骤里有客户名称"}]
    assert kb.docs == {}
    assert reviewer.post(f"/api/review/cases/{uuid.uuid4()}/reject", json={"reason": "x"}).json()["code"] == "CASE_NOT_FOUND"

    # 公司改了再交一次：内容盖掉，回到待审，原来的结论清掉
    assert client.post("/api/sync/cases", json=submitted(case_id, steps="1. 泄压\n2. 更换轴承"), headers=H).status_code == 204
    row = case_row(case_id)
    assert row.sync_status == "Pending" and row.reject_reason is None and row.reviewed_by is None
    assert row.steps == "1. 泄压\n2. 更换轴承"


def test_resubmit_after_approval_replaces_shared_copy(as_hq, client, token, reviewer, kb):
    s = submitted()
    case_id = s["caseId"]
    client.post("/api/sync/cases", json=s, headers=H)
    assert reviewer.post(f"/api/review/cases/{case_id}/approve", json={}).status_code == 204
    first_doc = case_row(case_id).shared_kb_doc_id
    client.post("/api/sync/cases", json=submitted(case_id, result="更换减速机"), headers=H)
    assert first_doc in kb.docs                           # 新的还没通过：共享库里还是原来通过的那份
    assert reviewer.post(f"/api/review/cases/{case_id}/approve", json={}).status_code == 204
    row = case_row(case_id)
    assert row.shared_kb_doc_id != first_doc and first_doc not in kb.docs and len(kb.docs) == 1
    assert "更换减速机" in kb.docs[row.shared_kb_doc_id].data.decode()


def test_company_withdraws_pending_case(as_hq, client, token, reviewer, kb, audit_rows):
    s = submitted()
    case_id = s["caseId"]
    client.post("/api/sync/cases", json=s, headers=H)
    assert client.post(f"/api/sync/cases/{case_id}/withdraw", headers=H).status_code == 204
    assert case_row(case_id) is None and reviewer.get("/api/review/cases").json() == []
    assert audit_rows("case.withdraw")[0].username == "sync-node(南京公司)"
    # 总部已经没有这条了：再撤一次也算成功
    assert client.post(f"/api/sync/cases/{case_id}/withdraw", headers=H).status_code == 204

    # 通过以后改了再交、又撤回：总部这份删掉，共享库里那份一起拿掉
    client.post("/api/sync/cases", json=s, headers=H)
    reviewer.post(f"/api/review/cases/{case_id}/approve", json={})
    assert len(kb.docs) == 1
    client.post("/api/sync/cases", json=s, headers=H)
    assert client.post(f"/api/sync/cases/{case_id}/withdraw", headers=H).status_code == 204
    assert case_row(case_id) is None and kb.docs == {}


def test_two_companies_with_same_case_number(as_hq, client, token):
    assert client.post("/api/sync/cases", json=submitted(), headers=H).status_code == 204
    r = client.post("/api/sync/cases", json=submitted(sourceCompany="苏州公司"), headers=H)
    assert (r.status_code, r.json()["code"]) == (422, "CASE_NO_CONFLICT")


def test_similar_shared_cases(as_hq, client, token, reviewer):
    def put(no: str, model: str, alarm: str | None, approve: bool) -> str:
        s = submitted(caseNo=no, deviceModel=model, alarmCode=alarm)
        assert client.post("/api/sync/cases", json=s, headers=H).status_code == 204
        if approve:
            assert reviewer.post(f"/api/review/cases/{s['caseId']}/approve", json={}).status_code == 204
        return s["caseId"]

    other_alarm = put("A-1", "CJF-5L", "E-20", True)
    same_alarm = put("A-2", "CJF-5L", "E-17", True)
    put("A-3", "GSH-2L", "E-17", True)            # 型号不一样
    put("A-4", "CJF-5L", "E-17", False)           # 还没通过
    target = put("A-5", "CJF-5L", "E-17", False)
    rows = reviewer.get(f"/api/review/cases/{target}/similar").json()
    assert [r["id"] for r in rows] == [same_alarm, other_alarm]      # 报警代码一样的排前面
    assert reviewer.get(f"/api/review/cases/{uuid.uuid4()}/similar").json()["code"] == "CASE_NOT_FOUND"


# ── 只有一套（这一套就是总部，没填另外的总部地址）────────

def test_single_node_submit_review_in_place(as_hq, auth_client, reviewer, kb):
    after = auth_client(role="aftersales")
    case_id = new_case(after)
    local_doc = case_row(case_id).kb_doc_id
    assert after.post(f"/api/cases/{case_id}/submit", json={}).status_code == 204      # 不走网络，直接进审核台
    assert [p["id"] for p in reviewer.get("/api/review/cases").json()] == [case_id]
    assert reviewer.get("/api/review/cases").json()[0]["sourceCompany"] is None

    # 撤回：标回来，行还在
    assert after.post(f"/api/cases/{case_id}/withdraw").status_code == 204
    assert case_row(case_id).sync_status == "Local" and reviewer.get("/api/review/cases").json() == []

    assert after.post(f"/api/cases/{case_id}/submit", json={}).status_code == 204
    assert reviewer.post(f"/api/review/cases/{case_id}/approve", json={"edited": body(result="审核时改过")}).status_code == 204
    row = case_row(case_id)
    assert row.sync_status == "Shared" and row.source_company is None and row.created_by_id == after.user.id
    # 本公司的案例库和集团共享案例库里各有一份；审核的人改过，本公司那份也跟着换了
    assert row.kb_doc_id != local_doc and local_doc not in kb.docs
    assert "审核时改过" in kb.docs[row.kb_doc_id].data.decode()
    shared = kb.docs[row.shared_kb_doc_id].data.decode()
    assert shared.endswith(f"来源公司：上海霍桐　录入时间：{to_beijing(row.created_at):%Y-%m-%d}")
    assert len(kb.docs) == 2
    d = after.get(f"/api/cases/{case_id}").json()
    assert d["syncStatus"] == "Shared" and d["result"] == "审核时改过"
    assert after.post(f"/api/cases/{case_id}/withdraw").json()["code"] == "CASE_NOT_PENDING"

    # 驳回的原因提交人直接看得到
    second = new_case(after)
    after.post(f"/api/cases/{second}/submit", json={})
    reviewer.post(f"/api/review/cases/{second}/reject", json={"reason": "原因判断太笼统"})
    d = after.get(f"/api/cases/{second}").json()
    assert (d["syncStatus"], d["rejectReason"]) == ("Rejected", "原因判断太笼统")


def test_channel_never_deletes_or_overwrites_a_locally_entered_case(as_hq, auth_client, client, token):
    """总部地址填成了自己时，「收到」「撤回」碰到的是这一套自己人录的那一行：不盖内容、不删。"""
    after = auth_client(role="aftersales")
    case_id = new_case(after)
    assert client.post("/api/sync/cases", json=submitted(case_id, phenomenon="别处发来的内容"), headers=H).status_code == 204
    row = case_row(case_id)
    assert row.sync_status == "Pending" and row.phenomenon == "搅拌电机过载停机" and row.source_company is None
    assert client.post(f"/api/sync/cases/{case_id}/withdraw", headers=H).status_code == 204
    row = case_row(case_id)
    assert row is not None and row.sync_status == "Local"


def test_shared_copy_retried_when_knowledge_base_was_down(as_hq, client, token, reviewer, kb, monkeypatch):
    from app.modules.cases import router as cases_router

    s = submitted()
    client.post("/api/sync/cases", json=s, headers=H)
    real = kb.upload_document
    monkeypatch.setattr(kb, "upload_document", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("知识库没开")))
    assert reviewer.post(f"/api/review/cases/{s['caseId']}/approve", json={}).status_code == 204    # 审核结论照样记下
    row = case_row(s["caseId"])
    assert row.sync_status == "Shared" and row.shared_kb_dirty and row.shared_kb_doc_id is None
    monkeypatch.setattr(kb, "upload_document", real)
    assert cases_router.sync_once()["kbFixed"] == 1
    row = case_row(s["caseId"])
    assert not row.shared_kb_dirty and row.shared_kb_doc_id in kb.docs and row.kb_doc_id is None


def test_received_cases_stay_out_of_the_case_list_until_approved(as_hq, client, token, reviewer, auth_client):
    """总部收来的待审件、驳回件只在审核台上看得到；通过以后才出现在总部员工的案例清单里（带来源公司）。"""
    staff = auth_client(role="aftersales")
    a, b = submitted(caseNo="NJ-1"), submitted(caseNo="NJ-2")
    for s in (a, b):
        assert client.post("/api/sync/cases", json=s, headers=H).status_code == 204
    assert staff.post("/api/cases/search", json={}).json() == []
    assert staff.get(f"/api/cases/{a['caseId']}").status_code == 404
    assert staff.put(f"/api/cases/{a['caseId']}", json=body()).json()["code"] == "CASE_NOT_FOUND"
    assert staff.post(f"/api/cases/{a['caseId']}/submit", json={}).json()["code"] == "CASE_NOT_FOUND"

    reviewer.post(f"/api/review/cases/{a['caseId']}/approve", json={})
    reviewer.post(f"/api/review/cases/{b['caseId']}/reject", json={"reason": "太笼统"})
    rows = staff.post("/api/cases/search", json={}).json()
    assert [(r["caseNo"], r["syncStatus"], r["sourceCompany"]) for r in rows] == [("NJ-1", "Shared", "南京公司")]
    own = new_case(staff)
    groups = staff.post("/api/cases/search-grouped", json={}).json()
    assert [(g["deviceModel"], g["count"], g["ownCount"], g["sharedCount"]) for g in groups] == [("CJF-5L", 2, 1, 1)]
    assert staff.get(f"/api/cases/{a['caseId']}").json()["sourceCompany"] == "南京公司" and own
