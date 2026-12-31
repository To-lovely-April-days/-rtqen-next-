"""客户自助、售后处理工单、客户设备登记。"""
from __future__ import annotations

import uuid

import pytest

from app.core import beijing
from app.core import db as core_db
from app.core.beijing import beijing_now
from app.modules.customer import service


@pytest.fixture()
def admin_devices(admin_client):
    """登记设备的小帮手：add("C-001", "D-1", "CJF-5L") → 编号。"""

    def add(customer_no: str, device_no: str, model: str = "CJF-5L", **more) -> str:
        r = admin_client.post("/api/customer-devices",
                              json={"customerNo": customer_no, "deviceNo": device_no, "model": model, **more})
        assert r.status_code == 200, r.text
        return r.json()["id"]

    return add


@pytest.fixture()
def customer(auth_client):
    def make(customer_no: str | None = "C-001"):
        return auth_client(role="customer", kind="Customer", customer_no=customer_no)

    return make


# ── 设备 ─────────────────────────────────────────────────

def test_register_and_list_devices(admin_client, admin_devices, audit_rows):
    a = admin_devices(" C-002 ", " D-9 ", " GSH-2L ", deliveredAt="2026-05-20")
    admin_devices("C-001", "D-2")
    admin_devices("C-001", "D-1")
    rows = admin_client.get("/api/customer-devices").json()
    assert [(r["customerNo"], r["deviceNo"]) for r in rows] == [("C-001", "D-1"), ("C-001", "D-2"), ("C-002", "D-9")]
    assert rows[2] == {"id": a, "customerNo": "C-002", "deviceNo": "D-9", "model": "GSH-2L", "projectNo": None,
                       "deliveredAt": "2026-05-20", "deliveryStatus": None}
    assert [r["deviceNo"] for r in admin_client.get("/api/customer-devices", params={"customerNo": "C-002"}).json()] == ["D-9"]
    assert audit_rows("device.register")[0].detail == {"customerNo": "C-002", "deviceNo": "D-9", "model": " GSH-2L "}

    r = admin_client.post("/api/customer-devices", json={"customerNo": "C-001", "deviceNo": "D-1", "model": "x"})
    assert (r.status_code, r.json()) == (422, {"code": "DEVICE_DUP", "message": "该客户名下已有同号设备"})
    for bad in ({"customerNo": " ", "deviceNo": "D-3", "model": "x"}, {"customerNo": "C-1", "model": "x"}):
        r = admin_client.post("/api/customer-devices", json=bad)
        assert (r.status_code, r.json()["code"]) == (422, "DEVICE_FIELDS")


def test_devices_need_meta_manage(auth_client):
    for role in ("presales", "aftersales", "customer"):
        c = auth_client(role=role, kind="Customer" if role == "customer" else "Employee")
        assert c.get("/api/customer-devices").status_code == 403
        assert c.post("/api/customer-devices", json={"customerNo": "C", "deviceNo": "D", "model": "M"}).status_code == 403


def test_project_number_checked_by_registered_lookup(admin_client, monkeypatch):
    """项目台账那块登记了查法：编号不在台账里的不让登记，清单里带上交付状态。"""
    ledger = {"P-2026-0001": {"deliveryStatus": "Delivered"}}
    monkeypatch.setattr(service, "_project_lookup", lambda db, no: ledger.get(no))
    r = admin_client.post("/api/customer-devices", json={"customerNo": "C-1", "deviceNo": "D-1", "model": "M", "projectNo": " P-2026-0001 "})
    assert r.status_code == 200, r.text
    r = admin_client.post("/api/customer-devices", json={"customerNo": "C-1", "deviceNo": "D-2", "model": "M", "projectNo": "P-0000"})
    assert (r.status_code, r.json()) == (422, {"code": "PROJECT_NOT_FOUND", "message": "项目编号 P-0000 不在台账中"})
    rows = admin_client.get("/api/customer-devices").json()
    assert [(x["deviceNo"], x["projectNo"], x["deliveryStatus"]) for x in rows] == [("D-1", "P-2026-0001", "Delivered")]


