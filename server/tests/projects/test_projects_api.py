"""项目台账：谁能看整张、金额按密级裁剪、登记和修改、挂文件、客户账号的数据范围、给工具用的入口。"""
from __future__ import annotations

import uuid

import pytest

from app.core.errors import ApiError


@pytest.fixture()
def keeper(auth_client):
    """维护台账的人：有 meta.manage，是内部员工（能打开内部资料），能看机密。"""
    return auth_client(permissions=["meta.manage", "qa.internal"], classifications=["Confidential", "Internal", "Public"])


def me_of(db, user):
    from app.core.deps import build_current_user
    return build_current_user(db, user.id, check_session=False)


def body(no="P-2026-001", **over):
    b = {"projectNo": no, "customerName": "东海大学", "year": 2026, "deviceType": "反应釜", "deviceModel": "HT-50L",
         "specParams": "50L · 16MPa · C276 · 上海", "contractAmount": 1280000.5, "deliveryStatus": "InProgress",
         "ownerId": None, "docPath": None}
    b.update(over)
    return b


@pytest.fixture()
def ledger(keeper):
    for b in (body(), body("P-2025-007", customerName="青山化工有限公司", year=2025, deviceType="光化学反应仪",
                            deviceModel="PR-8", specParams="8 通道 · 苏州", contractAmount=300000, deliveryStatus="Delivered"),
              body("P-2024-003", customerName="东海大学", year=2024, deviceType="旋转蒸发仪", deviceModel=None,
                   specParams=None, contractAmount=None, deliveryStatus=None)):
        assert keeper.post("/api/projects", json=b).status_code == 204
    return keeper


# ── 登记和修改 ───────────────────────────────────────────

def test_create_validates_and_audits(keeper, auth_client, audit_rows, db):
    from app.modules.projects.models import Project

    assert auth_client(role="presales").post("/api/projects", json=body()).status_code == 403
    assert keeper.post("/api/projects", json=body(" P-2026-001 ", customerName=" 东海大学 ", ownerId=str(keeper.user.id))).status_code == 204
    p = db.get(Project, "P-2026-001")
    assert p.customer_name == "东海大学" and p.company_id == keeper.user.company_id and float(p.contract_amount) == 1280000.5
    dup = keeper.post("/api/projects", json=body())
    assert dup.status_code == 422 and dup.json() == {"code": "PROJECT_EXISTS", "message": "项目编号 P-2026-001 已存在"}
    bad = lambda **o: keeper.post("/api/projects", json=body("P-X", **o)).json()["code"]  # noqa: E731
    assert keeper.post("/api/projects", json=body("  ")).json()["code"] == "PROJECT_NO_REQUIRED"
    assert keeper.post("/api/projects", json=body("X" * 65)).json()["code"] == "PROJECT_NO_TOO_LONG"
    assert bad(customerName=" ") == "CUSTOMER_REQUIRED"
    assert bad(year=1989) == "YEAR_INVALID" and bad(year=2101) == "YEAR_INVALID" and bad(year=None) == "YEAR_INVALID"
    r = keeper.post("/api/projects", json=body("P-X", deviceType="离心机"))
    assert r.json() == {"code": "DEVICE_TYPE_INVALID", "message": "设备类型「离心机」不在受控词表中"}
    assert bad(deliveryStatus="做完了") == "DELIVERY_STATUS_INVALID"
    assert bad(contractAmount=-1) == "AMOUNT_INVALID"
    assert [a.target_id for a in audit_rows("project.create")] == ["P-2026-001"]
    # 停用的设备类型不能再用
    term = next(t for t in keeper.get("/api/vocab/device_type").json() if t["value"] == "反应釜")
    keeper.delete(f"/api/vocab/items/{term['id']}")
    assert bad() == "DEVICE_TYPE_INVALID"


def test_update(ledger, audit_rows):
    r = ledger.put("/api/projects/P-2026-001", json=body(customerName="东海大学化工学院", deliveryStatus="已交付", contractAmount=None))
    assert r.status_code == 204
    row = ledger.get("/api/projects/P-2026-001").json()["row"]
    assert row["customerName"] == "东海大学化工学院" and row["deliveryStatus"] == "Delivered" and row["contractAmount"] is None
    assert ledger.put("/api/projects/P-0000", json=body("P-0000")).json() == {"code": "PROJECT_NOT_FOUND", "message": "项目不存在"}
    assert ledger.put("/api/projects/P-2026-001", json=body(year=1)).json()["code"] == "YEAR_INVALID"
    assert [a.target_id for a in audit_rows("project.update")] == ["P-2026-001"]


