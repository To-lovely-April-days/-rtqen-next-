"""登录、会话、改口令。规则来自老系统 AuthService.cs / SessionGuardMiddleware.cs。"""
import uuid

from sqlalchemy import select

from app.modules.accounts.models import AppUser, UserTerminal
from app.modules.accounts.rules import password_problem
from tests.conftest import ADMIN_PASSWORD, ADMIN_USERNAME, DEFAULT_PASSWORD

PROFILE_KEYS = {"id", "username", "displayName", "roleCode", "roleName", "companyId", "companyName",
                "classifications", "permissions", "customerNo", "driveOnly", "mustChangePassword", "avatar",
                "isHeadquarters"}


def _login(client, username, password, terminal="t-1", **extra):
    return client.post("/api/auth/login", json={"username": username, "password": password,
                                                "terminalId": terminal, **extra})


def test_login_success_returns_token_and_profile(client, audit_rows):
    r = _login(client, ADMIN_USERNAME, ADMIN_PASSWORD, terminalName="Chrome")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"token", "profile", "supersededOther"} and body["supersededOther"] is False
    p = body["profile"]
    assert set(p) == PROFILE_KEYS
    assert p["username"] == "admin" and p["roleCode"] == "admin" and p["roleName"] == "系统管理员"
    assert p["companyName"] == "上海霍桐实验仪器有限公司"
    assert p["classifications"] == ["Confidential", "Internal", "Public"]
    assert "user.manage" in p["permissions"] and "price.manage" in p["permissions"]
    assert p["mustChangePassword"] is False and p["driveOnly"] is False and p["avatar"] is None

    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['token']}"})
    assert me.status_code == 200 and me.json() == p

    row = audit_rows("auth.login")[-1]
    assert row.result == "Success" and row.username == "admin" and row.terminal_id == "t-1"
    assert row.detail == {"supersededOther": False}


def test_login_wrong_password_and_unknown_user(client, audit_rows):
    for username, password in ((ADMIN_USERNAME, "wrong-password"), ("nobody", "whatever1")):
        r = _login(client, username, password)
        assert r.status_code == 401
        assert r.json() == {"code": "BAD_CREDENTIALS", "message": "账号或口令不正确", "signup": None}
    rows = audit_rows("auth.login")
    assert [r.result for r in rows] == ["Denied", "Denied"]
    assert rows[0].user_id is not None and rows[1].user_id is None
    assert rows[1].username == "nobody" and rows[1].detail == {"reason": "BAD_CREDENTIALS"}


def test_login_username_is_exact_match(client):
    assert _login(client, "Admin", ADMIN_PASSWORD).status_code == 401


def test_login_missing_fields_is_422(client):
    r = client.post("/api/auth/login", json={"username": "admin"})
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"


def test_login_terminal_id_falls_back_to_header(app, db, make_user):
    from fastapi.testclient import TestClient

    make_user("hdr")
    c = TestClient(app, headers={"X-Terminal-Id": "from-header"})
    assert c.post("/api/auth/login", json={"username": "hdr", "password": DEFAULT_PASSWORD}).status_code == 200
    assert db.scalar(select(AppUser.active_terminal_id).where(AppUser.username == "hdr")) == "from-header"
    c2 = TestClient(app)
    assert c2.post("/api/auth/login", json={"username": "hdr", "password": DEFAULT_PASSWORD}).status_code == 200
    db.expire_all()
    assert db.scalar(select(AppUser.active_terminal_id).where(AppUser.username == "hdr")) == "unknown"


def test_login_disabled_account(client, make_user, audit_rows):
    make_user("gone", is_active=False)
    r = _login(client, "gone", DEFAULT_PASSWORD)
    assert r.status_code == 401 and r.json()["code"] == "ACCOUNT_DISABLED"
    assert "停用" in r.json()["message"]
    assert audit_rows("auth.login")[-1].detail == {"reason": "ACCOUNT_DISABLED"}
    # 口令不对时不透露账号停没停用
    assert _login(client, "gone", "bad-password").json()["code"] == "BAD_CREDENTIALS"


def test_login_without_role(client, make_user):
    make_user("norole", role=None)
    r = _login(client, "norole", DEFAULT_PASSWORD)
    assert r.status_code == 401 and r.json()["code"] == "NO_ROLE"


