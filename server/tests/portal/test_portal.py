"""客户门户：不登录查公开资料、报修、凭单号查进度。"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.core import db as core_db


@pytest.fixture(autouse=True)
def _kb(kb):
    return kb


def put_doc(kb, tier: str, title: str, text: str, **columns) -> str:
    """在某一层的库里放一份已经读好的文件，返回知识库那边的文件编号。"""
    from app.modules.accounts.models import AppUser
    from app.modules.documents.models import Document, KnowledgeBase

    with core_db.session_scope() as s:
        base = s.scalars(select(KnowledgeBase).where(KnowledgeBase.tier == tier)).first()
        dataset = kb.ensure_dataset(f"kb:{base.id}", base.name)
        kb_doc = kb.add_text(dataset, title + ".txt", text)
        admin = s.scalars(select(AppUser)).first()
        values = dict(classification="Public", parse_status="Parsed", review="Approved", kb_enabled=True)
        values.update(columns)
        s.add(Document(id=uuid.uuid4(), kb_id=base.id, file_name=title + ".txt", title=title, file_key=f"k/{uuid.uuid4()}",
                       uploaded_by_id=admin.id, kb_dataset_id=dataset, kb_doc_id=kb_doc, **values))
        return kb_doc


# ── 查公开资料 ───────────────────────────────────────────

def test_search_only_returns_public_material(client, kb):
    put_doc(kb, "Public", "CJF 系列使用说明", "反应釜搅拌转速设定：先低速启动再逐步升到工作转速。\f第二页：反应釜日常保养")
    put_doc(kb, "Private", "CJF 内部调试记录", "反应釜搅拌转速设定的内部调试参数")                       # 私有库
    put_doc(kb, "Public", "内部报价", "反应釜搅拌转速设定 报价", classification="Internal")             # 密级不是公开
    put_doc(kb, "Public", "已下架", "反应釜搅拌转速设定 旧版", is_withdrawn=True)
    put_doc(kb, "Public", "待审", "反应釜搅拌转速设定 待审", review="Pending")
    put_doc(kb, "Public", "没读完", "反应釜搅拌转速设定 没读完", parse_status="Parsing")
    put_doc(kb, "Public", "停用", "反应釜搅拌转速设定 停用", kb_enabled=False)

    r = client.post("/api/portal/search", json={"query": "反应釜搅拌转速设定"})
    assert r.status_code == 200, r.text
    hits = r.json()
    assert hits and {h["docTitle"] for h in hits} == {"CJF 系列使用说明"}
    assert set(hits[0]) == {"docTitle", "section", "pageNo", "excerpt"}
    assert hits[0]["pageNo"] == 1 and "搅拌转速设定" in hits[0]["excerpt"]


def test_search_edge_cases(client, kb, monkeypatch):
    assert client.post("/api/portal/search", json={"query": "反应釜"}).json() == []        # 一份公开资料都没有
    put_doc(kb, "Public", "长文", "反应釜" + "很长的说明" * 200)
    hit = client.post("/api/portal/search", json={"query": "反应釜"}).json()[0]
    assert len(hit["excerpt"]) == 240                                                       # 片段最多 240 个字
    for blank in ({"query": "  "}, {"query": None}, {}):
        assert client.post("/api/portal/search", json=blank).json() == []
    for i in range(8):
        put_doc(kb, "Public", f"说明{i}", "反应釜 保养")
    assert len(client.post("/api/portal/search", json={"query": "反应釜"}).json()) == 6    # 最多给 6 条
    # 知识库出错：对没登录的人只说没找到
    monkeypatch.setattr(kb, "retrieve", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("坏了")))
    r = client.post("/api/portal/search", json={"query": "反应釜"})
    assert (r.status_code, r.json()) == (200, [])


def test_search_drops_results_outside_public_set(client, kb, monkeypatch):
    """知识库多回了不该回的（别的文件、别的库里的）：每条再核一遍，丢掉。"""
    from app.core.kb_gateway import Chunk

    good = put_doc(kb, "Public", "公开说明", "反应釜 保养")
    secret = put_doc(kb, "Private", "内部记录", "反应釜 内部")
    monkeypatch.setattr(kb, "retrieve", lambda *a, **k: [
        Chunk(doc_id=secret, doc_name="内部记录.txt", text="反应釜 内部"),
        Chunk(doc_id=good, doc_name="公开说明.txt", text="串库了", dataset_id="ds-别的库"),
        Chunk(doc_id=good, doc_name="公开说明.txt", text="反应釜 保养"),
    ])
    assert [h["excerpt"] for h in client.post("/api/portal/search", json={"query": "反应釜"}).json()] == ["反应釜 保养"]


# ── 报修和查进度 ─────────────────────────────────────────

def test_anonymous_repair_and_track(client, auth_client, audit_rows):
    r = client.post("/api/portal/tickets", json={"model": " CJF-5L ", "description": " 搅拌有异响 ", "contact": " 13800001111 ",
                                                 "customerName": " 某某大学 "})
    assert r.status_code == 200, r.text
    created = r.json()
    year = core_db.utcnow().year
    assert created["ticketNo"] == f"RT-{year}-0001" and set(created) == {"ticketNo", "createdAt"}
    assert audit_rows("portal.ticket.create")[0].username == "portal-anonymous"

    staff = auth_client(role="aftersales")
    row = staff.get("/api/tickets").json()[0]
    assert (row["customerNo"], row["deviceNo"], row["description"], row["contact"]) == (
        "GUEST", "型号 CJF-5L", "[单位：某某大学] 搅拌有异响", "13800001111")
    assert row["trail"][0]["by"] == "客户（未登录）" and row["trail"][0]["forCustomer"] is True

    staff.post(f"/api/tickets/{row['id']}/assign", json={"assigneeId": str(staff.user.id)})
    staff.post(f"/api/tickets/{row['id']}/status", json={"status": "InProgress", "note": "怀疑减速机缺油"})
    staff.post(f"/api/tickets/{row['id']}/status", json={"status": "InProgress", "note": "工程师周三上门", "forCustomer": True})

    v = client.get(f"/api/portal/tickets/{created['ticketNo']}", params={"contact": " 13800001111 "})
    assert v.status_code == 200, v.text
    view = v.json()
    assert set(view) == {"ticketNo", "status", "deviceNo", "createdAt", "nodes"}
    assert (view["status"], view["deviceNo"]) == ("InProgress", "型号 CJF-5L")
    # 只给状态和写给客户的留言；内部的记录（指派给谁、技术判断）不给
    assert [(n["status"], n["message"]) for n in view["nodes"]] == [
        ("Submitted", "客户经门户提交报修"), ("Assigned", None), ("InProgress", None), ("InProgress", "工程师周三上门")]
    assert "减速机" not in v.text and staff.user.username not in v.text and "13800001111" not in v.text

    # 单号对、联系方式不对；单号不存在；什么都不给：回的一模一样
    wrong = [client.get(f"/api/portal/tickets/{created['ticketNo']}", params={"contact": "13800001112"}),
             client.get("/api/portal/tickets/RT-1999-0001", params={"contact": "13800001111"}),
             client.get(f"/api/portal/tickets/{created['ticketNo']}")]
    for w in wrong:
        assert w.status_code == 404
        assert w.json() == {"code": "TICKET_NOT_FOUND", "message": "没有找到匹配的报修单。请核对报修单号与提交时留下的联系电话。"}
    assert [a.result for a in audit_rows("portal.ticket.track")] == ["Denied", "Denied"]


def test_repair_validation_and_device_matching(client, admin_client, auth_client):
    for bad, code in (({"description": " ", "contact": "13800001111"}, "TICKET_FIELDS"),
                      ({"description": "漏油", "contact": "12345"}, "TICKET_CONTACT"),
                      ({"description": "漏油"}, "TICKET_CONTACT"),
                      ({"description": "漏" * 4001, "contact": "13800001111"}, "TICKET_TOO_LONG"),
                      ({"description": "漏油", "contact": "13800001111", "deviceNo": "D" * 201}, "TICKET_TOO_LONG")):
        r = client.post("/api/portal/tickets", json=bad)
        assert (r.status_code, r.json()["code"]) == (422, code), r.text

    admin_client.post("/api/customer-devices", json={"customerNo": "C-001", "deviceNo": "D-1", "model": "CJF-5L"})
    client.post("/api/portal/tickets", json={"deviceNo": " D-1 ", "description": "漏油", "contact": "13800001111"})   # 对得上登记过的设备
    client.post("/api/portal/tickets", json={"deviceNo": "X-9", "description": "漏油", "contact": "13800001111"})     # 对不上
    client.post("/api/portal/tickets", json={"description": "漏油", "contact": "13800001111"})                        # 什么都没填
    rows = {r["ticketNo"][-4:]: r for r in auth_client(role="aftersales").get("/api/tickets").json()}
    assert (rows["0001"]["customerNo"], rows["0001"]["deviceNo"]) == ("C-001", "D-1")
    assert (rows["0002"]["customerNo"], rows["0002"]["deviceNo"]) == ("GUEST", "X-9")
    assert (rows["0003"]["customerNo"], rows["0003"]["deviceNo"]) == ("GUEST", "未提供")

    # 挂到客户名下的那张，客户登录后自己看得到
    customer = auth_client(role="customer", kind="Customer", customer_no="C-001")
    assert [t["ticketNo"][-4:] for t in customer.get("/api/customer/tickets").json()] == ["0001"]


def test_portal_needs_no_login_and_ignores_stale_tokens(client):
    """带着失效的令牌也能用（门户的三个接口不认登录）。"""
    h = {"Authorization": "Bearer not-a-token"}
    assert client.post("/api/portal/search", json={"query": "x"}, headers=h).status_code == 200
    assert client.post("/api/portal/tickets", json={"description": "漏油", "contact": "13800001111"}, headers=h).status_code == 200