def test_project_numbers_with_slashes_work(keeper):
    assert keeper.post("/api/projects", json=body("HT/2026/001")).status_code == 204
    assert keeper.get("/api/projects/HT%2F2026%2F001").json()["row"]["projectNo"] == "HT/2026/001"
    assert keeper.put("/api/projects/HT%2F2026%2F001", json=body("HT/2026/001", year=2025)).status_code == 204
    assert keeper.get("/api/projects/HT/2026/001").json()["row"]["year"] == 2025


# ── 查 ───────────────────────────────────────────────────

def test_whole_ledger_is_for_back_office_only(ledger, auth_client):
    r = auth_client(role="presales").post("/api/projects/search", json={"limit": 500})
    assert r.status_code == 403
    assert r.json()["message"] == "整张项目台账只在管理后台里看；要查某个客户、某类设备做过的项目，在对话里问。"
    assert auth_client(permissions=["corpus.manage"]).post("/api/projects/search", json={}).status_code == 403   # 光能管资料还不够
    assert auth_client(permissions=["corpus.manage", "project.search"]).post("/api/projects/search", json={}).status_code == 200
    res = ledger.post("/api/projects/search", json={"limit": 500}).json()
    assert [r["projectNo"] for r in res["rows"]] == ["P-2026-001", "P-2025-007", "P-2024-003"]     # 年份新的在前
    assert res["amountVisible"] is True and res["amountFilterIgnored"] is False
    first = res["rows"][0]
    assert set(first) == {"projectNo", "customerName", "year", "deviceType", "deviceModel", "specParams", "contractAmount",
                          "deliveryStatus", "ownerId", "ownerName", "updatedAt"}
    assert first["contractAmount"] == 1280000.5 and res["rows"][1]["contractAmount"] == 300000


def test_filters(ledger, audit_rows):
    nos = lambda **f: [r["projectNo"] for r in ledger.post("/api/projects/search", json=f).json()["rows"]]  # noqa: E731
    assert nos(customerName="东海") == ["P-2026-001", "P-2024-003"]
    assert nos(yearFrom=2025) == ["P-2026-001", "P-2025-007"] and nos(yearTo=2024) == ["P-2024-003"]
    assert nos(deviceType="反应") == ["P-2026-001", "P-2025-007"]                  # 「反应」能查到「光化学反应仪」
    assert nos(deliveryStatus="Delivered") == ["P-2025-007"] and nos(deliveryStatus="进行中") == ["P-2026-001"]
    assert nos(keyword="PR-8") == ["P-2025-007"] and nos(keyword="2024") == ["P-2024-003"] and nos(keyword="C276") == ["P-2026-001"]
    assert nos(locationHint="苏州") == ["P-2025-007"]
    assert nos(amountMin=500000) == ["P-2026-001"] and nos(amountMax=500000) == ["P-2025-007"]
    assert nos(projectNos=["p-2024-003", "P-2024-003", " P-2025-007 ", "没有的"]) == ["P-2025-007", "P-2024-003"]
    assert nos(projectNos=[]) == []
    assert nos(projectNos=["P-2026-001"], locationHint="苏州") == ["P-2026-001"]    # 有资料确认的编号时不再按地点筛
    assert nos(keyword="100%") == [] and nos(limit=1) == ["P-2026-001"] and nos(limit=0) == ["P-2026-001"]
    assert ledger.post("/api/projects/search", json={"deliveryStatus": "乱写"}).json()["code"] == "DELIVERY_STATUS_INVALID"
    log = audit_rows("project.search")[0]
    assert log.detail["CustomerName"] == "东海" and log.detail["rows"] == 2 and log.detail["amountVisible"] is True


