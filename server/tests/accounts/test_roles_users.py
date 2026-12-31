"""角色和用户管理。规则来自老系统 UserAdminService.cs（含里面的 RoleService）。"""
import uuid

from sqlalchemy import select

from app.core.security import verify_password
from app.modules.accounts.models import AppUser, AuditLog, Role
from tests.conftest import DEFAULT_PASSWORD


# ── 初始数据 ──

def test_seed_roles_admin_and_company(db):
    roles = {r.code: r for r in db.scalars(select(Role)).all()}
    assert set(roles) == {"presales", "aftersales", "customer", "admin", "hq_reviewer", "purchasing"}
    assert all(r.is_system for r in roles.values())
    assert roles["presales"].name == "售前工程师" and roles["purchasing"].name == "采购"
    assert roles["aftersales"].classifications == ["Internal", "Public"]
    assert roles["customer"].permissions == ["qa.public", "customer.self"]
    assert roles["admin"].permissions == [
        "corpus.manage", "kb.manage", "meta.manage", "template.manage", "user.manage", "system.config",
        "audit.read", "corpus.upload", "qa.internal", "qa.public", "price.view", "price.manage"]
    admin = db.scalar(select(AppUser).where(AppUser.username == "admin"))
    assert admin.display_name == "系统管理员" and admin.role.code == "admin" and admin.kind == "Employee"
    assert admin.must_change_password is False and admin.company.code == "HT"
    assert admin.company.short_name == "上海霍桐"


def test_seed_runs_again_without_duplicating(app, db):
    from app.main import run_seeds

    run_seeds()
    assert len(db.scalars(select(Role)).all()) == 6
    assert len(db.scalars(select(AppUser)).all()) == 1


def test_seed_does_not_undo_admin_edits(app, db):
    from app.main import run_seeds

    admin = db.scalar(select(Role).where(Role.code == "admin"))
    admin.permissions = [p for p in admin.permissions if not p.startswith("price.")]
    db.commit()
    run_seeds()
    db.expire_all()
    assert "price.view" not in db.scalar(select(Role).where(Role.code == "admin")).permissions


# ── 角色 ──

def test_list_roles_shape_and_order(admin_client):
    rows = admin_client.get("/api/roles").json()
    assert [r["code"] for r in rows] == sorted(r["code"] for r in rows)
    assert set(rows[0]) == {"id", "code", "name", "classifications", "permissions", "isSystem"}
    presales = next(r for r in rows if r["code"] == "presales")
    assert presales["classifications"] == ["Confidential", "Internal", "Public"] and presales["isSystem"] is True


def test_create_and_update_role(admin_client, db, audit_rows):
    body = {"code": "designer", "name": "设计工程师", "classifications": ["Internal", "Public"],
            "permissions": ["qa.internal", "corpus.upload"]}
    r = admin_client.post("/api/roles", json=body)
    assert r.status_code == 200 and set(r.json()) == {"id"}
    role_id = r.json()["id"]
    created = next(x for x in admin_client.get("/api/roles").json() if x["id"] == role_id)
    assert created == {"id": role_id, **body, "isSystem": False}
    log = audit_rows("role.create")[-1]
    assert log.target_type == "role" and log.target_id == role_id and log.username == "admin"

    body2 = {"code": "designer2", "name": "设计", "classifications": ["Public"], "permissions": ["qa.public"]}
    assert admin_client.put(f"/api/roles/{role_id}", json=body2).status_code == 204
    updated = next(x for x in admin_client.get("/api/roles").json() if x["id"] == role_id)
    assert updated == {"id": role_id, **body2, "isSystem": False}
    assert audit_rows("role.update")[-1].target_id == role_id


