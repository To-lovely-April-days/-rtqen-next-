"""自己注册、注册审批、职位表。"""
import pytest
from sqlalchemy import select

from app.modules.accounts.models import AppUser, Department, Position, Role
from app.modules.org.models import Signup


@pytest.fixture()
def org(make_dept, make_user, db):
    """公司（李总）→ 销售部（王建国）→ 售前组（没设主管）；采购部没主管、单独在最上层。职位：售前工程师、销售经理（管理岗）、采购员。"""
    from app.core import db as core_db

    li = make_user("li", display_name="李总")
    wang = make_user("wang", display_name="王建国")
    company = make_dept("公司", head=li)
    sales = make_dept("销售部", parent=company, head=wang, sort_order=1)
    presale = make_dept("售前组", parent=sales, sort_order=2)
    buy = make_dept("采购部", sort_order=3)
    with core_db.session_scope() as s:
        role = s.scalar(select(Role).where(Role.code == "presales"))
        buyer = s.scalar(select(Role).where(Role.code == "purchasing"))
        rows = {
            "engineer": Position(company_id=company.company_id, name="售前工程师", department_id=presale.id, role_id=role.id),
            "manager": Position(company_id=company.company_id, name="销售经理", department_id=sales.id, role_id=role.id,
                                is_manager=True),
            "buyer": Position(company_id=company.company_id, name="采购员", department_id=buy.id, role_id=buyer.id),
            "off": Position(company_id=company.company_id, name="停用的", department_id=buy.id, role_id=buyer.id,
                            is_active=False),
        }
        s.add_all(rows.values())
        s.flush()
        ids = {k: str(v.id) for k, v in rows.items()}
    return {"li": li, "wang": wang, "company": company, "sales": sales, "presale": presale, "buy": buy, "pos": ids}


def _signup(client, pos, username="zhangwei", name="张伟", password="abc12345", **more):
    return client.post("/api/auth/signup", json={"displayName": name, "username": username, "password": password,
                                                 "positionId": pos, **more})


def test_options_and_positions_are_open_without_login(client, set_config, org):
    assert client.get("/api/auth/options").json() == {"signup": False, "driveOnly": False}
    assert client.get("/api/auth/positions").json() == []           # 没开自己注册：不往外给职位
    r = _signup(client, org["pos"]["engineer"])
    assert (r.status_code, r.json()["code"]) == (403, "SIGNUP_OFF")

    set_config("auth.self_signup", "on")
    set_config("app.drive_only", "on")
    # 带着失效的令牌也能打开
    r = client.get("/api/auth/options", headers={"Authorization": "Bearer dead"})
    assert r.json() == {"signup": True, "driveOnly": True}
    picks = client.get("/api/auth/positions").json()
    assert [(p["name"], p["departmentName"], p["isManager"], p["approverName"]) for p in picks] == [
        ("销售经理", "销售部", True, "系统管理员"),                # 管理岗交系统管理员
        ("售前工程师", "售前组", False, "销售部主管 王建国"),       # 本组没主管，往上找
        ("采购员", "采购部", False, "系统管理员"),                  # 一路都没主管
    ]
    assert set(picks[0]) == {"id", "name", "departmentId", "departmentName", "isManager", "approverName"}


def test_signup_then_login_tells_the_state_only_with_the_right_password(client, set_config, org, audit_rows):
    set_config("auth.self_signup", "on")
    r = _signup(client, org["pos"]["engineer"], name=" 张伟 ", employeeNo=" 007 ")
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "Pending", "displayName": "张伟", "username": "zhangwei", "positionName": "售前工程师",
                        "departmentName": "售前组", "approverName": "销售部主管 王建国", "note": None}
    assert audit_rows("signup.submit")[0].detail == {"position": "售前工程师", "resubmit": False}

    # 还没建账号：口令对才说在等谁审
    r = client.post("/api/auth/login", json={"username": "zhangwei", "password": "abc12345"})
    body = r.json()
    assert (r.status_code, body["code"]) == (401, "SIGNUP_PENDING")
    assert "销售部主管 王建国" in body["message"]
    assert body["signup"]["status"] == "Pending" and body["signup"]["approverName"] == "销售部主管 王建国"
    r = client.post("/api/auth/login", json={"username": "zhangwei", "password": "wrong-pass"})
    assert (r.status_code, r.json()["code"]) == (401, "BAD_CREDENTIALS")
    assert "signup" not in r.json() or r.json()["signup"] is None

    # 还在等的不能重复提交；填得不对、账号名被占、职位不能选，各有各的说法
    assert _signup(client, org["pos"]["engineer"], username="ZhangWei").json()["code"] == "SIGNUP_PENDING"
    assert _signup(client, org["pos"]["engineer"], username="zw").json() == {
        "code": "SIGNUP_INVALID", "message": "账号用 3–32 位字母、数字或 _ . -"}
    assert _signup(client, org["pos"]["engineer"], username="WANG").json()["code"] == "USERNAME_TAKEN"
    assert _signup(client, org["pos"]["off"], username="other").json()["code"] == "POSITION_NOT_FOUND"