def test_project_number_without_any_ledger_is_not_checked(admin_client, monkeypatch):
    """没有项目台账（那块没装）：不核，照登记，交付状态空着。"""
    monkeypatch.setattr(service, "_project_table", lambda: None)
    r = admin_client.post("/api/customer-devices", json={"customerNo": "C-1", "deviceNo": "D-1", "model": "M", "projectNo": "P-2026-0001"})
    assert r.status_code == 200, r.text
    assert admin_client.get("/api/customer-devices").json()[0]["deliveryStatus"] is None


def test_project_number_checked_against_project_table(admin_client, admin_devices):
    """库里有老库那张 project 表（项目台账那块装了）：直接查它。"""
    from sqlalchemy import insert

    table = core_db.Base.metadata.tables.get("project")
    if table is None:
        pytest.skip("项目台账那块没装")
    r = admin_client.post("/api/customer-devices", json={"customerNo": "C-1", "deviceNo": "D-1", "model": "M", "projectNo": "P-2026-0001"})
    assert (r.status_code, r.json()["code"]) == (422, "PROJECT_NOT_FOUND")
    values = {"project_no": "P-2026-0001", "company_id": uuid.uuid4(), "customer_name": "某某大学", "year": 2026,
              "device_type": "反应釜", "delivery_status": "Delivered"}
    with core_db.session_scope() as s:
        s.execute(insert(table).values({k: v for k, v in values.items() if k in table.c}))
    admin_devices("C-1", "D-1", projectNo="P-2026-0001")
    assert admin_client.get("/api/customer-devices").json()[0]["deliveryStatus"] == "Delivered"


# ── 客户只看得到自己的 ───────────────────────────────────

def test_customer_sees_only_own_devices(admin_devices, customer):
    admin_devices("C-001", "D-1")
    admin_devices("C-002", "D-2")
    mine = customer("C-001")
    assert [d["deviceNo"] for d in mine.get("/api/customer/my-devices").json()] == ["D-1"]
    assert [d["deviceNo"] for d in customer("C-002").get("/api/customer/my-devices").json()] == ["D-2"]
    assert customer("C-999").get("/api/customer/my-devices").json() == []
    # 带上别人的客户编号也没用：这个接口不收参数，只按账号上的客户编号查
    assert [d["deviceNo"] for d in mine.get("/api/customer/my-devices", params={"customerNo": "C-002"}).json()] == ["D-1"]


def test_customer_endpoints_need_customer_self_and_a_customer_number(auth_client, customer, client):
    assert client.get("/api/customer/my-devices").status_code == 401
    staff = auth_client(role="aftersales")
    for r in (staff.get("/api/customer/my-devices"), staff.get("/api/customer/tickets"),
              staff.post("/api/customer/tickets", json={"deviceNo": "D", "description": "x", "contact": "13800000000"})):
        assert r.status_code == 403
    unbound = customer(None)                    # 有客户角色但账号没绑客户编号
    for r in (unbound.get("/api/customer/my-devices"), unbound.get("/api/customer/tickets"),
              unbound.post("/api/customer/tickets", json={"deviceNo": "D", "description": "x", "contact": "13800000000"})):
        assert (r.status_code, r.json()) == (422, {"code": "NOT_CUSTOMER", "message": "当前账号未绑定客户编号"})
    # 客户进不了售后的工单台和设备登记
    c = customer("C-001")
    assert c.get("/api/tickets").status_code == 403
    assert c.post(f"/api/tickets/{uuid.uuid4()}/status", json={"status": "Closed"}).status_code == 403


