"""对话的「项目」：只有建的人自己能看；项目资料；归档；和对话那块接上。"""
from __future__ import annotations

import pytest

from app.core.config import settings
from app.core.errors import ApiError
from app.modules.chat.models import QaMessage, QaSession
from app.modules.chat_projects import router as projects_router
from app.modules.chat_projects import service
from tests.attachments.conftest import PNG, docx_bytes, xlsx_bytes


@pytest.fixture(autouse=True)
def files_root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "files_root", str(tmp_path / "files"))


@pytest.fixture(autouse=True)
def no_ledger():
    service.register_ledger_lookup(None)
    yield
    service.register_ledger_lookup(None)


@pytest.fixture()
def me(auth_client):
    return auth_client(permissions=["qa.internal"])


def make(client, name="加氢中试", **body) -> str:
    r = client.post("/api/chat-projects", json={"name": name, **body})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_create_list_get_edit(me, db, audit_rows):
    pid = make(me, "  加氢中试  ", description=" 客户要 50L 釜 ")
    assert audit_rows("chat.project.create")[0].detail == {"name": "加氢中试", "ledger": None}
    db.add(QaSession(user_id=me.user.id, company_id=me.user.company_id, title="选型", project_id=pid_uuid(pid)))
    db.commit()
    rows = me.get("/api/chat-projects").json()
    assert [(r["id"], r["name"], r["ledgerNo"], r["count"]) for r in rows] == [(pid, "加氢中试", None, 1)]
    assert set(rows[0]) == {"id", "name", "ledgerNo", "updatedAt", "count"}

    d = me.get(f"/api/chat-projects/{pid}").json()
    assert d["project"]["description"] == "客户要 50L 釜" and d["ledger"] is None and d["files"] == []
    assert [(s["title"], s["messages"]) for s in d["sessions"]] == [("选型", 0)]
    assert set(d["project"]) == {"id", "name", "description", "ledgerNo", "createdAt", "updatedAt"}

    assert me.put(f"/api/chat-projects/{pid}", json={"name": "加氢中试二期", "description": "", "ledgerNo": None}).status_code == 204
    d = me.get(f"/api/chat-projects/{pid}").json()
    assert d["project"]["name"] == "加氢中试二期" and d["project"]["description"] is None
    assert me.post("/api/chat-projects", json={"name": " "}).json() == {"code": "NAME", "message": "给项目起个名字"}
    assert me.put(f"/api/chat-projects/{pid}", json={"name": ""}).json() == {"code": "NAME", "message": "项目名字不能空"}
    assert len(me.get(f"/api/chat-projects/{make(me, '长' * 100)}").json()["project"]["name"]) == 80


def pid_uuid(pid: str):
    import uuid

    return uuid.UUID(pid)


def test_only_the_owner_sees_a_project(me, auth_client):
    pid = make(me)
    other = auth_client(permissions=["qa.internal"])
    assert other.get("/api/chat-projects").json() == []
    for r in (other.get(f"/api/chat-projects/{pid}"), other.put(f"/api/chat-projects/{pid}", json={"name": "抢"}),
              other.delete(f"/api/chat-projects/{pid}"),
              other.post(f"/api/chat-projects/{pid}/files", files={"file": ("a.png", PNG, "image/png")})):
        assert r.status_code == 404 and r.json() == {"code": "NOT_FOUND", "message": "找不到这个项目"}


def test_ledger_number_needs_the_ledger(me):
    # 台账那块没接上：明说关联不了
    r = me.post("/api/chat-projects", json={"name": "项目", "ledgerNo": "HT-2025-001"})
    assert r.status_code == 422 and r.json()["code"] == "LEDGER" and "还没接上" in r.json()["message"]

    def lookup(db, user, no):
        if no == "HT-SECRET":
            raise ApiError.forbidden()
        return {"no": no, "customer": "上海某化工", "year": 2025, "device": "高压釜", "model": "HT-50", "status": "Delivered",
                "owner": "张工", "params": "50 L / 10 MPa"} if no == "HT-2025-001" else None

    service.register_ledger_lookup(lookup)
    assert me.post("/api/chat-projects", json={"name": "项目", "ledgerNo": "HT-9"}).json()["message"] == "台账里没有项目号「HT-9」"
    assert me.post("/api/chat-projects", json={"name": "项目", "ledgerNo": "HT-SECRET"}).json()["message"] == \
        "你没有查台账的权限，关联不了台账项目号"
    pid = make(me, "项目", ledgerNo=" HT-2025-001 ")
    d = me.get(f"/api/chat-projects/{pid}").json()
    assert d["project"]["ledgerNo"] == "HT-2025-001"
    assert d["ledger"] == {"no": "HT-2025-001", "customer": "上海某化工", "year": 2025, "device": "高压釜",
                           "model": "HT-50", "status": "Delivered", "owner": "张工"}
    # 项目号没变就不再查台账（台账里后来没了也能改名字）
    service.register_ledger_lookup(lambda db, user, no: None)
    assert me.put(f"/api/chat-projects/{pid}", json={"name": "改名", "ledgerNo": "HT-2025-001"}).status_code == 204
    assert me.put(f"/api/chat-projects/{pid}", json={"name": "改名", "ledgerNo": "HT-8"}).json()["code"] == "LEDGER"


