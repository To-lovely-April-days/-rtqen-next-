"""组织这块测试共用的：文件根目录指到临时目录；登记的钩子、假的钉钉、假的头像下载每个用例后还原。"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _org_isolation(tmp_path, monkeypatch):
    from app.modules.org import avatar_service, dingtalk, hooks

    monkeypatch.setenv("FILES_ROOT", str(tmp_path / "files"))
    monkeypatch.delenv("DINGTALK_APP_KEY", raising=False)
    monkeypatch.delenv("DINGTALK_APP_SECRET", raising=False)
    hooks.clear()
    yield
    hooks.clear()
    avatar_service.set_transport(None)
    dingtalk.set_client_factory(None)


@pytest.fixture()
def make_dept(app):
    """make_dept("售前部", parent=上级部门, head=主管账号) → Department（直接写库）。"""
    from sqlalchemy import select

    from app.core import db as core_db
    from app.modules.accounts.models import AppUser, Company, Department

    def _make(name: str, parent=None, head=None, **columns):
        with core_db.session_scope() as s:
            company = s.scalars(select(Company)).first()
            d = Department(name=name, company_id=company.id, parent_id=parent.id if parent is not None else None,
                           head_user_id=head.id if head is not None else None, **columns)
            s.add(d)
            s.flush()
            if head is not None:
                u = s.get(AppUser, head.id)
                u.department_id = d.id
            s.flush()
            s.refresh(d)
            s.expunge_all()
            return d

    return _make


@pytest.fixture()
def put_in_dept(app):
    """put_in_dept(账号, 部门)：把人放进部门（直接写库）。"""
    from app.core import db as core_db
    from app.modules.accounts.models import AppUser

    def _put(user, dept):
        with core_db.session_scope() as s:
            u = s.get(AppUser, user.id)
            u.department_id = dept.id if dept is not None else None
            u.department = dept.name if dept is not None else None

    return _put