def test_role_validations(admin_client):
    def post(**kw):
        body = {"code": "okcode", "name": "名字", "classifications": ["Public"], "permissions": []}
        body.update(kw)
        return admin_client.post("/api/roles", json=body)

    for name in ("", "   ", None):
        r = post(name=name)
        assert r.status_code == 422 and r.json()["code"] == "ROLE_NAME_REQUIRED"
    for code in ("", "A", "Abc", "1abc", "a", "has-dash", "has space", "a" * 33, "中文", "abc\n", None):
        r = post(code=code)
        assert r.status_code == 422 and r.json()["code"] == "ROLE_CODE_INVALID", repr(code)
    for code in ("ab", "a_1", "a" * 32):
        assert post(code=code).status_code == 200, code

    r = post(code="perm_x", permissions=["qa.internal", "no.such", "typo.key"])
    assert r.status_code == 422 and r.json() == {"code": "ROLE_PERMISSION_UNKNOWN",
                                                  "message": "未知的功能权限：no.such、typo.key"}
    assert post(code="cls_x", classifications=["Secret"]).status_code == 422

    r = post(code="presales")
    assert r.status_code == 422 and r.json() == {"code": "ROLE_CODE_TAKEN", "message": "角色代码 presales 已存在"}


def test_system_role_code_cannot_change_but_mapping_can(admin_client):
    presales = next(r for r in admin_client.get("/api/roles").json() if r["code"] == "presales")
    body = {"code": "presales_new", "name": presales["name"], "classifications": presales["classifications"],
            "permissions": presales["permissions"]}
    r = admin_client.put(f"/api/roles/{presales['id']}", json=body)
    assert r.status_code == 422 and r.json()["code"] == "SYSTEM_ROLE_CODE"

    body.update(code="presales", classifications=["Internal", "Public"], permissions=["qa.internal"])
    assert admin_client.put(f"/api/roles/{presales['id']}", json=body).status_code == 204
    again = next(r for r in admin_client.get("/api/roles").json() if r["code"] == "presales")
    assert again["classifications"] == ["Internal", "Public"] and again["permissions"] == ["qa.internal"]

    r = admin_client.put(f"/api/roles/{uuid.uuid4()}", json=body)
    assert r.status_code == 422 and r.json()["code"] == "ROLE_NOT_FOUND"


def test_cannot_remove_last_user_manager(admin_client, make_user):
    admin = next(r for r in admin_client.get("/api/roles").json() if r["code"] == "admin")
    without = {"code": "admin", "name": admin["name"], "classifications": admin["classifications"],
               "permissions": [p for p in admin["permissions"] if p != "user.manage"]}
    r = admin_client.put(f"/api/roles/{admin['id']}", json=without)
    assert r.status_code == 422 and r.json()["code"] == "ROLE_LAST_USER_MANAGER"

    # 别的角色有这项权限、但没有在用的人：还是不行
    stopped = make_user("mgr_off", permissions=["user.manage"], is_active=False)
    assert admin_client.put(f"/api/roles/{admin['id']}", json=without).status_code == 422
    assert stopped.is_active is False

    # 有另一个在用的账号能管用户了，才放行
    make_user("mgr_on", permissions=["user.manage"])
    assert admin_client.put(f"/api/roles/{admin['id']}", json=without).status_code == 204
    # 改完马上生效：管理员自己也管不了用户了
    assert admin_client.get("/api/users").status_code == 403


# ── 用户 ──

def _role_id(client, code):
    return next(r["id"] for r in client.get("/api/roles").json() if r["code"] == code)


def test_list_users_shape(admin_client, make_user):
    make_user("b_user", role="aftersales", department="售后部", employee_no="E01",
              avatar_url="https://static.dingtalk.com/a.png")
    make_user("a_gone", is_active=False)
    rows = admin_client.get("/api/users").json()
    assert [u["username"] for u in rows] == ["a_gone", "admin", "b_user"]
    assert set(rows[0]) == {"id", "username", "displayName", "employeeNo", "department", "roleCode", "roleName",
                            "companyName", "kind", "customerNo", "isActive", "lastLoginAt", "createdAt",
                            "departmentId", "avatar"}
    b = rows[2]
    assert b["roleCode"] == "aftersales" and b["roleName"] == "售后工程师" and b["department"] == "售后部"
    assert b["kind"] == "Employee" and b["isActive"] is True and b["lastLoginAt"] is None
    assert b["avatar"].startswith("/api/avatars/") and b["createdAt"].endswith("+00:00")
    assert rows[1]["lastLoginAt"] is not None       # 管理员刚登录过

    active = admin_client.get("/api/users?includeInactive=false").json()
    assert [u["username"] for u in active] == ["admin", "b_user"]


