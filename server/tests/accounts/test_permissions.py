"""权限检查、越权留痕、只开资料夹。"""
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient

from app.core.deps import CurrentUser, current_user, require_any_permission, require_permission
from app.modules.accounts.permissions import ALL_PERMISSIONS, PermissionKeys
from app.modules.accounts.rules import DRIVE_ONLY_KEPT, avatar_path, drive_only_applies, drive_only_filter


def test_permission_keys_match_old_system():
    assert ALL_PERMISSIONS == {
        "qa.internal", "qa.public", "project.search", "generate.doc", "generate.contract", "translate",
        "case.write", "case.read", "case.review", "ticket.handle", "customer.self", "corpus.manage",
        "corpus.upload", "kb.manage", "meta.manage", "template.manage", "user.manage", "system.config",
        "audit.read", "price.view", "price.manage",
    }


def test_permission_denied_is_403_and_audited(auth_client, audit_rows):
    c = auth_client(role="presales")
    r = c.get("/api/users")
    assert r.status_code == 403
    assert r.json() == {"code": "FORBIDDEN", "message": "你的角色没有这项功能的权限。本次请求已被记录。"}

    rows = audit_rows("authz.denied")
    assert len(rows) == 1
    row = rows[0]
    assert row.result == "Denied" and row.user_id == c.user.id and row.username == c.user.username
    assert row.company_id == c.user.company_id and row.terminal_id == c.terminal_id
    assert row.detail == {"permission": "user.manage", "path": "/api/users", "method": "GET"}

    assert c.post("/api/roles", json={"code": "x1", "name": "x"}).status_code == 403
    assert audit_rows("authz.denied")[-1].detail["method"] == "POST"


def test_role_change_takes_effect_without_new_token(db, auth_client):
    from app.modules.accounts.models import Role

    c = auth_client(permissions=["qa.internal"])
    assert c.get("/api/roles").status_code == 403
    role = db.get(Role, c.user.role_id)
    role.permissions = ["qa.internal", "user.manage"]
    db.commit()
    assert c.get("/api/roles").status_code == 200       # 同一个令牌，下一个请求就按新权限算


def test_current_user_fields(app, auth_client, db):
    from app.modules.accounts.models import AppUser

    r = APIRouter()

    @r.get("/t/whoami")
    def whoami(me: CurrentUser = Depends(current_user)):
        return {"id": str(me.id), "username": me.username, "displayName": me.display_name, "role": me.role_code,
                "company": str(me.company_id), "permissions": sorted(me.permissions),
                "classifications": sorted(me.classifications), "department": me.department,
                "departmentId": str(me.department_id) if me.department_id else None,
                "ip": me.ip, "terminal": me.terminal_id, "kind": me.kind, "customerNo": me.customer_no,
                "canSeeConfidential": me.can_see("Confidential"), "hasQa": me.has("qa.internal")}

    @r.get("/t/any")
    def any_of(me: CurrentUser = Depends(require_any_permission("price.view", "price.manage"))):
        return {"ok": True}

    @r.get("/t/price", dependencies=[Depends(require_permission(PermissionKeys.PRICE_VIEW))])
    def price():
        return {"ok": True}

    app.include_router(r)

    c = auth_client(role="aftersales", department="售后部", display_name="赵工")
    got = c.get("/t/whoami").json()
    assert got["username"] == c.user.username and got["displayName"] == "赵工" and got["role"] == "aftersales"
    assert got["classifications"] == ["Internal", "Public"] and got["canSeeConfidential"] is False
    assert got["hasQa"] is True and "ticket.handle" in got["permissions"]
    assert got["department"] == "售后部" and got["terminal"] == c.terminal_id and got["ip"]
    assert got["kind"] == "Employee" and got["customerNo"] is None

    assert c.get("/t/any").status_code == 403 and c.get("/t/price").status_code == 403
    buyer = auth_client(role="purchasing")
    assert buyer.get("/t/any").status_code == 200 and buyer.get("/t/price").status_code == 200

    cust = auth_client(role="customer", kind="Customer", customer_no="C-001")
    got = cust.get("/t/whoami").json()
    assert got["kind"] == "Customer" and got["customerNo"] == "C-001" and got["classifications"] == ["Public"]
    assert TestClient(app).get("/t/whoami").status_code == 401


def test_drive_only_rules():
    assert drive_only_applies(True, "presales", "Employee")
    assert not drive_only_applies(False, "presales", "Employee")
    assert not drive_only_applies(True, "admin", "Employee")
    assert not drive_only_applies(True, "hq_reviewer", "Employee")
    assert not drive_only_applies(True, "customer", "Customer")
    assert DRIVE_ONLY_KEPT == {"corpus.upload", "corpus.manage", "kb.manage", "meta.manage", "template.manage",
                               "user.manage", "system.config", "audit.read", "price.manage", "case.review"}
    assert drive_only_filter(["qa.internal", "corpus.upload", "price.view", "price.manage"]) == [
        "corpus.upload", "price.manage"]


def test_drive_only_filters_profile_and_guard_the_same_way(auth_client, admin_client, set_config):
    c = auth_client(permissions=["qa.internal", "corpus.upload", "user.manage"])
    assert c.get("/api/auth/me").json()["driveOnly"] is False

    set_config("app.drive_only", "on")
    me = c.get("/api/auth/me").json()
    assert me["driveOnly"] is True and me["permissions"] == ["corpus.upload", "user.manage"]
    assert c.get("/api/users").status_code == 200           # user.manage 留着

    plain = auth_client(role="presales")
    assert plain.profile["driveOnly"] is True and plain.profile["permissions"] == ["corpus.upload"]

    # 系统管理员、客户不受影响
    admin = admin_client.get("/api/auth/me").json()
    assert admin["driveOnly"] is False and "qa.internal" in admin["permissions"]
    cust = auth_client(role="customer", kind="Customer")
    assert cust.profile["driveOnly"] is False and cust.profile["permissions"] == ["qa.public", "customer.self"]


def test_drive_only_default_is_on_like_old_system():
    from app.core.runtime_config import DEFAULTS

    assert DEFAULTS["app.drive_only"] == "on"      # 测试库里用 SEED_CONFIG 关掉了


def test_avatar_path():
    import uuid

    uid = uuid.UUID("0123456789abcdef0123456789abcdef")
    p = avatar_path(uid, " https://static-legacy.dingtalk.com/media/abc.jpg ")
    assert p is not None and p.startswith("/api/avatars/0123456789abcdef0123456789abcdef-")
    fingerprint = p.rsplit("-", 1)[1]
    assert len(fingerprint) == 16 and fingerprint == fingerprint.upper()
    for bad in (None, "", "http://static.dingtalk.com/a.jpg", "https://evil.example.com/a.jpg",
                "https://notdingtalk.com/a.jpg", "not a url"):
        assert avatar_path(uid, bad) is None
