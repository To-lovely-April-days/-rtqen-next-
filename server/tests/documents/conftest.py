"""资料这块测试共用的东西。原件存到每个用例自己的临时目录里。"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.core import db as core_db


@pytest.fixture(autouse=True)
def files_root(tmp_path, monkeypatch):
    root = tmp_path / "files"
    monkeypatch.setenv("FILES_ROOT", str(root))
    return root


@pytest.fixture(autouse=True)
def _kb(kb):
    """每个用例都把假知识库清空。"""
    return kb


@pytest.fixture()
def kbs(app):
    """启动时放好的三个库：{"Private": id, "Public": id, "Shared": id}。"""
    from app.modules.documents.models import KnowledgeBase

    with core_db.session_scope() as s:
        return {k.tier: k.id for k in s.scalars(select(KnowledgeBase)).all()}


@pytest.fixture()
def make_dept(app):
    """make_dept("技术部", parent=None, head=None) → 部门编号。"""
    from app.modules.accounts.models import Company, Department

    def _make(name: str, parent: uuid.UUID | None = None, head: uuid.UUID | None = None,
              company_id: uuid.UUID | None = None) -> uuid.UUID:
        with core_db.session_scope() as s:
            company = company_id or s.scalars(select(Company).order_by(Company.created_at)).first().id
            d = Department(id=uuid.uuid4(), company_id=company, name=name, parent_id=parent, head_user_id=head)
            s.add(d)
            return d.id

    return _make


@pytest.fixture()
def set_head(app):
    def _set(dept_id: uuid.UUID, user_id: uuid.UUID | None) -> None:
        from app.modules.accounts.models import Department

        with core_db.session_scope() as s:
            s.get(Department, dept_id).head_user_id = user_id

    return _set


@pytest.fixture()
def other_company(app):
    """另一家公司，带一个自己的私有库：{"id": 公司编号, "kb": 库编号}。"""
    from app.modules.accounts.models import Company
    from app.modules.documents.models import KnowledgeBase

    with core_db.session_scope() as s:
        c = Company(id=uuid.uuid4(), code="OT" + uuid.uuid4().hex[:4], name="另一家公司")
        s.add(c)
        s.flush()
        k = KnowledgeBase(id=uuid.uuid4(), name="另一家的私有库", tier="Private", company_id=c.id)
        s.add(k)
        return {"id": c.id, "kb": k.id}


def upload_mine(client, name: str = "说明.txt", text: str = "反应釜搅拌转速设定", **form):
    """员工上传一份文字文件，返回接口的返回（没成功直接断言失败）。"""
    data = {k: v for k, v in form.items() if v is not None}
    r = client.post("/api/my-files", files={"file": (name, text.encode("utf-8"), "text/plain")}, data=data)
    assert r.status_code == 200, r.text
    return r.json()


def upload_admin(client, kb_id, name: str = "手册.txt", text: str = "高压釜安全阀校验周期", **form):
    data = {"kbId": str(kb_id), **{k: v for k, v in form.items() if v is not None}}
    r = client.post("/api/documents", files={"file": (name, text.encode("utf-8"), "text/plain")}, data=data)
    assert r.status_code == 200, r.text
    return r.json()


def search(client, query: str, **body):
    r = client.post("/api/retrieve", json={"query": query, **body})
    assert r.status_code == 200, r.text
    return r.json()


def found_ids(client, query: str, **body) -> set[str]:
    return {c["docId"] for c in search(client, query, **body)["chunks"]}


def doc_row(doc_id):
    """直接从库里看一份文件。"""
    from app.modules.documents.models import Document

    with core_db.session_scope() as s:
        d = s.get(Document, uuid.UUID(str(doc_id)))
        if d is not None:
            _ = d.kb
            s.expunge_all()
        return d


@pytest.fixture()
def me_of(db):
    """me_of(账号或编号) → CurrentUser（直接调服务函数时用）。"""
    from app.core.deps import build_current_user

    def _me(user):
        return build_current_user(db, getattr(user, "id", user), check_session=False)

    return _me


@pytest.fixture()
def org(make_dept, auth_client, set_head):
    """一棵小的组织架构，人都登录好了：

    技术部（主管 boss）：a、b        销售中心 → 华东组：c        没部门：loner
    都是售前工程师（能看全部密级，有内部问答和上传的权限）。
    """
    tech = make_dept("技术部")
    sales = make_dept("销售中心")
    east = make_dept("华东组", parent=sales)
    boss = auth_client(role="presales", username="boss", department_id=tech)
    set_head(tech, boss.user.id)
    return {
        "tech": tech, "sales": sales, "east": east, "boss": boss,
        "a": auth_client(role="presales", username="a", department_id=tech),
        "b": auth_client(role="presales", username="b", department_id=tech),
        "c": auth_client(role="presales", username="c", department_id=east),
        "loner": auth_client(role="presales", username="loner"),
    }


def approve(admin_client, *doc_ids) -> int:
    r = admin_client.post("/api/documents/review/approve", json={"docIds": [str(d) for d in doc_ids]})
    assert r.status_code == 200, r.text
    return r.json()["approved"]


def download_status(client, doc_id) -> tuple[int, str | None]:
    r = client.get(f"/api/files/{doc_id}")
    return r.status_code, (r.json().get("code") if r.status_code != 200 else None)


def last_deny_reason(audit_rows, action: str = "doc.download") -> str | None:
    rows = [r for r in audit_rows(action) if r.result == "Denied"]
    return rows[-1].detail["reason"] if rows else None


def into_drive(*doc_ids) -> None:
    """把文件标成「资料夹里的」（资料夹那块这一轮还没做，测试里直接改库）。"""
    from app.modules.documents.models import Document

    with core_db.session_scope() as s:
        for i in doc_ids:
            s.get(Document, uuid.UUID(str(i))).in_drive = True