def test_amount_is_cut_for_people_without_confidential(ledger, auth_client):
    plain = auth_client(permissions=["meta.manage"], classifications=["Internal", "Public"])
    res = plain.post("/api/projects/search", json={"amountMin": 500000}).json()
    assert res["amountVisible"] is False and res["amountFilterIgnored"] is True
    assert len(res["rows"]) == 3 and all(r["contractAmount"] is None for r in res["rows"])   # 金额条件没参与筛选
    assert plain.get("/api/projects/P-2026-001").json()["row"]["contractAmount"] is None


def test_detail_and_permissions(ledger, auth_client, audit_rows):
    after = auth_client(role="aftersales")                      # 有 project.search，没有机密密级
    d = after.get("/api/projects/P-2026-001")
    assert d.status_code == 200 and d.json()["documents"] == []
    assert d.json()["row"]["customerName"] == "东海大学" and d.json()["row"]["contractAmount"] is None
    assert auth_client(role="presales").get("/api/projects/P-2026-001").json()["row"]["contractAmount"] == 1280000.5
    missing = after.get("/api/projects/P-0000")
    assert missing.status_code == 404 and missing.json()["code"] == "NOT_FOUND"
    r = auth_client(role="purchasing").get("/api/projects/P-2026-001")
    assert r.status_code == 403 and r.json()["message"] == "你的角色不能查询项目台账。"
    assert [a.target_id for a in audit_rows("project.get")] == ["P-2026-001", "P-2026-001"]


def test_owner_name_is_shown(keeper):
    keeper.post("/api/projects", json=body(ownerId=str(keeper.user.id)))
    row = keeper.get("/api/projects/P-2026-001").json()["row"]
    assert row["ownerId"] == str(keeper.user.id) and row["ownerName"] == keeper.user.display_name
    assert keeper.post("/api/projects/search", json={}).json()["rows"][0]["ownerName"] == keeper.user.display_name


def test_projects_are_per_company(ledger, make_user, login_as, db):
    from app.modules.accounts.models import Company, Role

    other = Company(code="OT", name="别的公司")
    db.add(other)
    role = Role(id=uuid.uuid4(), code="other_keeper", name="别家管台账的", permissions=["meta.manage"],
                classifications=["Confidential", "Internal", "Public"])
    db.add(role)
    db.commit()
    c = login_as(make_user("stranger", role="other_keeper", company_id=other.id).username)
    assert c.post("/api/projects/search", json={}).json()["rows"] == []
    assert c.get("/api/projects/P-2026-001").status_code == 404
    assert c.put("/api/projects/P-2026-001", json=body()).json()["code"] == "PROJECT_NOT_FOUND"
    assert c.post("/api/projects", json=body()).json()["code"] == "PROJECT_EXISTS"      # 编号是整张表的主键


def test_customer_accounts_only_see_their_own_projects(ledger, auth_client, db):
    """客户账号就算被配上了查项目的权限，也只看得到自己名下设备对应的项目。"""
    from sqlalchemy import insert

    from app.core.db import Base

    customer = auth_client(permissions=["project.search"], kind="Customer", customer_no="C-001")
    devices = Base.metadata.tables.get("customer_device")
    if devices is not None:        # 客户那一块装了：名下有设备的那个项目看得到
        values = {"id": uuid.uuid4(), "customer_no": "C-001", "device_no": "D-1", "model": "HT-50L", "project_no": "P-2026-001"}
        db.execute(insert(devices).values({k: v for k, v in values.items() if k in devices.c}))
        db.commit()
        assert customer.get("/api/projects/P-2026-001").status_code == 200
    else:                          # 没装：一个都看不到
        assert customer.get("/api/projects/P-2026-001").status_code == 404
    assert customer.get("/api/projects/P-2025-007").status_code == 404


# ── 挂文件 ───────────────────────────────────────────────

def make_doc(db, owner, title, *, classification="Internal", visibility="Company", **cols):
    from app.modules.documents.models import Document, KnowledgeBase

    kb = db.query(KnowledgeBase).filter_by(tier="Private").first()
    d = Document(kb_id=kb.id, file_name=title + ".pdf", title=title, file_key="k/" + title, uploaded_by_id=owner.id,
                 classification=classification, visibility=visibility, parse_status="Parsed", **cols)
    db.add(d)
    db.commit()
    return d.id


