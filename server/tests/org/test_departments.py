"""组织架构树的接口：建、改名、挪、设主管、删、调人。"""
from sqlalchemy import select

from app.modules.accounts.models import AppUser, Department


def _create(c, name, parent=None):
    r = c.post("/api/departments", json={"name": name, "parentId": parent})
    assert r.status_code == 200, r.text
    return r.json()


def test_only_user_managers_can_touch_the_tree(auth_client, client, audit_rows):
    assert client.get("/api/departments").status_code == 401
    c = auth_client(role="presales")
    assert c.get("/api/departments").status_code == 403
    assert c.post("/api/departments", json={"name": "x"}).status_code == 403
    assert audit_rows("authz.denied")


def test_create_and_list_with_order_heads_and_member_counts(admin_client, make_user, audit_rows):
    sales = _create(admin_client, " 销售中心 ")
    assert sales == {"id": sales["id"], "name": "销售中心", "parentId": None, "headUserId": None, "headName": None,
                     "sortOrder": 0, "memberCount": 0}
    pre = _create(admin_client, "售前部", sales["id"])
    after = _create(admin_client, "售后部", sales["id"])
    other = _create(admin_client, "综合部")
    assert (pre["sortOrder"], after["sortOrder"], other["sortOrder"]) == (0, 1, 1)   # 同一上级下往后排

    wang = make_user("wang", display_name="王建国")
    gone = make_user("gone", is_active=False)
    assert admin_client.put(f"/api/departments/{pre['id']}/head", json={"userId": str(wang.id)}).status_code == 204
    assert admin_client.put(f"/api/departments/members/{gone.id}", json={"departmentId": pre["id"]}).status_code == 204

    rows = {r["name"]: r for r in admin_client.get("/api/departments").json()}
    assert rows["售前部"]["headUserId"] == str(wang.id)
    assert rows["售前部"]["headName"] == "王建国"
    assert rows["售前部"]["memberCount"] == 1          # 主管本人也归到这个部门；停用的不算
    assert rows["售前部"]["parentId"] == sales["id"]
    assert [a.action for a in audit_rows(username="admin") if a.action.startswith("dept.")] == \
        ["dept.create"] * 4 + ["dept.set_head"]

    r = admin_client.post("/api/departments", json={"name": "  "})
    assert (r.status_code, r.json()["code"]) == (422, "DEPT_NAME_REQUIRED")
    r = admin_client.post("/api/departments", json={"name": "x", "parentId": "00000000-0000-0000-0000-000000000001"})
    assert (r.status_code, r.json()["code"]) == (422, "DEPT_NOT_FOUND")


def test_rename_and_move_and_no_cycles(admin_client):
    sales = _create(admin_client, "销售中心")
    pre = _create(admin_client, "售前部", sales["id"])
    east = _create(admin_client, "华东组", pre["id"])

    assert admin_client.put(f"/api/departments/{pre['id']}", json={"name": "售前一部"}).status_code == 204
    rows = {r["id"]: r for r in admin_client.get("/api/departments").json()}
    assert rows[pre["id"]]["name"] == "售前一部" and rows[pre["id"]]["parentId"] == sales["id"]   # 没说挪就不挪

    r = admin_client.put(f"/api/departments/{pre['id']}", json={"parentId": east["id"], "moveParent": True})
    assert (r.status_code, r.json()["code"]) == (422, "DEPT_CYCLE")
    r = admin_client.put(f"/api/departments/{pre['id']}", json={"name": "改了", "parentId": pre["id"], "moveParent": True})
    assert r.json()["code"] == "DEPT_CYCLE"
    rows = {r["id"]: r for r in admin_client.get("/api/departments").json()}
    assert rows[pre["id"]]["name"] == "售前一部"       # 挪不成时名字也不改

    assert admin_client.put(f"/api/departments/{east['id']}", json={"parentId": None, "moveParent": True}).status_code == 204
    rows = {r["id"]: r for r in admin_client.get("/api/departments").json()}
    assert rows[east["id"]]["parentId"] is None

    r = admin_client.put(f"/api/departments/{pre['id']}", json={"name": " "})
    assert r.json()["code"] == "DEPT_NAME_REQUIRED"
    r = admin_client.put("/api/departments/00000000-0000-0000-0000-000000000001", json={"name": "x"})
    assert r.json()["code"] == "DEPT_NOT_FOUND"