def test_too_many_pending_signups_are_refused(client, set_config, org, monkeypatch):
    from app.modules.org import signup_service

    set_config("auth.self_signup", "on")
    monkeypatch.setattr(signup_service, "MAX_PENDING", 1)
    assert _signup(client, org["pos"]["engineer"]).status_code == 200
    assert _signup(client, org["pos"]["engineer"], username="another").json()["code"] == "SIGNUP_BUSY"


def test_who_sees_which_pending_signups(client, set_config, org, login_as, admin_client, auth_client):
    set_config("auth.self_signup", "on")
    _signup(client, org["pos"]["engineer"], username="eng")
    _signup(client, org["pos"]["manager"], username="mgr", name="赵经理")
    _signup(client, org["pos"]["buyer"], username="buyer", name="钱采购")

    wang = login_as("wang")
    rows = wang.get("/api/signups").json()
    assert [r["username"] for r in rows] == ["eng"]        # 主管：本部门及下级的非管理岗
    assert rows[0]["forAdmin"] is False and rows[0]["currentHeadName"] is None and rows[0]["roleName"] == "售前工程师"
    assert set(rows[0]) == {"id", "displayName", "username", "employeeNo", "positionId", "positionName", "isManager",
                            "departmentId", "departmentName", "roleName", "currentHeadName", "forAdmin", "submittedAt"}
    assert [r["username"] for r in wang.get("/api/signups?all=true").json()] == ["eng"]   # all 只对管理员有用

    assert [r["username"] for r in admin_client.get("/api/signups").json()] == ["mgr", "buyer"]   # 管理岗和没主管可找的
    assert [r["username"] for r in admin_client.get("/api/signups?all=true").json()] == ["eng", "mgr", "buyer"]
    mgr = admin_client.get("/api/signups").json()[0]
    assert mgr["isManager"] is True and mgr["forAdmin"] is True and mgr["currentHeadName"] == "王建国"

    assert auth_client(role="presales").get("/api/signups").json() == []   # 普通员工：没有归他审的
    assert client.get("/api/signups").status_code == 401


def test_head_approves_and_the_account_keeps_the_signup_password(client, set_config, org, login_as, db, audit_rows):
    set_config("auth.self_signup", "on")
    _signup(client, org["pos"]["engineer"], employeeNo="E-7")
    wang = login_as("wang")
    sid = wang.get("/api/signups").json()[0]["id"]
    assert wang.post(f"/api/signups/{sid}/approve", json={"setHead": True}).status_code == 204

    db.expire_all()
    user = db.scalar(select(AppUser).where(AppUser.username == "zhangwei"))
    assert (user.display_name, user.employee_no, user.kind, user.department) == ("张伟", "E-7", "Employee", "售前组")
    assert user.department_id == org["presale"].id and str(user.position_id) == org["pos"]["engineer"]
    assert user.role.code == "presales" and user.must_change_password is False
    assert db.get(Department, org["presale"].id).head_user_id is None      # 不是管理岗，主管说了设也不设
    s = db.scalar(select(Signup))
    assert (s.status, s.user_id, s.reviewed_by_id) == ("Approved", user.id, org["wang"].id)
    assert audit_rows("signup.approve")[0].detail == {"Username": "zhangwei", "position": "售前工程师", "dept": "售前组",
                                                      "madeHead": False}
    assert login_as("zhangwei", "abc12345").profile["roleCode"] == "presales"

    # 处理过的再点一次：不归你审或已处理
    r = wang.post(f"/api/signups/{sid}/approve", json={})
    assert (r.status_code, r.json()["code"]) == (403, "FORBIDDEN_SIGNUP")


