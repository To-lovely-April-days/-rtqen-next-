"""数据库的公共件（去空字符、时间、会话）和统一的出错返回。"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import select

from app.core import db as core_db
from app.core.audit import write_audit
from app.core.db import clean_nul, strip_nul
from app.core.deps import CurrentUser, current_user
from app.core.errors import ApiError
from app.modules.accounts.models import AuditLog, Company, Role, SysConfig


def test_strip_nul_like_old_textsafe():
    assert strip_nul("a\0b") == "ab"
    assert strip_nul('{"k":"a\\u0000b"}') == '{"k":"ab"}'
    same = "没有空字符"
    assert strip_nul(same) is same
    assert clean_nul({"a": ["x\0y", {"b\0": "c\0"}], "n": 1}) == {"a": ["xy", {"b": "c"}], "n": 1}


def test_nul_is_stripped_before_writes(app, db):
    db.add(Company(code="N\0UL", name="带\0空字符的公司"))
    db.add(SysConfig(key="t.nul", value="va\0lue"))
    db.commit()
    write_audit("t.nul", username="x\0y", detail={"q": "问\0题", "list": ["a\0", {"k": "v\0"}]})
    db.expire_all()
    company = db.scalar(select(Company).where(Company.code == "NUL"))
    assert company is not None and company.name == "带空字符的公司"
    assert db.get(SysConfig, "t.nul").value == "value"
    row = db.scalar(select(AuditLog).where(AuditLog.action == "t.nul"))
    assert row.username == "xy" and row.detail == {"q": "问题", "list": ["a", {"k": "v"}]}


def test_nul_is_stripped_in_bulk_insert_and_update(app, db):
    db.add_all([Company(code=f"B{i}\0", name=f"名\0{i}") for i in range(3)])
    db.commit()
    names = sorted(db.scalars(select(Company.name).where(Company.code.like("B%"))).all())
    assert names == ["名0", "名1", "名2"]
    c = db.scalar(select(Company).where(Company.code == "B0"))
    c.short_name = "短\0名"
    db.commit()
    db.expire_all()
    assert db.scalar(select(Company.short_name).where(Company.code == "B0")) == "短名"


def test_datetimes_come_back_as_utc(app, db):
    east8 = timezone(timedelta(hours=8))
    db.add(Company(code="TZ", name="时区", created_at=datetime(2026, 1, 1, 8, 0, tzinfo=east8)))
    db.commit()
    db.expire_all()
    got = db.scalar(select(Company.created_at).where(Company.code == "TZ"))
    assert got.tzinfo is not None and got == datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def test_role_classifications_stored_as_numbers_like_old_db(app, db):
    from sqlalchemy import text

    raw = db.execute(text("select classifications from role where code='presales'")).scalar()
    assert str(raw).replace(" ", "") == "[0,1,2]"
    assert db.scalar(select(Role).where(Role.code == "presales")).classifications == [
        "Confidential", "Internal", "Public"]


def test_session_scope_commits_and_rolls_back(app):
    with core_db.session_scope() as s:
        s.add(Company(code="OK", name="提交了"))
    with pytest.raises(RuntimeError):
        with core_db.session_scope() as s:
            s.add(Company(code="BAD", name="回滚了"))
            s.flush()
            raise RuntimeError("出错")
    with core_db.session_scope() as s:
        codes = set(s.scalars(select(Company.code)).all())
    assert "OK" in codes and "BAD" not in codes


def test_audit_survives_business_rollback(app, db):
    # 业务会话还没写东西时记审计；之后业务出错回滚，审计还在
    write_audit("t.before", "Denied", username="someone", detail={"why": "试"})
    db.add(Company(code="GONE", name="会被回滚"))
    db.flush()
    db.rollback()
    assert db.scalar(select(Company).where(Company.code == "GONE")) is None
    row = db.scalar(select(AuditLog).where(AuditLog.action == "t.before"))
    assert row is not None and row.result == "Denied" and row.detail == {"why": "试"} and row.at.tzinfo is not None


def test_audit_takes_identity_from_current_user(app, db, admin_client):
    import uuid

    me = CurrentUser(id=uuid.uuid4(), username="li", display_name="李", role_code="presales", role_id=uuid.uuid4(),
                     company_id=uuid.uuid4(), permissions=frozenset(), classifications=frozenset(),
                     ip="10.0.0.9", terminal_id="t-9")
    write_audit("t.user", user=me, target_type="doc", target_id=uuid.UUID(int=7))
    row = db.scalar(select(AuditLog).where(AuditLog.action == "t.user"))
    assert (row.user_id, row.username, row.company_id, row.ip, row.terminal_id) == (
        me.id, "li", me.company_id, "10.0.0.9", "t-9")
    assert row.target_id == str(uuid.UUID(int=7)) and row.result == "Success" and row.detail is None


# ── 出错返回的样子 ──

class _Body(BaseModel):
    name: str
    count: int = 0


def _error_app(app):
    r = APIRouter()

    @r.get("/t/rule")
    def rule():
        raise ApiError.rule("SOME_RULE", "规则不满足")

    @r.get("/t/extra")
    def extra():
        raise ApiError(401, "SIGNUP_PENDING", "还在等审批", signup={"status": "Pending"})

    @r.get("/t/forbidden")
    def forbidden():
        raise ApiError.forbidden("PASSWORD_CHANGE_NOT_ALLOWED", "不行")

    @r.get("/t/not-ready")
    def not_ready():
        raise ApiError.not_ready()

    @r.get("/t/boom")
    def boom():
        raise ZeroDivisionError("细节不该出去")

    @r.post("/t/body")
    def body(b: _Body):
        return b

    @r.get("/t/me")
    def me(u: CurrentUser = Depends(current_user)):
        return {"username": u.username}

    app.include_router(r)
    return TestClient(app, raise_server_exceptions=False)


def test_error_body_shape(app):
    c = _error_app(app)

    r = c.get("/t/rule")
    assert r.status_code == 422 and r.json() == {"code": "SOME_RULE", "message": "规则不满足"}

    r = c.get("/t/extra")
    assert r.status_code == 401
    assert r.json() == {"code": "SIGNUP_PENDING", "message": "还在等审批", "signup": {"status": "Pending"}}

    r = c.get("/t/forbidden")
    assert r.status_code == 403 and r.json()["code"] == "PASSWORD_CHANGE_NOT_ALLOWED"

    r = c.get("/t/not-ready")
    assert r.status_code == 501 and r.json()["code"] == "NOT_IMPLEMENTED"

    r = c.get("/t/boom")
    assert r.status_code == 500 and r.json() == {"code": "INTERNAL_ERROR", "message": "服务内部错误"}

    r = c.get("/api/does-not-exist")
    assert r.status_code == 404 and set(r.json()) == {"code", "message"} and r.json()["code"] == "NOT_FOUND"

    r = c.put("/healthz")
    assert r.status_code == 405 and set(r.json()) == {"code", "message"}


def test_validation_error_is_422_with_code_and_message(app):
    c = _error_app(app)
    for kwargs in ({"json": {}}, {"json": {"name": "a", "count": "很多"}}, {"content": b"{not json",
                   "headers": {"Content-Type": "application/json"}}):
        r = c.post("/t/body", **kwargs)
        assert r.status_code == 422
        body = r.json()
        assert set(body) == {"code", "message"} and body["code"] == "VALIDATION_ERROR"
        assert isinstance(body["message"], str) and body["message"]
    assert "name" in c.post("/t/body", json={}).json()["message"]


def test_healthz(client):
    assert client.get("/healthz").json() == {"ok": True}


def test_database_errors_do_not_carry_the_values(app, db):
    """数据库报的错会进日志：里面不能带这条语句的参数（口令哈希、密钥、原文）。"""
    from sqlalchemy.exc import DBAPIError

    db.add_all([SysConfig(key="t.dup", value="sk-very-secret"), SysConfig(key="t.dup2", value="x")])
    db.commit()
    with pytest.raises(DBAPIError) as e:
        db.execute(SysConfig.__table__.insert().values(key="t.dup", value="sk-very-secret", updated_at=core_db.utcnow()))
    db.rollback()
    assert "sk-very-secret" not in str(e.value) and "hide_parameters" in str(e.value)