def test_second_login_supersedes_first(make_user, login_as, client):
    make_user("wang")
    first = login_as("wang", terminal_id="pc-1")
    assert first.get("/api/auth/me").status_code == 200

    r = _login(client, "wang", DEFAULT_PASSWORD, terminal="pc-2")
    assert r.status_code == 200 and r.json()["supersededOther"] is True

    old = first.get("/api/auth/me")
    assert old.status_code == 401
    assert old.json() == {"code": "SESSION_SUPERSEDED",
                          "message": "你的账号已在其他终端登录，本处会话被终止。同一账号同一时刻只允许一处在线。"}
    # 被顶下线的人带着失效的令牌也能重新登录（登录是匿名接口）
    again = first.post("/api/auth/login", json={"username": "wang", "password": DEFAULT_PASSWORD, "terminalId": "pc-1"})
    assert again.status_code == 200 and again.json()["supersededOther"] is True


def test_relogin_from_same_terminal_is_not_superseding(make_user, login_as, client):
    make_user("same")
    first = login_as("same", terminal_id="pc-1")
    r = _login(client, "same", DEFAULT_PASSWORD, terminal="pc-1")
    assert r.json()["supersededOther"] is False
    # 但会话号换了，旧令牌照样作废
    assert first.get("/api/auth/me").json()["code"] == "SESSION_SUPERSEDED"


def test_logout_ends_session(make_user, login_as, client, audit_rows):
    make_user("out")
    c = login_as("out")
    assert c.post("/api/auth/logout").status_code == 204
    assert c.get("/api/auth/me").json()["code"] == "SESSION_SUPERSEDED"
    assert audit_rows("auth.logout")[-1].username == "out"
    # 退出后再登录，不算顶掉别人
    assert _login(client, "out", DEFAULT_PASSWORD, terminal="other").json()["supersededOther"] is False


def test_no_token_bad_token(client):
    r = client.get("/api/auth/me")
    assert r.status_code == 401 and set(r.json()) == {"code", "message"}
    for header in ("Bearer not.a.token", "Bearer ", "Basic abc"):
        r = client.get("/api/auth/me", headers={"Authorization": header})
        assert r.status_code == 401
    r = client.get("/api/auth/me", headers={"Authorization": "Bearer not.a.token"})
    assert r.json() == {"code": "SESSION_EXPIRED", "message": "令牌无效"}


def test_token_of_deleted_or_disabled_user(app, db, make_user, login_as, admin_client):
    make_user("off1")
    c = login_as("off1")
    user_id = c.profile["id"]
    assert admin_client.post(f"/api/users/{user_id}/deactivate").status_code == 204
    r = c.get("/api/auth/me")
    assert r.status_code == 401 and r.json()["code"] == "ACCOUNT_DISABLED"
    # 恢复以后旧令牌也不能用（会话已经清掉），要重新登录
    assert admin_client.post(f"/api/users/{user_id}/reactivate").status_code == 204
    assert c.get("/api/auth/me").json()["code"] == "SESSION_SUPERSEDED"
    assert login_as("off1").get("/api/auth/me").status_code == 200


def test_role_removed_after_login_expires_session(db, make_user, login_as):
    make_user("r0")
    c = login_as("r0")
    user = db.scalar(select(AppUser).where(AppUser.username == "r0"))
    user.role_id = None
    db.commit()
    r = c.get("/api/auth/me")
    assert r.status_code == 401 and r.json()["code"] == "SESSION_EXPIRED"


def test_forced_password_change_flow(make_user, login_as, admin_client, audit_rows):
    make_user("newbie", must_change_password=True, role="admin")
    c = login_as("newbie")
    assert c.profile["mustChangePassword"] is True

    # 改之前只放行：看自己、改口令、退出
    assert c.get("/api/auth/me").status_code == 200
    blocked = c.get("/api/users")
    assert blocked.status_code == 403
    assert blocked.json() == {"code": "PASSWORD_CHANGE_REQUIRED", "message": "请先改掉默认口令"}

    def change(old, new):
        return c.post("/api/auth/change-password", json={"oldPassword": old, "newPassword": new})

    r = change("not-the-old-one", "Newpass123")
    assert r.status_code == 422 and r.json() == {"code": "PASSWORD_WRONG", "message": "原口令不对"}
    for weak, words in (("short1", "至少 8 位"), ("allletters", "字母也要有数字"), ("12345678", "字母也要有数字"),
                        (DEFAULT_PASSWORD, "不能和原来的一样"), ("xxNewbie123", "不要带账号名"),
                        ("a1" * 65, "太长")):
        r = change(DEFAULT_PASSWORD, weak)
        assert r.status_code == 422 and r.json()["code"] == "PASSWORD_WEAK" and words in r.json()["message"], weak

    r = change(DEFAULT_PASSWORD, "Brand-new-9")
    assert r.status_code == 200
    assert r.json()["mustChangePassword"] is False and r.json()["username"] == "newbie"
    assert c.get("/api/users").status_code == 200          # 同一个令牌，马上能用
    assert audit_rows("auth.change_password")[-1].username == "newbie"

    # 改过以后就不能再自己改了（没有自助改密）
    r = change("Brand-new-9", "Another-pass-1")
    assert r.status_code == 403 and r.json()["code"] == "PASSWORD_CHANGE_NOT_ALLOWED"
    assert login_as("newbie", "Brand-new-9").get("/api/auth/me").status_code == 200


