"""故障案例的接口：录入、修改、查、权限、放进知识库、提交总部前的检测。"""
from __future__ import annotations

import uuid

import httpx
import pytest

from app.core import db as core_db
from app.core.beijing import beijing_now
from app.modules.cases import kbpush, service
from tests.cases.conftest import body, case_row, new_case


def test_create_numbers_cases_and_returns_detail(auth_client, audit_rows):
    c = auth_client(role="aftersales")
    first = new_case(c)
    second = new_case(c, deviceModel="  GSH-2L ", alarmCode=" ")
    year = beijing_now().year
    d1 = c.get(f"/api/cases/{first}").json()
    d2 = c.get(f"/api/cases/{second}").json()
    assert d1["caseNo"] == f"FC-{year}-0001"
    assert d2["caseNo"] == f"FC-{year}-0002"
    assert d2["deviceModel"] == "GSH-2L" and d2["alarmCode"] is None       # 去掉两头空格；空的报警代码存成没有
    assert d1["syncStatus"] == "Local" and d1["extra"] == {} and d1["rejectReason"] is None
    assert d1["createdById"] == str(c.user.id) and d1["sourceCompany"] is None
    assert set(d1) == {"id", "caseNo", "deviceModel", "alarmCode", "phenomenon", "causeAnalysis", "steps", "spareParts",
                       "result", "extra", "syncStatus", "rejectReason", "sourceCompany", "createdById", "createdAt",
                       "updatedAt", "chunkId"}
    assert [a.detail["caseNo"] for a in audit_rows("case.create")] == [d1["caseNo"], d2["caseNo"]]


def test_case_number_prefix_comes_from_config(auth_client, set_config):
    set_config("case.no_prefix", "SH")
    c = auth_client(role="aftersales")
    assert c.get(f"/api/cases/{new_case(c)}").json()["caseNo"].startswith("SH-")


@pytest.mark.parametrize("field,name", [("deviceModel", "设备型号"), ("phenomenon", "故障现象"), ("causeAnalysis", "原因判断"),
                                        ("steps", "处理步骤"), ("result", "处理结果")])
def test_required_fields(auth_client, field, name):
    c = auth_client(role="aftersales")
    for bad in ("  ", None):
        r = c.post("/api/cases", json=body(**{field: bad}))
        assert r.status_code == 422
        assert r.json() == {"code": "CASE_FIELD_REQUIRED", "message": f"{name}必填（FR-8.1）"}


def test_permissions(auth_client):
    presales = auth_client(role="presales")          # 能查不能录
    aftersales = auth_client(role="aftersales")
    customer = auth_client(role="customer", kind="Customer")
    case_id = new_case(aftersales)
    assert presales.post("/api/cases", json=body()).status_code == 403
    assert presales.put(f"/api/cases/{case_id}", json=body()).status_code == 403
    assert presales.post(f"/api/cases/{case_id}/submit", json={"acknowledged": True}).status_code == 403
    assert presales.post(f"/api/cases/{case_id}/check-sensitive").status_code == 403
    assert presales.get(f"/api/cases/{case_id}").status_code == 200
    assert presales.post("/api/cases/search", json={}).status_code == 200
    assert customer.get(f"/api/cases/{case_id}").status_code == 403
    assert customer.post("/api/cases/search", json={}).status_code == 403
    assert customer.post("/api/cases/search-grouped", json={}).status_code == 403


def test_other_company_cannot_see_or_edit(auth_client, make_user, login_as):
    from app.modules.accounts.models import Company

    mine = auth_client(role="aftersales")
    case_id = new_case(mine)
    with core_db.session_scope() as s:
        other = Company(id=uuid.uuid4(), code="OT", name="另一家公司")
        s.add(other)
        other_id = other.id
    make_user("other_after", role="aftersales", company_id=other_id)
    theirs = login_as("other_after")
    assert theirs.get(f"/api/cases/{case_id}").status_code == 404
    assert theirs.get(f"/api/cases/{case_id}").json()["code"] == "CASE_NOT_FOUND"
    assert theirs.post("/api/cases/search", json={}).json() == []
    r = theirs.put(f"/api/cases/{case_id}", json=body(result="改了"))
    assert (r.status_code, r.json()["code"]) == (422, "CASE_NOT_FOUND")
    assert theirs.post(f"/api/cases/{case_id}/check-sensitive").json()["code"] == "CASE_NOT_FOUND"
    assert mine.get(f"/api/cases/{case_id}").json()["result"] == "已解决"