def test_link_and_unlink_documents(ledger, auth_client, make_user, db, audit_rows):
    from app.modules.documents.models import DocMetadata

    owner = make_user("uploader")
    plan = make_doc(db, owner, "加氢釜方案")
    quote = make_doc(db, owner, "报价单", classification="Confidential")
    private = make_doc(db, owner, "只给自己看的", visibility="Owner")
    db.add(DocMetadata(document_id=quote, customer_name="旧客户名", year=2020, device_type="反应釜", doc_category="报价"))
    db.commit()

    assert auth_client(role="presales").post("/api/projects/link-documents", json={"projectNo": "P-2026-001", "docIds": [str(plan)]}).status_code == 403
    r = ledger.post("/api/projects/link-documents", json={"projectNo": "P-2026-001", "docIds": [str(plan), str(quote), str(plan)]})
    assert r.status_code == 200 and r.json() == {"linked": 2}
    db.expire_all()
    m = db.get(DocMetadata, plan)                # 没有信息表的：按项目的客户、年份、设备补一行
    assert (m.project_no, m.customer_name, m.year, m.device_type, m.doc_category) == ("P-2026-001", "东海大学", 2026, "反应釜", "资料")
    q = db.get(DocMetadata, quote)               # 原来有的：只改项目编号
    assert (q.project_no, q.customer_name, q.doc_category) == ("P-2026-001", "旧客户名", "报价")

    docs = ledger.get("/api/projects/P-2026-001").json()["documents"]
    assert {d["title"] for d in docs} == {"加氢釜方案", "报价单"}
    (one,) = [d for d in docs if d["title"] == "报价单"]
    assert one == {"docId": str(quote), "title": "报价单", "docCategory": "报价", "classification": "Confidential",
                   "parseStatus": "Parsed", "uploadedAt": one["uploadedAt"]}
    # 售后没有机密密级：清单里看不到报价单这份的存在
    assert [d["title"] for d in auth_client(role="aftersales").get("/api/projects/P-2026-001").json()["documents"]] == ["加氢釜方案"]

    # 打不开的、不存在的文件挂不上，而且整批不挂
    bad = ledger.post("/api/projects/link-documents", json={"projectNo": "P-2025-007", "docIds": [str(plan), str(private)]})
    assert bad.status_code == 422 and bad.json()["code"] == "DOC_NOT_FOUND"
    assert ledger.post("/api/projects/link-documents", json={"projectNo": "P-2025-007", "docIds": [str(uuid.uuid4())]}).json()["code"] == "DOC_NOT_FOUND"
    assert ledger.post("/api/projects/link-documents", json={"projectNo": "没有的", "docIds": [str(plan)]}).json()["code"] == "PROJECT_NOT_FOUND"
    assert ledger.get("/api/projects/P-2025-007").json()["documents"] == []
    assert ledger.post("/api/projects/link-documents", json={"projectNo": "P-2026-001", "docIds": []}).json() == {"linked": 0}

    # 进了回收站的不列
    from app.core.db import utcnow
    from app.modules.documents.models import Document
    db.get(Document, plan).deleted_at = utcnow()
    db.commit()
    assert [d["title"] for d in ledger.get("/api/projects/P-2026-001").json()["documents"]] == ["报价单"]

    r = ledger.post("/api/projects/unlink-documents", json={"projectNo": "P-2026-001", "docIds": [str(quote), str(private)]})
    assert r.json() == {"unlinked": 1}
    assert ledger.get("/api/projects/P-2026-001").json()["documents"] == []
    db.expire_all()
    assert db.get(DocMetadata, quote).project_no is None and db.get(DocMetadata, quote).customer_name == "旧客户名"
    assert [a.action for a in audit_rows(username=ledger.user.username) if a.action in ("project.link", "project.unlink")] == [
        "project.link", "project.unlink"]


# ── 给工具用的入口 ───────────────────────────────────────