def test_out_of_scope_review_is_refused_and_recorded(client, set_config, org, login_as, auth_client, audit_rows):
    set_config("auth.self_signup", "on")
    _signup(client, org["pos"]["manager"], username="mgr")
    _signup(client, org["pos"]["buyer"], username="buyer")
    wang = login_as("wang")
    admin_rows = {r["username"]: r["id"] for r in login_as("admin", "Admin@12345").get("/api/signups").json()}
    for sid in admin_rows.values():      # 管理岗、别的部门：都不归王建国
        r = wang.post(f"/api/signups/{sid}/approve", json={})
        assert (r.status_code, r.json()["code"]) == (403, "FORBIDDEN_SIGNUP")
        assert wang.post(f"/api/signups/{sid}/reject", json={"reason": "不行"}).status_code == 403
    denied = audit_rows("signup.review")
    assert len(denied) == 4 and all(a.result == "Denied" and a.username == "wang" for a in denied)
    assert login_as("li").post(f"/api/signups/{admin_rows['mgr']}/approve", json={}).status_code == 403   # 管理岗连上级主管也不行
    assert auth_client(role="aftersales").post(f"/api/signups/{admin_rows['buyer']}/approve", json={}).status_code == 403


def test_admin_approves_a_manager_and_can_make_him_head(client, set_config, org, admin_client, db):
    set_config("auth.self_signup", "on")
    _signup(client, org["pos"]["manager"], username="mgr", name="赵经理")
    sid = admin_client.get("/api/signups").json()[0]["id"]
    assert admin_client.post(f"/api/signups/{sid}/approve", json={"setHead": True}).status_code == 204
    db.expire_all()
    user = db.scalar(select(AppUser).where(AppUser.username == "mgr"))
    assert db.get(Department, org["sales"].id).head_user_id == user.id


def test_reject_needs_a_reason_and_the_person_can_fix_and_resubmit(client, set_config, org, login_as, db, audit_rows):
    set_config("auth.self_signup", "on")
    _signup(client, org["pos"]["engineer"])
    wang = login_as("wang")
    sid = wang.get("/api/signups").json()[0]["id"]
    r = wang.post(f"/api/signups/{sid}/reject", json={"reason": "  "})
    assert (r.status_code, r.json()["code"]) == (422, "REJECT_REASON_REQUIRED")
    assert wang.post(f"/api/signups/{sid}/reject", json={"reason": "姓名写全名" + "！" * 400}).status_code == 204
    db.expire_all()
    assert len(db.scalar(select(Signup.note))) == 300

    r = client.post("/api/auth/login", json={"username": "zhangwei", "password": "abc12345"})
    assert (r.status_code, r.json()["code"]) == (401, "SIGNUP_REJECTED")
    assert r.json()["message"].startswith("注册没通过：姓名写全名")
    assert r.json()["signup"]["status"] == "Rejected"

    # 用同一个账号名改了重新提交：还是那一条，回到等审批
    r = _signup(client, org["pos"]["buyer"], name="张伟伟", password="newpass99")
    assert r.json()["status"] == "Pending" and r.json()["note"] is None and r.json()["approverName"] == "系统管理员"
    db.expire_all()
    rows = db.scalars(select(Signup)).all()
    assert len(rows) == 1 and str(rows[0].id) == sid and rows[0].reviewed_by_id is None
    assert audit_rows("signup.submit")[-1].detail["resubmit"] is True
    assert client.post("/api/auth/login", json={"username": "zhangwei", "password": "abc12345"}).json()["code"] == "BAD_CREDENTIALS"