def test_update(auth_client, audit_rows):
    c = auth_client(role="aftersales")
    case_id = new_case(c, extra={"现场温度": "-10℃"})
    assert c.get(f"/api/cases/{case_id}").json()["extra"] == {"现场温度": "-10℃"}
    r = c.put(f"/api/cases/{case_id}", json=body(result=" 更换轴承后恢复 ", alarmCode=""))
    assert r.status_code == 204 and r.content == b""
    d = c.get(f"/api/cases/{case_id}").json()
    assert d["result"] == "更换轴承后恢复" and d["alarmCode"] is None and d["extra"] == {}
    assert d["updatedAt"] >= d["createdAt"]
    assert len(audit_rows("case.update")) == 1
    assert c.put(f"/api/cases/{uuid.uuid4()}", json=body()).json()["code"] == "CASE_NOT_FOUND"
    assert c.put(f"/api/cases/{case_id}", json=body(steps="")).json()["code"] == "CASE_FIELD_REQUIRED"


def test_search_filters_and_order(auth_client):
    c = auth_client(role="aftersales")
    a = new_case(c, deviceModel="CJF-5L", alarmCode="E-17", phenomenon="搅拌电机过载停机", causeAnalysis="卡滞")
    b = new_case(c, deviceModel="CJF-10L", alarmCode="E-20", phenomenon="釜内超温", causeAnalysis="搅拌电机过载导致散热不足")
    d = new_case(c, deviceModel="GSH-2L", alarmCode="E-17", phenomenon="压力表无读数", causeAnalysis="引压管堵塞")

    def ids(**req):
        r = c.post("/api/cases/search", json=req)
        assert r.status_code == 200, r.text
        return [x["id"] for x in r.json()]

    assert ids() == [d, b, a]                                   # 不带条件：新的在前
    assert set(ids(deviceModel="CJF")) == {a, b}                # 型号是「包含」
    assert set(ids(alarmCode="E-17")) == {a, d}                 # 报警代码要一模一样
    assert ids(alarmCode="E-1") == []
    assert ids(keyword="搅拌电机过载") == [a, b]                # 现象里就有的排前面（哪怕它旧）
    assert ids(keyword="引压管") == [d]
    assert ids(syncStatus="Pending") == []
    assert set(ids(syncStatus="Local")) == {a, b, d}
    assert len(ids(limit=2)) == 2 and len(ids(limit=0)) == 1
    assert c.post("/api/cases/search", json={"syncStatus": "Nope"}).status_code == 422
    row = c.post("/api/cases/search", json={"keyword": "引压管"}).json()[0]
    assert set(row) == {"id", "caseNo", "deviceModel", "alarmCode", "phenomenon", "result", "syncStatus", "sourceCompany",
                        "createdAt", "updatedAt"}


def test_search_keyword_is_literal_not_a_pattern(auth_client):
    c = auth_client(role="aftersales")
    new_case(c, phenomenon="转速掉到 50% 以下")
    new_case(c, phenomenon="转速正常")
    assert len(c.post("/api/cases/search", json={"keyword": "%"}).json()) == 1
    assert len(c.post("/api/cases/search", json={"keyword": "_"}).json()) == 0


def test_search_grouped(auth_client):
    c = auth_client(role="aftersales")
    for i in range(4):
        new_case(c, deviceModel="CJF-5L", phenomenon=f"现象{i}")
    new_case(c, deviceModel="GSH-2L")
    groups = c.post("/api/cases/search-grouped", json={}).json()
    assert [(g["deviceModel"], g["count"], g["ownCount"], g["sharedCount"], len(g["top"])) for g in groups] == [
        ("CJF-5L", 4, 4, 0, 3), ("GSH-2L", 1, 1, 0, 1)]
    assert [r["phenomenon"] for r in groups[0]["top"]] == ["现象3", "现象2", "现象1"]


# ── 放进知识库 ───────────────────────────────────────────