def test_customer_repair_and_own_tickets(admin_devices, customer, audit_rows, set_config):
    admin_devices("C-001", "D-1")
    admin_devices("C-002", "D-2")
    mine, theirs = customer("C-001"), customer("C-002")

    r = mine.post("/api/customer/tickets", json={"deviceNo": "D-1", "description": " 搅拌有异响 ", "contact": " 13800001111 "})
    assert r.status_code == 200, r.text
    t = r.json()
    year = beijing_now().year
    assert t["ticketNo"] == f"RT-{year}-0001" and t["status"] == "Submitted" and t["customerNo"] == "C-001"
    assert t["description"] == "搅拌有异响" and t["contact"] == "13800001111" and t["assigneeId"] is None
    assert [(e["by"], e["status"], e["note"], e["forCustomer"]) for e in t["trail"]] == [
        (mine.user.username, "Submitted", "客户提交报修", False)]
    assert audit_rows("ticket.create")[0].detail == {"ticketNo": t["ticketNo"], "deviceNo": "D-1"}

    # 别人的设备报不了修（报修不能拿来试探别人的设备编号）；必填的要填
    r = mine.post("/api/customer/tickets", json={"deviceNo": "D-2", "description": "x", "contact": "13800001111"})
    assert (r.status_code, r.json()["code"]) == (422, "DEVICE_NOT_YOURS")
    assert mine.post("/api/customer/tickets", json={"deviceNo": "D-404", "description": "x", "contact": "1"}).json()["code"] == "DEVICE_NOT_YOURS"
    for bad in ({"deviceNo": "D-1", "description": " ", "contact": "138"}, {"deviceNo": "D-1", "description": "x"}):
        assert mine.post("/api/customer/tickets", json=bad).json()["code"] == "TICKET_FIELDS"

    set_config("ticket.no_prefix", "BX")
    other = theirs.post("/api/customer/tickets", json={"deviceNo": "D-2", "description": "漏油", "contact": "13900002222"}).json()
    assert other["ticketNo"] == f"BX-{year}-0001"
    assert [x["ticketNo"] for x in mine.get("/api/customer/tickets").json()] == [t["ticketNo"]]
    assert [x["ticketNo"] for x in theirs.get("/api/customer/tickets").json()] == [other["ticketNo"]]


# ── 售后处理 ─────────────────────────────────────────────