def test_approve_fails_cleanly_when_the_name_got_taken_or_the_position_is_gone(client, set_config, org, admin_client,
                                                                             make_user, db):
    set_config("auth.self_signup", "on")
    _signup(client, org["pos"]["buyer"], username="buyer")
    _signup(client, org["pos"]["buyer"], username="buyer2")
    ids = {r["username"]: r["id"] for r in admin_client.get("/api/signups").json()}
    make_user("Buyer")
    r = admin_client.post(f"/api/signups/{ids['buyer']}/approve", json={})
    assert (r.status_code, r.json()["code"]) == (422, "USERNAME_TAKEN")

    db.delete(db.get(Position, db.scalar(select(Position.id).where(Position.name == "采购员"))))
    db.commit()
    row = [r for r in admin_client.get("/api/signups").json() if r["username"] == "buyer2"][0]
    assert row["positionName"] == "（职位已删）" and row["forAdmin"] is True
    assert row["departmentId"] == "00000000-0000-0000-0000-000000000000"
    r = admin_client.post(f"/api/signups/{ids['buyer2']}/approve", json={})
    assert (r.status_code, r.json()["code"]) == (422, "POSITION_NOT_FOUND")
    assert admin_client.post(f"/api/signups/{ids['buyer2']}/reject", json={"reason": "职位没了，重新选"}).status_code == 204


# ── 职位表 ──

def test_positions_crud_and_rules(admin_client, auth_client, org, client, set_config, db):
    assert auth_client(role="presales").get("/api/positions").status_code == 403
    rows = admin_client.get("/api/positions").json()
    assert [r["name"] for r in rows] == ["销售经理", "售前工程师", "停用的", "采购员"]     # 按部门顺序，再按名字
    assert set(rows[0]) == {"id", "name", "departmentId", "departmentName", "isManager", "roleId", "roleName",
                            "isActive", "sortOrder", "members", "pending"}

    roles = {r["code"]: r["id"] for r in admin_client.get("/api/roles").json()}
    body = {"name": " 工艺工程师 ", "departmentId": str(org["presale"].id), "isManager": False,
            "roleId": roles["aftersales"], "isActive": True, "sortOrder": 5}
    made = admin_client.post("/api/positions", json=body).json()
    assert (made["name"], made["departmentName"], made["roleName"], made["sortOrder"], made["members"]) == \
        ("工艺工程师", "售前组", "售后工程师", 5, 0)

    assert admin_client.post("/api/positions", json={**body, "name": "工艺工程师"}).json()["code"] == "POSITION_NAME_TAKEN"
    assert admin_client.post("/api/positions", json={**body, "name": ""}).json()["code"] == "POSITION_NAME"
    assert admin_client.post("/api/positions", json={**body, "name": "长" * 31}).json()["code"] == "POSITION_NAME"
    for code in ("admin", "customer", "hq_reviewer"):
        r = admin_client.post("/api/positions", json={**body, "name": "别的", "roleId": roles[code]})
        assert (r.status_code, r.json()["code"]) == (422, "ROLE_NOT_ALLOWED")
    assert admin_client.post("/api/positions", json={**body, "name": "别的", "departmentId": made["id"]}).json()["code"] == "DEPT_NOT_FOUND"
    assert admin_client.post("/api/positions", json={**body, "name": "别的", "roleId": made["id"]}).json()["code"] == "ROLE_NOT_FOUND"

    # 改：同名检查不算自己；停用后注册页选不到
    upd = admin_client.put(f"/api/positions/{made['id']}", json={**body, "isActive": False, "isManager": True}).json()
    assert upd["isActive"] is False and upd["isManager"] is True
    set_config("auth.self_signup", "on")
    assert "工艺工程师" not in [p["name"] for p in client.get("/api/auth/positions").json()]
    assert admin_client.put("/api/positions/00000000-0000-0000-0000-000000000001", json={**body, "name": "没有的"}).json()["code"] == "POSITION_NOT_FOUND"

    # 删：有人或有等审批的注册用着就不让删
    _signup(client, org["pos"]["engineer"])
    rows = {r["name"]: r for r in admin_client.get("/api/positions").json()}
    assert rows["售前工程师"]["pending"] == 1
    r = admin_client.delete(f"/api/positions/{org['pos']['engineer']}")
    assert (r.status_code, r.json()["code"]) == (422, "POSITION_IN_USE")
    assert "1 个账号或注册" in r.json()["message"]
    assert admin_client.delete(f"/api/positions/{made['id']}").status_code == 204
    assert admin_client.delete(f"/api/positions/{made['id']}").json()["code"] == "POSITION_NOT_FOUND"