def test_create_user_and_login(admin_client, login_as, db, audit_rows):
    role_id = _role_id(admin_client, "presales")
    body = {"username": "li.si", "displayName": "李四", "initialPassword": "Init-pass1", "roleId": role_id,
            "companyId": admin_client.profile["companyId"], "kind": "Employee", "employeeNo": None,
            "department": None, "customerNo": None}
    r = admin_client.post("/api/users", json=body)
    assert r.status_code == 200 and set(r.json()) == {"id"}
    user = db.get(AppUser, uuid.UUID(r.json()["id"]))
    assert user.display_name == "李四" and user.must_change_password is False and user.is_active
    log = audit_rows("user.create")[-1]
    assert log.target_type == "app_user" and log.target_id == r.json()["id"] and log.username == "admin"

    c = login_as("li.si", "Init-pass1")
    assert c.profile["roleCode"] == "presales" and c.profile["displayName"] == "李四"

    r = admin_client.post("/api/users", json=body)
    assert r.status_code == 422 and r.json() == {"code": "USERNAME_TAKEN", "message": "账号 li.si 已存在"}


def test_create_user_rules(admin_client):
    base = {"username": "c1", "displayName": "客户甲", "initialPassword": "x", "roleId": _role_id(admin_client, "customer")}
    r = admin_client.post("/api/users", json={**base, "kind": "Customer", "customerNo": "  "})
    assert r.status_code == 422 and r.json()["code"] == "CUSTOMER_NO_REQUIRED"
    assert admin_client.post("/api/users", json={**base, "kind": "Customer", "customerNo": "C-9"}).status_code == 200
    # 公司不给就用操作人的公司；初始口令不查强度（和老系统一样）
    assert admin_client.post("/api/users", json={**base, "username": "c2", "roleId": None}).status_code == 200
    r = admin_client.post("/api/users", json={**base, "username": "c3", "roleId": str(uuid.uuid4())})
    assert r.status_code == 422 and r.json()["code"] == "ROLE_NOT_FOUND"
    r = admin_client.post("/api/users", json={**base, "username": "c4", "kind": "Robot"})
    assert r.status_code == 422
    assert admin_client.post("/api/users", json={"username": "c5"}).json()["code"] == "VALIDATION_ERROR"


def test_assign_role_ends_old_session(admin_client, make_user, login_as, audit_rows):
    user = make_user("mover", role="aftersales")
    c = login_as("mover")
    presales = _role_id(admin_client, "presales")
    assert admin_client.post(f"/api/users/{user.id}/role", json={"roleId": presales}).status_code == 204
    assert c.get("/api/auth/me").json()["code"] == "SESSION_SUPERSEDED"      # 旧会话马上作废
    assert login_as("mover").profile["roleCode"] == "presales"
    detail = audit_rows("user.assign_role")[-1].detail
    assert detail["to"] == presales and detail["roleCode"] == "presales" and detail["from"]

    r = admin_client.post(f"/api/users/{user.id}/role", json={"roleId": str(uuid.uuid4())})
    assert r.status_code == 422 and r.json()["code"] == "ROLE_NOT_FOUND"
    r = admin_client.post(f"/api/users/{uuid.uuid4()}/role", json={"roleId": presales})
    assert r.status_code == 422 and r.json() == {"code": "USER_NOT_FOUND", "message": "用户不存在"}


def test_deactivate_and_reactivate(admin_client, make_user, login_as, client, db):
    user = make_user("leaver")
    c = login_as("leaver")
    assert admin_client.post(f"/api/users/{user.id}/deactivate").status_code == 204
    assert c.get("/api/auth/me").json()["code"] == "ACCOUNT_DISABLED"
    r = client.post("/api/auth/login", json={"username": "leaver", "password": DEFAULT_PASSWORD})
    assert r.status_code == 401 and r.json()["code"] == "ACCOUNT_DISABLED"
    row = db.get(AppUser, user.id)
    assert row.is_active is False and row.deactivated_at is not None and row.active_session_id is None

    assert admin_client.post(f"/api/users/{user.id}/reactivate").status_code == 204
    db.expire_all()
    assert db.get(AppUser, user.id).deactivated_at is None
    assert login_as("leaver").get("/api/auth/me").status_code == 200

    me = admin_client.profile["id"]
    r = admin_client.post(f"/api/users/{me}/deactivate")
    assert r.status_code == 422 and r.json() == {"code": "SELF_DEACTIVATE", "message": "不能停用自己的账号"}
    assert admin_client.get("/api/auth/me").status_code == 200