def test_staff_assign_and_update_status(admin_devices, customer, auth_client, make_user, audit_rows):
    admin_devices("C-001", "D-1")
    mine = customer("C-001")
    ticket = mine.post("/api/customer/tickets", json={"deviceNo": "D-1", "description": "搅拌有异响", "contact": "13800001111"}).json()
    staff = auth_client(role="aftersales", display_name="王工")

    rows = staff.get("/api/tickets").json()
    assert [(r["ticketNo"], r["status"], r["assigneeName"]) for r in rows] == [(ticket["ticketNo"], "Submitted", None)]
    assert set(rows[0]) == {"id", "ticketNo", "customerNo", "deviceNo", "description", "contact", "status", "assigneeId",
                            "assigneeName", "trail", "createdAt", "updatedAt"}

    tid = ticket["id"]
    assert staff.post(f"/api/tickets/{tid}/assign", json={"assigneeId": str(staff.user.id)}).status_code == 204
    row = staff.get("/api/tickets").json()[0]
    assert (row["status"], row["assigneeId"], row["assigneeName"]) == ("Assigned", str(staff.user.id), "王工")
    assert row["trail"][-1]["note"] == "指派给 王工" and row["trail"][-1]["by"] == staff.user.username

    assert staff.post(f"/api/tickets/{tid}/status", json={"status": "InProgress", "note": "怀疑减速机缺油，备件 JS-12"}).status_code == 204
    assert staff.post(f"/api/tickets/{tid}/status", json={"status": "InProgress", "note": "工程师周三上门", "forCustomer": True}).status_code == 204
    assert staff.post(f"/api/tickets/{tid}/status", json={"status": "Resolved", "note": None}).status_code == 204
    # 已经在处理的再指派：状态不退回去
    other = make_user("zhao", role="aftersales", display_name="赵工")
    assert staff.post(f"/api/tickets/{tid}/assign", json={"assigneeId": str(other.id)}).status_code == 204
    row = staff.get("/api/tickets").json()[0]
    assert (row["status"], row["assigneeName"]) == ("Resolved", "赵工")
    assert [e["status"] for e in row["trail"]] == ["Submitted", "Assigned", "InProgress", "InProgress", "Resolved", "Resolved"]
    assert [a.detail["status"] for a in audit_rows("ticket.status")] == ["InProgress", "InProgress", "Resolved"]

    assert [r["id"] for r in staff.get("/api/tickets", params={"status": "Resolved"}).json()] == [tid]
    assert staff.get("/api/tickets", params={"status": "Closed"}).json() == []
    assert staff.get("/api/tickets", params={"status": "乱写"}).status_code == 422

    # 出错的几种
    assert staff.post(f"/api/tickets/{uuid.uuid4()}/status", json={"status": "Closed"}).json()["code"] == "TICKET_NOT_FOUND"
    assert staff.post(f"/api/tickets/{tid}/status", json={"status": "Done"}).status_code == 422
    gone = make_user("left", role="aftersales", is_active=False)
    for who in (gone.id, uuid.uuid4()):
        r = staff.post(f"/api/tickets/{tid}/assign", json={"assigneeId": str(who)})
        assert (r.status_code, r.json()) == (422, {"code": "ASSIGNEE_NOT_FOUND", "message": "被指派人不存在或已停用"})
    assert auth_client(role="presales").get("/api/tickets").status_code == 403

    # 客户那边：内部的记录整条不给，处理人是谁也不给；写给客户的留言看得到
    seen = mine.get("/api/customer/tickets").json()[0]
    assert seen["status"] == "Resolved" and seen["assigneeId"] is None and seen["assigneeName"] is None
    notes = [e["note"] for e in seen["trail"]]
    assert notes[0] == "客户提交报修" and "工程师周三上门" in notes
    assert not any("减速机" in (n or "") or "指派给" in (n or "") for n in notes)
    assert {e["by"] for e in seen["trail"]} <= {"售后", mine.user.username}
    assert "王工" not in str(seen) and "赵工" not in str(seen) and staff.user.username not in str(seen)


def test_trail_reads_old_and_new_key_styles(app):
    from app.modules.customer.models import Ticket

    t = Ticket(ticket_no="RT-1", customer_no="C", device_no="D", description="x", contact="1", updates=[
        {"At": "2026-01-02T03:04:05+00:00", "By": "kehu", "Status": "Submitted", "Note": "客户提交报修", "ForCustomer": False},
        {"at": "2026-01-03T03:04:05+00:00", "by": "wang", "status": "Assigned", "note": None, "forCustomer": True},
        "坏数据",
    ])
    assert service.read_trail(t) == [
        {"at": "2026-01-02T03:04:05+00:00", "by": "kehu", "status": "Submitted", "note": "客户提交报修", "forCustomer": False},
        {"at": "2026-01-03T03:04:05+00:00", "by": "wang", "status": "Assigned", "note": None, "forCustomer": True},
    ]
    # 存的时候照老库的写法
    assert set(service.trail_entry("a", "Submitted", None)) == {"At", "By", "Status", "Note", "ForCustomer"}


def test_ticket_number_uses_beijing_year(admin_devices, customer, monkeypatch):
    """北京时间元旦零点多报修（UTC 还是去年）：单号用新的一年。"""
    from datetime import datetime, timezone

    admin_devices("C-001", "D-1")
    monkeypatch.setattr(service, "beijing_now",
                        lambda: beijing.to_beijing(datetime(2026, 12, 31, 16, 5, tzinfo=timezone.utc)))
    r = customer("C-001").post("/api/customer/tickets", json={"deviceNo": "D-1", "description": "漏气", "contact": "1"})
    assert r.json()["ticketNo"].startswith("RT-2027-")