def test_case_goes_into_its_own_dataset_and_follows_edits(auth_client, kb):
    c = auth_client(role="aftersales")
    case_id = new_case(c)
    row = case_row(case_id)
    key = kbpush.local_key(c.user.company_id)
    assert row.kb_doc_id and not row.kb_dirty
    assert kb.datasets[row.kb_dataset_id]["key"] == key
    assert kb.datasets[row.kb_dataset_id]["name"].startswith("故障案例（")
    doc = kb.docs[row.kb_doc_id]
    assert doc.filename == f"故障案例-{row.case_no}-CJF-5L.txt"
    assert doc.meta["case_id"] == case_id and doc.meta["kind"] == "fault_case" and doc.meta["scope"] == "local"
    assert doc.data.decode() == kbpush.text_of(row)
    assert [x.doc_id for x in kb.retrieve("磁力耦合卡滞", [row.kb_dataset_id])] == [row.kb_doc_id]

    # 改了案例：知识库里换成新的那份，旧的拿掉
    assert c.put(f"/api/cases/{case_id}", json=body(causeAnalysis="减速机缺油")).status_code == 204
    after = case_row(case_id)
    assert after.kb_doc_id != row.kb_doc_id
    assert row.kb_doc_id not in kb.docs and len(kb.docs) == 1
    assert kb.retrieve("磁力耦合卡滞", [after.kb_dataset_id]) == []
    assert [x.doc_id for x in kb.retrieve("减速机缺油", [after.kb_dataset_id])] == [after.kb_doc_id]


def test_knowledge_base_down_does_not_block_and_is_retried(auth_client, kb, monkeypatch):
    from app.modules.cases import router as cases_router

    c = auth_client(role="aftersales")
    real_upload = kb.upload_document
    monkeypatch.setattr(kb, "upload_document", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("知识库没开")))
    case_id = new_case(c)                       # 知识库连不上，案例照样存上
    row = case_row(case_id)
    assert row.kb_doc_id is None and row.kb_dirty
    assert c.get(f"/api/cases/{case_id}").status_code == 200
    assert cases_router.sync_once()["kbFixed"] == 0 and case_row(case_id).kb_dirty

    monkeypatch.setattr(kb, "upload_document", real_upload)
    assert cases_router.sync_once()["kbFixed"] == 1
    row = case_row(case_id)
    assert row.kb_doc_id in kb.docs and not row.kb_dirty
    assert cases_router.sync_once() == {"kbFixed": 0, "statusPulled": 0}


# ── 提交总部前的检测 ─────────────────────────────────────

def test_check_sensitive_and_submit_needs_acknowledgement(auth_client, set_config):
    set_config("assistant.redact_names", "华东理工")
    c = auth_client(role="aftersales")
    case_id = new_case(c, phenomenon="华东理工现场搅拌电机过载", steps="联系张工 13812345678，参考 P-2025-0186",
                       extra={"邮箱": "z@ht.com"})
    hits = c.post(f"/api/cases/{case_id}/check-sensitive").json()
    assert {"field": "故障现象", "kind": "客户名称", "match": "华东理工"} in hits
    assert {"field": "处理步骤", "kind": "电话", "match": "13812345678"} in hits
    assert {"field": "处理步骤", "kind": "项目编号", "match": "P-2025-0186"} in hits
    assert {"field": "扩展字段", "kind": "邮箱", "match": "z@ht.com"} in hits

    r = c.post(f"/api/cases/{case_id}/submit", json={"acknowledged": False})
    assert r.status_code == 422 and r.json()["code"] == "SENSITIVE_HITS"
    assert "故障现象·客户名称「华东理工」" in r.json()["message"]
    assert case_row(case_id).sync_status == "Local"

    # 确认过了，但这一套不是总部、也没填总部地址
    r = c.post(f"/api/cases/{case_id}/submit", json={"acknowledged": True})
    assert (r.status_code, r.json()["code"]) == (422, "SYNC_NOT_CONFIGURED")
    clean = new_case(c)
    assert c.post(f"/api/cases/{clean}/check-sensitive").json() == []
    assert c.post(f"/api/cases/{clean}/submit", json={"acknowledged": False}).json()["code"] == "SYNC_NOT_CONFIGURED"
    assert c.post(f"/api/cases/{clean}/withdraw").json()["code"] == "CASE_NOT_PENDING"


# ── 两套系统：公司这一套去调总部 ─────────────────────────