def test_must_change_path_check_is_by_segment(make_user, login_as):
    from app.core.deps import must_change_allowed

    assert must_change_allowed("/api/auth/me") and must_change_allowed("/api/auth/logout")
    assert must_change_allowed("/api/auth/change-password") and must_change_allowed("/api/auth/me/x")
    assert not must_change_allowed("/api/auth/meow") and not must_change_allowed("/api/users")
    make_user("mc", must_change_password=True)
    c = login_as("mc")
    assert c.post("/api/auth/logout").status_code == 204


def test_password_rules():
    assert password_problem("Abcdef12", "old", "zhang") is None
    assert password_problem(None, None, "zhang") == "新口令至少 8 位"
    assert password_problem("Abcdefgh", None, "zhang") == "新口令要有字母也要有数字"
    assert password_problem("zhANG-2026", None, "zhang") == "新口令里不要带账号名"
    assert password_problem("口令口令口令123", None, "zhang") is None      # 汉字算字母


def test_terminal_binding(app, db, make_user, login_as, admin_client, client):
    user = make_user("bound")
    r = admin_client.post(f"/api/users/{user.id}/terminals", json={"terminalId": "desk-1", "name": "办公室电脑"})
    assert r.status_code == 204

    r = _login(client, "bound", DEFAULT_PASSWORD, terminal="laptop-9")
    assert r.status_code == 401 and r.json()["code"] == "TERMINAL_UNBOUND"
    assert _login(client, "bound", DEFAULT_PASSWORD, terminal="desk-1").status_code == 200
    binding = db.scalar(select(UserTerminal).where(UserTerminal.user_id == user.id))
    assert binding.last_seen_at is not None

    # 再绑同一个终端只是改名，不会多出一条
    admin_client.post(f"/api/users/{user.id}/terminals", json={"terminalId": "desk-1", "name": "新名字"})
    db.expire_all()
    assert len(db.scalars(select(UserTerminal).where(UserTerminal.user_id == user.id)).all()) == 1

    assert admin_client.delete(f"/api/users/terminals/{binding.id}").status_code == 204
    assert _login(client, "bound", DEFAULT_PASSWORD, terminal="laptop-9").status_code == 200   # 解绑后哪都能登
    assert admin_client.delete(f"/api/users/terminals/{uuid.uuid4()}").json()["code"] == "BINDING_NOT_FOUND"


def test_customer_account_ignores_terminal_binding(db, make_user, client):
    user = make_user("cust", role="customer", kind="Customer")
    db.add(UserTerminal(user_id=user.id, terminal_id="x", name="x"))
    db.commit()
    assert _login(client, "cust", DEFAULT_PASSWORD, terminal="anything").status_code == 200


def test_login_reports_pending_signup_only_via_hook(client):
    from app.modules.accounts import service

    def lookup(db, username, password):
        if username == "applicant" and password == "Signup-pass1":
            return {"status": "Pending", "approverName": "王主管", "note": None}
        if username == "rejected" and password == "Signup-pass1":
            return {"status": "Rejected", "approverName": "王主管", "note": "工号不对"}
        return None

    before = service._signup_lookup                    # 用完放回原来登记的那个（组织那块登记的），不要清成 None
    service.register_signup_lookup(lookup)
    try:
        r = _login(client, "applicant", "Signup-pass1")
        assert r.status_code == 401 and r.json()["code"] == "SIGNUP_PENDING"
        assert r.json()["message"] == "注册还在等王主管审批，通过后就能登录"
        assert r.json()["signup"]["status"] == "Pending"
        r = _login(client, "rejected", "Signup-pass1")
        assert r.json()["code"] == "SIGNUP_REJECTED" and r.json()["message"] == "注册没通过：工号不对"
        # 口令对不上：和没这个账号一个样
        assert _login(client, "applicant", "guess-guess1").json()["code"] == "BAD_CREDENTIALS"
    finally:
        service.register_signup_lookup(before)


def test_jwt_lifetime_follows_runtime_config(make_user, client, set_config):
    import time

    import jwt as pyjwt

    make_user("life")
    set_config("auth.jwt_lifetime_minutes", "5")
    token = _login(client, "life", DEFAULT_PASSWORD).json()["token"]
    exp = pyjwt.decode(token, options={"verify_signature": False})["exp"]
    assert 4 * 60 <= exp - time.time() <= 5 * 60 + 1