def test_api_query(ledger, make_user, db, audit_rows):
    from app.modules.projects import api

    for i in range(25):
        assert ledger.post("/api/projects", json=body(f"P-2023-{i:03d}", customerName="蓝河生物科技有限公司", year=2023)).status_code == 204
    pre = me_of(db, make_user("pre", role="presales"))
    rows = api.query(db, pre, customer="东海")
    assert [r["projectNo"] for r in rows] == ["P-2026-001", "P-2024-003"] and rows[0]["contractAmount"] == 1280000.5
    assert [r["projectNo"] for r in api.query(db, pre, customerName="东海", year_from="2025")] == ["P-2026-001"]
    assert [r["projectNo"] for r in api.query(db, pre, delivery_status="已交付")] == ["P-2025-007"]
    assert [r["projectNo"] for r in api.query(db, pre, project_nos="P-2025-007")] == ["P-2025-007"]
    res = api.query_result(db, pre, customer="蓝河", limit=500)             # 对话里一次最多 20 个
    assert len(res["rows"]) == 20 and res["truncated"] is True and res["amountVisible"] is True
    assert len(api.query(db, pre, customer="蓝河", limit=3)) == 3
    assert api.query_result(db, pre, customer="东海")["truncated"] is False
    assert audit_rows("project.search")[-1].username == "pre"

    with pytest.raises(ApiError) as e:
        api.query(db, pre)                                                  # 没条件不查整张台账
    assert (e.value.status, e.value.code) == (422, "PROJECT_NO_CONDITION")
    with pytest.raises(ApiError) as e:
        api.query(db, pre, limit=5, customer="  ")
    assert e.value.code == "PROJECT_NO_CONDITION"
    with pytest.raises(TypeError):
        api.query(db, pre, cusotmer="东海")                                 # 写错的条件名不能悄悄忽略
    for bad in ({"delivery_status": "乱写"}, {"year_from": "去年"}, {"amount_min": "很多"}):
        with pytest.raises(ApiError) as e:
            api.query(db, pre, **bad)
        assert e.value.code == "PROJECT_BAD_FILTER"

    after = me_of(db, make_user("after", role="aftersales"))               # 看不了机密：没有金额，金额条件不起作用
    res = api.query_result(db, after, amount_min=500000, customer="东海")
    assert res["amountVisible"] is False and res["amountFilterIgnored"] is True
    assert len(res["rows"]) == 2 and all(r["contractAmount"] is None for r in res["rows"])
    with pytest.raises(ApiError) as e:
        api.query(db, me_of(db, make_user("buyer", role="purchasing")), customer="东海")
    assert e.value.status == 403


def test_api_catalog(ledger, make_user, db):
    from app.modules.projects import api

    pre = me_of(db, make_user("pre", role="presales"))
    c = api.catalog(db, pre)
    assert c["deviceTypes"] == ["光化学反应仪", "反应釜", "旋转蒸发仪"] or set(c["deviceTypes"]) == {"反应釜", "光化学反应仪", "旋转蒸发仪"}
    assert c["years"] == [2026, 2025, 2024] and c["customers"] == []        # 客户名单不整份给
    assert "技术协议" in c["docCategories"]
    assert c["deliveryStatuses"][0] == {"value": "InProgress", "label": "进行中"}
    assert api.catalog(db, pre, customer_contains="东")["customers"] == []  # 至少两个字
    assert api.catalog(db, pre, customer_contains="东海")["customers"] == ["东海大学"]
    buyer = api.catalog(db, me_of(db, make_user("buyer", role="purchasing")), customer_contains="东海")
    assert buyer["deviceTypes"] == [] and buyer["customers"] == [] and buyer["years"] == [] and buyer["docCategories"]


def test_ledger_names_and_numbers_are_hidden_from_outbound_searches(ledger, db):
    from app.modules.projects import router
    from app.tools import outbound

    saved = list(outbound._sensitive_providers)
    outbound.clear_sensitive_terms()
    try:
        router.wire()
        router.wire()                                   # 登记两次也只算一次
        assert len(outbound._sensitive_providers) == 1
        me = me_of(db, ledger.user)
        names, nos = outbound.sensitive_terms(db, me)
        assert {"东海大学", "青山化工有限公司"} <= set(names) and {"P-2026-001", "P-2025-007", "P-2024-003"} <= set(nos)
        text, changed = outbound.redact_for(db, me, "P-2026-001 东海大学 50L 加氢釜 同类产品")
        assert changed and "P-2026-001" not in text and "东海大学" not in text and "加氢釜" in text
    finally:
        outbound.clear_sensitive_terms()
        for fn in saved:
            outbound.register_sensitive_terms(fn)