class FakeHq:
    """假的总部：记下公司这一套发来的请求，按设定好的回。"""

    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.submit_status = 204
        self.withdraw_status = 204
        self.statuses: list[dict] = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("连不上", request=request)
        self.calls.append(request)
        path = request.url.path
        if path == "/api/sync/cases":
            return httpx.Response(self.submit_status)
        if path.endswith("/withdraw"):
            return httpx.Response(self.withdraw_status, json={"code": "REVIEW_ALREADY_DECIDED", "message": "x"})
        if path == "/api/sync/cases/status":
            return httpx.Response(200, json=self.statuses)
        return httpx.Response(404)


@pytest.fixture()
def hq(monkeypatch, set_config):
    fake = FakeHq()
    monkeypatch.setattr(service, "http_transport", httpx.MockTransport(fake))
    set_config("sync.hq_url", "http://hq.internal:8080/")
    set_config("sync.token", "company-node-token-0001")
    return fake


def test_submit_sends_case_to_headquarters(auth_client, hq, audit_rows):
    import json

    c = auth_client(role="aftersales")
    case_id = new_case(c, extra={"现场温度": "-10℃"})
    assert c.post(f"/api/cases/{case_id}/submit", json={"acknowledged": False}).status_code == 204
    req = hq.calls[-1]
    assert str(req.url) == "http://hq.internal:8080/api/sync/cases"
    assert req.headers["X-Sync-Token"] == "company-node-token-0001"
    sent = json.loads(req.content)
    row = case_row(case_id)
    assert sent["caseId"] == case_id and sent["caseNo"] == row.case_no
    assert sent["sourceCompany"] == "上海霍桐" and sent["submitterName"] == c.user.username
    assert json.loads(sent["extra"]) == {"现场温度": "-10℃"}
    assert set(sent) == {"caseId", "caseNo", "sourceCompany", "submitterName", "deviceModel", "alarmCode", "phenomenon",
                         "causeAnalysis", "steps", "spareParts", "result", "extra", "createdAt"}
    assert row.sync_status == "Pending" and row.submitted_at is not None
    assert audit_rows("case.submit")[0].detail == {"caseNo": row.case_no, "sensitiveHits": 0, "acknowledged": False}
    # 已经在待审，不能再交
    assert c.post(f"/api/cases/{case_id}/submit", json={}).json()["code"] == "CASE_ALREADY_SUBMITTED"


def test_submit_when_headquarters_refuses_or_is_down(auth_client, hq):
    c = auth_client(role="aftersales")
    case_id = new_case(c)
    hq.submit_status = 403
    r = c.post(f"/api/cases/{case_id}/submit", json={})
    assert (r.status_code, r.json()["code"]) == (422, "SUBMIT_HQ_REFUSED")
    assert "HTTP 403" in r.json()["message"]
    hq.down = True
    r = c.post(f"/api/cases/{case_id}/submit", json={})
    assert r.json()["code"] == "SUBMIT_HQ_UNREACHABLE" and "仍在本地生效" in r.json()["message"]
    assert case_row(case_id).sync_status == "Local"


def test_withdraw_asks_headquarters_first(auth_client, hq, audit_rows):
    c = auth_client(role="aftersales")
    case_id = new_case(c)
    assert c.post(f"/api/cases/{case_id}/submit", json={}).status_code == 204

    hq.down = True
    assert c.post(f"/api/cases/{case_id}/withdraw").json()["code"] == "WITHDRAW_HQ_UNREACHABLE"
    hq.down = False
    hq.withdraw_status = 500
    assert c.post(f"/api/cases/{case_id}/withdraw").json()["code"] == "WITHDRAW_HQ_REFUSED"
    hq.withdraw_status = 422                    # 总部已经有结论了
    assert c.post(f"/api/cases/{case_id}/withdraw").json()["code"] == "REVIEW_ALREADY_DECIDED"
    assert case_row(case_id).sync_status == "Pending"        # 总部没撤成，本地不动

    hq.withdraw_status = 204
    assert c.post(f"/api/cases/{case_id}/withdraw").status_code == 204
    assert hq.calls[-1].url.path == f"/api/sync/cases/{case_id}/withdraw"
    assert hq.calls[-1].headers["X-Sync-Token"] == "company-node-token-0001"
    row = case_row(case_id)
    assert row.sync_status == "Local" and row.submitted_at is None
    assert len(audit_rows("case.withdraw")) == 1