def test_project_files_upload_rename_delete(me, db):
    pid = make(me)
    r = me.post(f"/api/chat-projects/{pid}/files", files={"file": ("协议.docx", docx_bytes(), "application/octet-stream")})
    assert r.status_code == 200 and r.json()["status"] == "Parsed" and r.json()["qaSessionId"] is None
    fid = r.json()["id"]
    # 项目资料不算「没发出去的附件」：传多少个都不挡对话里再带文件
    for i in range(6):
        assert me.post(f"/api/chat-projects/{pid}/files", files={"file": (f"{i}.png", PNG, "image/png")}).status_code == 200
    files = me.get(f"/api/chat-projects/{pid}").json()["files"]
    assert len(files) == 7 and set(files[0]) == {"id", "fileName", "size", "status", "error", "createdAt"}
    assert me.get(f"/api/chat/attachments/{fid}/file").status_code == 200           # 项目库里下载走附件那个地址

    assert me.patch(f"/api/chat-projects/{pid}/files/{fid}", json={"name": "技术/协议 v2"}).status_code == 204
    assert me.get(f"/api/chat-projects/{pid}").json()["files"][0]["fileName"] == "技术_协议 v2.docx"   # 扩展名不让丢
    assert me.patch(f"/api/chat-projects/{pid}/files/{fid}", json={"name": " "}).json() == {
        "code": "NAME", "message": "文件名不能空"}
    assert me.delete(f"/api/chat-projects/{pid}/files/{fid}").status_code == 204
    assert me.delete(f"/api/chat-projects/{pid}/files/{fid}").json() == {"code": "NOT_FOUND", "message": "找不到这个文件"}
    assert me.get(f"/api/chat/attachments/{fid}/file").status_code == 404
    # 别的项目的文件编号：找不到
    other_pid = make(me, "另一个")
    left = me.get(f"/api/chat-projects/{pid}").json()["files"][0]["id"]
    assert me.delete(f"/api/chat-projects/{other_pid}/files/{left}").status_code == 404


def test_archive_moves_sessions_out_and_hides_the_project(me, db):
    pid = make(me)
    s = QaSession(user_id=me.user.id, company_id=me.user.company_id, title="选型", project_id=pid_uuid(pid))
    db.add(s)
    db.commit()
    assert me.delete(f"/api/chat-projects/{pid}").status_code == 204
    db.expire_all()
    assert me.get("/api/chat-projects").json() == [] and db.get(QaSession, s.id).project_id is None
    assert me.get(f"/api/chat-projects/{pid}").status_code == 200                  # 还在，只是侧栏里不显示


def test_a_made_file_can_go_into_the_project(me, db):
    from app.core.identity import issue_tool_token, user_from_tool_token
    from app.modules.attachments import api

    pid = make(me)
    s = QaSession(user_id=me.user.id, company_id=me.user.company_id, title="报价")
    db.add(s)
    db.commit()
    cur = user_from_tool_token(db, "Bearer " + issue_tool_token(me.user.id, str(s.id)))
    made = api.save_made_file(db, cur, s.id, "报价单.xlsx", xlsx_bytes(), None)
    r = me.post(f"/api/chat-projects/{pid}/files/from-made/{made.id}")
    assert r.status_code == 200 and r.json()["fileName"] == "报价单.xlsx" and r.json()["status"] == "Parsed"
    assert me.post(f"/api/chat-projects/{pid}/files/from-made/{pid}").json() == {
        "code": "NOT_FOUND", "message": "这个文件已经没了"}


def test_wired_into_chat_ownership_check_and_prompt(me, auth_client, db):
    from app.core.identity import issue_tool_token, user_from_tool_token
    from app.modules.chat import service as chat

    projects_router.wire()
    try:
        pid = make(me, "加氢中试", description="客户要 50L 釜")
        me.post(f"/api/chat-projects/{pid}/files", files={"file": ("协议.docx", docx_bytes(), "x")})
        other = auth_client(permissions=["qa.internal"])
        theirs = make(other, "别人的")
        s = QaSession(user_id=me.user.id, company_id=me.user.company_id, title="选型")
        db.add(s)
        db.commit()
        # 归到别人的项目里：按「没有这个项目」拒绝；自己的可以；归档了的也不行
        assert me.put(f"/api/qa-sessions/{s.id}/project", json={"projectId": theirs}).status_code == 404
        assert me.put(f"/api/qa-sessions/{s.id}/project", json={"projectId": pid}).status_code == 204
        db.expire_all()
        cur = user_from_tool_token(db, "Bearer " + issue_tool_token(me.user.id, str(s.id)))
        text = service.prompt_context(db, cur, db.get(QaSession, s.id), {})
        assert text.startswith("这个对话属于项目「加氢中试」。项目说明（用户写给你的背景，回答要照顾到）：客户要 50L 釜")
        assert "项目资料" in text and "《协议.docx》" in text
        # 工具那边列这条对话能读的文件：项目资料也在里面
        from app.modules.attachments import api

        assert [i.name for i in api.list_for_session(db, cur, s.id)] == ["协议.docx"]
        me.delete(f"/api/chat-projects/{pid}")
        assert me.put(f"/api/qa-sessions/{s.id}/project", json={"projectId": pid}).status_code == 404
        assert db.query(QaMessage).count() == 0
    finally:
        chat._project_checks.remove(service.usable)
        chat._prompt_context.remove(service.prompt_context)