def test_deactivate_batch(admin_client, make_user, audit_rows):
    a, b = make_user("ba"), make_user("bb")
    already = make_user("bc", is_active=False)
    ids = [str(a.id), str(b.id), str(already.id), str(uuid.uuid4())]
    r = admin_client.post("/api/users/deactivate-batch", json={"userIds": ids})
    assert r.status_code == 200 and r.json() == {"deactivated": 2}     # 只数这次真停用的
    rows = audit_rows("user.deactivate")
    assert {x.target_id for x in rows} == {str(a.id), str(b.id)} and all(x.detail == {"batch": True} for x in rows)

    r = admin_client.post("/api/users/deactivate-batch", json={"userIds": [admin_client.profile["id"], str(a.id)]})
    assert r.status_code == 422 and r.json() == {"code": "SELF_DEACTIVATE", "message": "批量停用名单里不能包含自己"}
    assert admin_client.post("/api/users/deactivate-batch", json={"userIds": []}).json() == {"deactivated": 0}


def test_reset_password(admin_client, make_user, login_as, client, db, audit_rows):
    user = make_user("forgot")
    c = login_as("forgot")
    r = admin_client.post(f"/api/users/{user.id}/reset-password", json={"newPassword": "short"})
    assert r.status_code == 422 and r.json() == {"code": "PASSWORD_TOO_SHORT", "message": "口令至少 8 位"}

    # 重置只查长度（和老系统一样）
    assert admin_client.post(f"/api/users/{user.id}/reset-password", json={"newPassword": "12345678"}).status_code == 204
    assert c.get("/api/auth/me").json()["code"] == "SESSION_SUPERSEDED"       # 旧会话作废
    row = db.get(AppUser, user.id)
    assert verify_password("12345678", row.password_hash) and row.must_change_password is True
    assert row.password_reset_at is not None and str(row.password_reset_by) == admin_client.profile["id"]
    assert audit_rows("user.reset_password")[-1].target_id == str(user.id)

    assert client.post("/api/auth/login", json={"username": "forgot", "password": DEFAULT_PASSWORD}).status_code == 401
    c2 = login_as("forgot", "12345678")
    assert c2.profile["mustChangePassword"] is True            # 登录后先改口令
    assert c2.post("/api/auth/change-password",
                   json={"oldPassword": "12345678", "newPassword": "Mine-again-7"}).status_code == 200


def test_login_cannot_revive_session_after_concurrent_reset(app, db, make_user, client, monkeypatch):
    """管理员在「读账号 → 发令牌」中间重置了口令：这次登录要失败，不能把刚作废的会话救活。"""
    from app.core import db as core_db
    from app.core.security import hash_password
    from app.modules.accounts import service

    user = make_user("racer")
    real_verify = service.verify_password

    def verify_then_admin_resets(password, stored):
        ok = real_verify(password, stored)
        with core_db.session_scope() as s:          # 另一个连接上，管理员这时重置了口令
            s.get(AppUser, user.id).password_hash = hash_password("Reset-by-admin1")
        return ok

    monkeypatch.setattr(service, "verify_password", verify_then_admin_resets)
    r = client.post("/api/auth/login", json={"username": "racer", "password": DEFAULT_PASSWORD})
    assert r.status_code == 401
    assert r.json()["code"] == "BAD_CREDENTIALS" and r.json()["message"] == "账号状态刚发生变化，请重试或联系管理员"
    assert db.get(AppUser, user.id).active_session_id is None