def test_review_result_is_pulled_back(auth_client, hq):
    from app.modules.cases import router as cases_router

    c = auth_client(role="aftersales")
    approved, rejected, waiting = new_case(c), new_case(c), new_case(c)
    for x in (approved, rejected, waiting):
        assert c.post(f"/api/cases/{x}/submit", json={}).status_code == 204
    hq.statuses = [
        {"caseId": approved, "syncStatus": "Shared", "rejectReason": None},
        {"caseId": rejected, "syncStatus": "Rejected", "rejectReason": "处理步骤里有客户名称"},
        {"caseId": waiting, "syncStatus": "Pending", "rejectReason": None},
        {"caseId": str(uuid.uuid4()), "syncStatus": "Shared", "rejectReason": None},     # 不是这边的
        {"caseId": waiting, "syncStatus": "乱写的"},
    ]
    assert cases_router.sync_once()["statusPulled"] == 2
    asked = hq.calls[-1]
    assert asked.url.path == "/api/sync/cases/status"
    assert set(asked.url.params["ids"].split(",")) == {approved, rejected, waiting}
    assert case_row(approved).sync_status == "Shared"
    d = c.get(f"/api/cases/{rejected}").json()
    assert d["syncStatus"] == "Rejected" and d["rejectReason"] == "处理步骤里有客户名称"
    assert case_row(waiting).sync_status == "Pending"
    # 被驳回的改了可以再交；已经进了共享库的不能直接再交
    assert c.post(f"/api/cases/{rejected}/submit", json={}).status_code == 204
    assert case_row(rejected).reject_reason is None
    assert c.post(f"/api/cases/{approved}/submit", json={}).json()["code"] == "CASE_ALREADY_SHARED"

    hq.down = True
    assert cases_router.sync_once()["statusPulled"] == 0        # 连不上总部：下回再问，不报错


def test_check_sensitive_also_scans_customer_short_names(auth_client):
    """客户名单里的简称（别名）也要查，停用的客户也算：老系统全称、简称都扫。"""
    from app.modules.vocab.models import VocabTerm

    with core_db.session_scope() as s:
        s.add(VocabTerm(vocab_key="customer_name", value="中国石化扬子石油化工有限公司", aliases="扬子石化、扬子", sort_order=1))
        s.add(VocabTerm(vocab_key="customer_name", value="某某停用客户有限公司", aliases="停用简称, 另一简称", is_active=False,
                        sort_order=2))
        s.add(VocabTerm(vocab_key="device_type", value="发酵罐", aliases="不是客户", sort_order=1))
    c = auth_client(role="aftersales")
    case_id = new_case(c, phenomenon="扬子石化现场搅拌电机过载", cause_analysis="x", steps="停用简称那边也有过；另一简称同样；不是客户")
    hits = c.post(f"/api/cases/{case_id}/check-sensitive").json()
    assert {"field": "故障现象", "kind": "客户名称", "match": "扬子石化"} in hits
    assert {"field": "故障现象", "kind": "客户名称", "match": "扬子"} in hits
    assert {"field": "处理步骤", "kind": "客户名称", "match": "停用简称"} in hits
    assert {"field": "处理步骤", "kind": "客户名称", "match": "另一简称"} in hits
    assert not any(h["match"] == "不是客户" for h in hits)

    r = c.post(f"/api/cases/{case_id}/submit", json={"acknowledged": False})
    assert r.status_code == 422 and r.json()["code"] == "SENSITIVE_HITS"
    assert "扬子石化" in r.json()["message"]


def test_year_and_dates_in_texts_are_beijing(auth_client, monkeypatch):
    """北京时间元旦零点多录的案例：编号用新的一年，正文里的录入时间也是新的一天。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.core import beijing

    utc = datetime(2026, 12, 31, 16, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "beijing_now", lambda: beijing.to_beijing(utc))
    c = auth_client(role="aftersales")
    assert c.get(f"/api/cases/{new_case(c)}").json()["caseNo"].startswith("FC-2027-")
    monkeypatch.setattr(kbpush, "text_of", lambda case: "正文")
    assert kbpush.shared_text_of(SimpleNamespace(created_at=utc), "甲公司").endswith("录入时间：2027-01-01")
