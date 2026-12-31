"""登录输错口令的次数限制，和客户门户那个入口只给客户账号。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.modules.accounts import throttle
from tests.conftest import ADMIN_PASSWORD, ADMIN_USERNAME, DEFAULT_PASSWORD

PORTAL = {"X-Rtqen-Entry": "portal"}


def login(app, username, password, ip="192.168.1.30", **headers):
    c = TestClient(app, client=(ip, 50000), headers=headers)
    return c.post("/api/auth/login", json={"username": username, "password": password, "terminalId": "t"})


def test_five_wrong_passwords_lock_the_account(app, make_user, audit_rows):
    for _ in range(5):
        r = login(app, ADMIN_USERNAME, "wrong")
        assert r.status_code == 401 and r.json()["code"] == "BAD_CREDENTIALS"
    r = login(app, ADMIN_USERNAME, ADMIN_PASSWORD, ip="192.168.1.99")            # 口令对了、换台电脑也要等
    assert r.status_code == 429 and r.json()["code"] == "TOO_MANY_ATTEMPTS" and "10 分钟" in r.json()["message"]
    assert login(app, " ADMIN", ADMIN_PASSWORD).status_code == 429               # 大小写、空格绕不过
    assert audit_rows("auth.login")[-1].detail["reason"] == "TOO_MANY_ATTEMPTS"
    make_user("li")
    assert login(app, "li", DEFAULT_PASSWORD).status_code == 200                 # 别的账号不受影响


def test_lock_ends_and_success_clears_the_count(app, make_user, monkeypatch):
    make_user("li")
    now = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    monkeypatch.setattr(throttle.by_user, "_now", lambda: now[0])
    monkeypatch.setattr(throttle.by_ip, "_now", lambda: now[0])
    for _ in range(4):
        login(app, "li", "wrong")
    assert login(app, "li", DEFAULT_PASSWORD).status_code == 200
    for _ in range(5):
        login(app, "li", "wrong")
    assert login(app, "li", DEFAULT_PASSWORD).status_code == 429
    now[0] += timedelta(minutes=10, seconds=1)
    assert login(app, "li", DEFAULT_PASSWORD).status_code == 200


def test_one_address_trying_many_accounts_is_stopped(app, make_user):
    make_user("li")
    for i in range(throttle.MAX_FAILS_PER_IP):
        assert login(app, f"nobody-{i}", "wrong", ip="192.168.1.66").status_code == 401
    assert login(app, "li", DEFAULT_PASSWORD, ip="192.168.1.66").status_code == 429
    assert login(app, "li", DEFAULT_PASSWORD, ip="192.168.1.67").status_code == 200


def test_only_wrong_passwords_count(app, make_user):
    make_user("gone", is_active=False)
    for _ in range(6):
        assert login(app, "gone", DEFAULT_PASSWORD).json()["code"] == "ACCOUNT_DISABLED"


@pytest.mark.parametrize("password", [ADMIN_PASSWORD, "wrong"])
def test_portal_does_not_tell_whether_an_employee_password_is_right(app, password, audit_rows):
    r = login(app, ADMIN_USERNAME, password, **PORTAL)
    assert r.status_code == 401
    assert r.json()["code"] == "BAD_CREDENTIALS" and r.json()["message"] == "账号或口令不正确"
    assert audit_rows("auth.login")[-1].result == "Denied"


def test_portal_lets_customers_in_and_cannot_lock_employees_out(app, make_user):
    make_user("cust", role="customer", kind="Customer")
    make_user("li")
    assert login(app, "cust", DEFAULT_PASSWORD, **PORTAL).status_code == 200
    for _ in range(5):
        login(app, "li", DEFAULT_PASSWORD, ip="203.0.113.9", **PORTAL)
    assert login(app, "li", DEFAULT_PASSWORD, ip="203.0.113.9", **PORTAL).status_code == 429
    assert login(app, "li", DEFAULT_PASSWORD).status_code == 200                 # 在公司里照常登录