def test_head_must_be_an_employee_of_this_company(admin_client, make_user, db):
    pre = _create(admin_client, "售前部")
    customer = make_user("cust", role="customer", kind="Customer")
    r = admin_client.put(f"/api/departments/{pre['id']}/head", json={"userId": str(customer.id)})
    assert (r.status_code, r.json()["code"]) == (422, "USER_NOT_FOUND")

    wang = make_user("wang")
    admin_client.put(f"/api/departments/{pre['id']}/head", json={"userId": str(wang.id)})
    assert admin_client.put(f"/api/departments/{pre['id']}/head", json={"userId": None}).status_code == 204
    db.expire_all()
    assert db.scalar(select(Department.head_user_id).where(Department.name == "售前部")) is None
    assert str(db.get(AppUser, wang.id).department_id) == pre["id"]       # 撤了主管人还在部门里


def test_moving_a_head_out_frees_the_head_seat(admin_client, make_user, db):
    pre = _create(admin_client, "售前部")
    after = _create(admin_client, "售后部")
    wang = make_user("wang")
    admin_client.put(f"/api/departments/{pre['id']}/head", json={"userId": str(wang.id)})

    # 调到自己当主管的部门：主管位置不动
    admin_client.put(f"/api/departments/members/{wang.id}", json={"departmentId": pre["id"]})
    db.expire_all()
    assert db.scalar(select(Department.head_user_id).where(Department.name == "售前部")) == wang.id

    assert admin_client.put(f"/api/departments/members/{wang.id}", json={"departmentId": after["id"]}).status_code == 204
    db.expire_all()
    assert db.scalar(select(Department.head_user_id).where(Department.name == "售前部")) is None
    assert str(db.get(AppUser, wang.id).department_id) == after["id"]

    assert admin_client.put(f"/api/departments/members/{wang.id}", json={"departmentId": None}).status_code == 204
    db.expire_all()
    assert db.get(AppUser, wang.id).department_id is None

    r = admin_client.put("/api/departments/members/00000000-0000-0000-0000-000000000001", json={"departmentId": None})
    assert r.json()["code"] == "USER_NOT_FOUND"
    r = admin_client.put(f"/api/departments/members/{wang.id}", json={"departmentId": "00000000-0000-0000-0000-000000000001"})
    assert r.json()["code"] == "DEPT_NOT_FOUND"


def test_delete_is_blocked_while_it_has_children_or_members(admin_client, make_user, audit_rows):
    sales = _create(admin_client, "销售中心")
    pre = _create(admin_client, "售前部", sales["id"])
    wang = make_user("wang")
    admin_client.put(f"/api/departments/members/{wang.id}", json={"departmentId": pre["id"]})

    r = admin_client.delete(f"/api/departments/{sales['id']}")
    assert (r.status_code, r.json()["code"]) == (422, "DEPT_HAS_CHILDREN")
    r = admin_client.delete(f"/api/departments/{pre['id']}")
    assert (r.status_code, r.json()["code"]) == (422, "DEPT_HAS_MEMBERS")

    admin_client.put(f"/api/departments/members/{wang.id}", json={"departmentId": None})
    assert admin_client.delete(f"/api/departments/{pre['id']}").status_code == 204
    assert admin_client.delete(f"/api/departments/{sales['id']}").status_code == 204
    assert admin_client.get("/api/departments").json() == []
    assert audit_rows("dept.delete")[0].detail == {"Name": "售前部"}