def test_export_user_audit_csv(admin_client, make_user, login_as, db, audit_rows):
    user = make_user("csvuser")
    login_as("csvuser", terminal_id="=cmd|calc")       # 终端号是客户端给的，可能被人塞公式
    r = admin_client.get(f"/api/users/{user.id}/audit-export")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert f"audit-{user.id.hex}.csv" in r.headers["content-disposition"]
    assert r.content.startswith(b"\xef\xbb\xbf")
    lines = r.content[3:].decode("utf-8").splitlines()
    assert lines[0] == "id,at,username,action,target_type,target_id,result,ip,terminal_id,detail"
    assert len(lines) == 2 and '"auth.login"' in lines[1] and ',Success,' in lines[1]
    assert "\"'=cmd|calc\"" in lines[1]                 # 前面垫了单引号，表格软件不会当公式
    assert '"{""supersededOther"": false}"' in lines[1]

    exported = audit_rows("user.export_audit")[-1]
    assert exported.username == "admin" and exported.target_id == str(user.id) and exported.detail["rows"] == 1

    r = admin_client.get(f"/api/users/{user.id}/audit-export", params={"from": "2999-01-01T00:00:00Z"})
    assert len(r.content[3:].decode().splitlines()) == 1


def test_all_user_and_role_endpoints_need_user_manage(auth_client):
    c = auth_client(role="aftersales")
    uid = uuid.uuid4()
    calls = [("get", "/api/roles", None), ("post", "/api/roles", {"code": "ab", "name": "x"}),
             ("put", f"/api/roles/{uid}", {"code": "ab", "name": "x"}), ("get", "/api/users", None),
             ("post", "/api/users", {"username": "u", "displayName": "u", "initialPassword": "p"}),
             ("post", f"/api/users/{uid}/role", {"roleId": str(uid)}),
             ("post", "/api/users/deactivate-batch", {"userIds": []}),
             ("post", f"/api/users/{uid}/deactivate", None), ("post", f"/api/users/{uid}/reactivate", None),
             ("post", f"/api/users/{uid}/reset-password", {"newPassword": "12345678"}),
             ("get", f"/api/users/{uid}/audit-export", None),
             ("post", f"/api/users/{uid}/terminals", {"terminalId": "t", "name": "n"}),
             ("delete", f"/api/users/terminals/{uid}", None)]
    for method, path, body in calls:
        r = c.request(method.upper(), path, json=body)
        assert r.status_code == 403 and r.json()["code"] == "FORBIDDEN", (method, path)


def test_audit_log_is_not_lost_when_request_fails(admin_client, audit_rows):
    before = len(audit_rows())
    admin_client.post("/api/users", json={"username": "admin", "displayName": "重名", "initialPassword": "x"})
    assert len(audit_rows()) == before      # 规则不满足：没建账号，也没有 user.create 记录
    assert isinstance(audit_rows()[0], AuditLog)


def test_roles_with_retired_permissions_still_work(admin_client, db, make_user, login_as):
    """老库的角色里可能还带着「出文档」「报价合同」：照样登录、照样能看能存，只是不再出现这两项。"""
    assert "generate" not in " ".join(p for r in db.scalars(select(Role)).all() for p in r.permissions)
    user = make_user("oldrole", permissions=["qa.internal", "generate.doc", "translate", "generate.contract"])
    c = login_as("oldrole")
    assert c.profile["permissions"] == ["qa.internal", "translate"]
    assert c.get("/api/auth/me").json()["permissions"] == ["qa.internal", "translate"]
    row = next(r for r in admin_client.get("/api/roles").json() if r["id"] == str(user.role_id))
    assert row["permissions"] == ["qa.internal", "translate"]

    # 开着旧页面的人把两个旧键一起存回来：不报错，存的时候丢掉
    body = {"code": row["code"], "name": "改名", "classifications": row["classifications"],
            "permissions": ["qa.internal", "generate.doc", "generate.contract"]}
    assert admin_client.put(f"/api/roles/{row['id']}", json=body).status_code == 204
    db.expire_all()
    assert db.get(Role, user.role_id).permissions == ["qa.internal"]
    assert admin_client.post("/api/roles", json={**body, "code": "copy_1"}).status_code == 200


def test_audit_csv_is_in_beijing_time():
    from datetime import datetime, timezone

    from app.modules.accounts.service import audit_csv

    row = AuditLog(id=7, at=datetime(2026, 12, 31, 16, 5, 9, tzinfo=timezone.utc), username="u", action="auth.login",
                   result="Success")
    assert audit_csv([row]).decode("utf-8-sig").splitlines()[1].startswith("7,2027-01-01 00:05:09,")