# ── 接到别的块上的 ─────────────────────────────────────────

def test_ledger_lookup_for_chat_projects(ledger, auth_client, db, make_user):
    from app.modules.chat_projects import service as chat_projects
    from app.modules.projects import router, service

    owner = make_user("owner", display_name="王工")
    assert ledger.put("/api/projects/P-2026-001", json=body(ownerId=str(owner.id))).status_code == 204
    reader = auth_client(permissions=["project.search", "qa.internal"])
    got = service.ledger_lookup(db, me_of(db, reader.user), " P-2026-001 ")
    assert got == {"no": "P-2026-001", "customer": "东海大学", "year": 2026, "device": "反应釜", "model": "HT-50L",
                   "status": "InProgress", "owner": "王工", "params": "50L · 16MPa · C276 · 上海"}
    assert "contractAmount" not in got and "amount" not in got           # 金额不往对话项目里带
    assert service.ledger_lookup(db, me_of(db, reader.user), "P-0000") is None
    with pytest.raises(ApiError) as e:
        service.ledger_lookup(db, me_of(db, auth_client(permissions=["qa.internal"]).user), "P-2026-001")
    assert e.value.status == 403

    # 登记以后，对话项目就能关联台账项目号了
    chat_projects.register_ledger_lookup(None)
    try:
        router.wire()
        r = reader.post("/api/chat-projects", json={"name": "东海大学加氢", "ledgerNo": "P-2026-001"})
        assert r.status_code == 200, r.text
        d = reader.get(f"/api/chat-projects/{r.json()['id']}").json()
        assert d["ledger"] == {"no": "P-2026-001", "customer": "东海大学", "year": 2026, "device": "反应釜",
                               "model": "HT-50L", "status": "InProgress", "owner": "王工"}
        assert reader.post("/api/chat-projects", json={"name": "x", "ledgerNo": "P-0000"}).json()["message"] == \
            "台账里没有项目号「P-0000」"
        plain = auth_client(permissions=["qa.internal"])
        assert plain.post("/api/chat-projects", json={"name": "x", "ledgerNo": "P-2026-001"}).json()["message"] == \
            "你没有查台账的权限，关联不了台账项目号"
    finally:
        chat_projects.register_ledger_lookup(None)


def test_home_candidates_for_projects_i_own(ledger, auth_client, db):
    from datetime import datetime, timedelta, timezone

    from app.core import db as core_db
    from app.modules.home import service as home
    from app.modules.projects import router, service
    from app.modules.projects.models import Project

    mine = auth_client(permissions=["project.search", "qa.internal"])
    assert ledger.put("/api/projects/P-2026-001", json=body(ownerId=str(mine.user.id))).status_code == 204
    assert ledger.put("/api/projects/P-2025-007", json=body(
        "P-2025-007", customerName="青山化工有限公司", year=2025, deviceType="光化学反应仪", deliveryStatus="Delivered",
        ownerId=str(mine.user.id))).status_code == 204
    with core_db.session_scope() as s:                                    # 这个是很久以前改的
        s.get(Project, "P-2025-007").updated_at = datetime.now(timezone.utc) - timedelta(days=10)
    now = datetime.now(timezone(timedelta(hours=8)))
    (c,) = service.home_candidates(db, me_of(db, mine.user), [], now)
    assert (c.id, c.kind, c.badge, c.tone) == ("J1", "project", "进行中", "warn")
    assert c.title == "P-2026-001 东海大学 有更新" and c.detail == "反应釜 · 进行中"
    assert "他负责的项目 P-2026-001（东海大学 · 反应釜）台账" in c.facts and c.facts.endswith("有更新，状态：进行中")
    assert service.home_candidates(db, me_of(db, ledger.user), [], now) == []          # 不是他负责的
    saved = list(home._candidate_providers)
    try:
        router.wire()
        router.wire()
        assert home._candidate_providers.count(service.home_candidates) == 1
        assert "project" in [x.kind for x in home.candidates(db, me_of(db, mine.user), [], now)]
    finally:
        home._candidate_providers[:] = saved
        from app.modules.chat_projects import service as chat_projects

        chat_projects.register_ledger_lookup(None)
