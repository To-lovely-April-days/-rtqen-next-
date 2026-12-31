"""对话附件、助手做的文件的接口和给工具用的固定接口。"""
from __future__ import annotations

import uuid

import pytest

from app.core.deps import CurrentUser
from app.core.errors import ApiError
from app.modules.attachments import api, service
from app.modules.attachments import router as attachments_router
from app.modules.attachments.models import ChatAttachment, MadeFile
from app.modules.chat.models import QaSession
from tests.attachments.conftest import PNG, docx_bytes, pdf_bytes, xlsx_bytes

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def put(client, name: str, data: bytes, mime: str = "application/octet-stream"):
    return client.post("/api/chat/attachments", files={"file": (name, data, mime)})




@pytest.fixture()
def staff(auth_client):
    return auth_client(permissions=["qa.internal"])


@pytest.fixture()
def current(db):
    """账号 → CurrentUser（工具里拿到的那种）。"""
    from app.core.identity import issue_tool_token, user_from_tool_token

    def _of(user, session_id: str = "") -> CurrentUser:
        return user_from_tool_token(db, "Bearer " + issue_tool_token(user.id, session_id))

    return _of


def new_session(db, user) -> QaSession:
    s = QaSession(user_id=user.id, company_id=user.company_id, title="测试对话")
    db.add(s)
    db.commit()
    return s


def test_upload_reads_text_right_away_and_only_the_owner_sees_it(staff, auth_client, audit_rows):
    r = put(staff, "C:\\资料\\协议.docx", docx_bytes(), DOCX)
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["fileName"] == "协议.docx" and a["status"] == "Parsed" and a["charCount"] > 10
    assert a["qaSessionId"] is None and a["error"] is None and set(a) == {
        "id", "fileName", "size", "status", "error", "charCount", "qaSessionId", "createdAt"}
    assert staff.get(f"/api/chat/attachments/{a['id']}").json()["status"] == "Parsed"
    got = staff.get(f"/api/chat/attachments/{a['id']}/file")
    assert got.status_code == 200 and got.content[:2] == b"PK" and len(got.content) == a["size"]
    assert audit_rows("chat.attachment.upload")[0].detail["name"] == "协议.docx"

    other = auth_client(permissions=["qa.internal"])
    assert other.get(f"/api/chat/attachments/{a['id']}").status_code == 404
    assert other.get(f"/api/chat/attachments/{a['id']}/file").status_code == 404
    assert other.delete(f"/api/chat/attachments/{a['id']}").json()["code"] == "ATTACH_NOT_FOUND"


def test_only_internal_staff_may_attach(auth_client):
    customer = auth_client(permissions=["qa.public"])
    assert put(customer, "a.pdf", pdf_bytes()).status_code == 403


def test_upload_rules_match_the_old_system(staff, monkeypatch):
    assert put(staff, "老.doc", b"x").json() == {
        "code": "ATTACH_FORMAT", "message": "「老.doc」是老格式，读不了——用 Office 另存为 .docx / .xlsx / .pptx 再传"}
    assert put(staff, "a.exe", b"x").json()["message"] == "「a.exe」的格式不支持，可以传 Word、Excel、PowerPoint、PDF 或图片"
    assert put(staff, "空.pdf", b"").json()["code"] == "ATTACH_EMPTY"
    monkeypatch.setattr(service, "MAX_BYTES", 100)
    r = put(staff, "大.pdf", pdf_bytes())
    assert r.status_code == 422 and r.json()["code"] == "ATTACH_SIZE" and "超过 20MB" in r.json()["message"]


def test_at_most_five_unsent_files(staff):
    for i in range(5):
        assert put(staff, f"{i}.png", PNG, "image/png").status_code == 200
    r = put(staff, "6.png", PNG, "image/png")
    assert r.json() == {"code": "ATTACH_COUNT", "message": "一次最多带 5 个文件，先发出这一轮再传"}


def test_scanned_pdf_and_broken_files_fail_with_a_clear_reason(staff):
    a = put(staff, "扫描件.pdf", pdf_bytes(None), "application/pdf").json()
    assert a["status"] == "Failed" and "OCR" in a["error"] and a["charCount"] == 0
    b = put(staff, "坏的.xlsx", b"not a zip").json()
    assert b["status"] == "Failed" and "读不了" in b["error"]


def test_image_is_kept_as_a_file(staff):
    a = put(staff, "现场.jpg", PNG, "application/octet-stream").json()
    assert a["status"] == "Parsed" and a["charCount"] == 0
    assert staff.get(f"/api/chat/attachments/{a['id']}/file").content == PNG


def test_withdraw_before_sending_but_not_after(staff, db, audit_rows):
    a = put(staff, "报价.xlsx", xlsx_bytes()).json()
    assert staff.delete(f"/api/chat/attachments/{a['id']}").status_code == 204
    assert staff.get(f"/api/chat/attachments/{a['id']}").status_code == 404
    assert audit_rows("chat.attachment.delete")

    b = put(staff, "报价.xlsx", xlsx_bytes()).json()
    s = new_session(db, staff.user)
    row = db.get(ChatAttachment, uuid.UUID(b["id"]))
    row.qa_session_id = s.id
    db.commit()
    r = staff.delete(f"/api/chat/attachments/{b['id']}")
    assert r.status_code == 422 and r.json()["code"] == "ATTACH_BOUND"
    listed = staff.get(f"/api/chat/attachments?sessionId={s.id}").json()
    assert [x["id"] for x in listed] == [b["id"]] and listed[0]["qaSessionId"] == str(s.id)


def test_bind_takes_only_my_own_unsent_files(staff, auth_client, db, current):
    mine = put(staff, "a.png", PNG).json()["id"]
    other = auth_client(permissions=["qa.internal"])
    theirs = put(other, "b.png", PNG).json()["id"]
    s = new_session(db, staff.user)
    me = current(staff.user)
    assert service.bind(db, me, s.id, [uuid.UUID(mine), uuid.UUID(theirs), uuid.UUID(mine)]) == 1
    db.commit()
    assert service.bind(db, me, s.id, [uuid.UUID(mine)]) == 0            # 绑过的不再绑
    # 别人的对话：按「没有」算
    assert other.get(f"/api/chat/attachments?sessionId={s.id}").json() == []


def test_prompt_context_binds_and_lists_files_and_inlines_text_without_a_read_tool(staff, db, current, monkeypatch):
    a = put(staff, "协议.docx", docx_bytes()).json()
    img = put(staff, "图.png", PNG).json()
    s = new_session(db, staff.user)
    me = current(staff.user)
    monkeypatch.setattr(attachments_router, "_has_read_tool", lambda: False)
    text = attachments_router.prompt_context(db, me, s, {"attachmentIds": [a["id"], img["id"]]})
    db.commit()
    assert "这一问新带了 2 个" in text and "《协议.docx》" in text and "《图.png》" in text and "图片" in text
    assert "设计压力 10 MPa" in text                      # 没有读附件的工具：文字直接附上
    assert db.get(ChatAttachment, uuid.UUID(a["id"])).qa_session_id == s.id

    monkeypatch.setattr(attachments_router, "_has_read_tool", lambda: True)
    again = attachments_router.prompt_context(db, me, s, {})
    assert "上传过这些文件" in again and "read_attachments" in again and "设计压力" not in again
    assert attachments_router.prompt_context(db, me, new_session(db, staff.user), {}) is None


# ── 给工具用的固定接口 ───────────────────────────────────────

def test_api_lists_reads_text_and_bytes_only_for_the_owner(staff, auth_client, db, current):
    s = new_session(db, staff.user)
    me = current(staff.user)
    ids = [put(staff, n, d).json()["id"] for n, d in (("协议.docx", docx_bytes()), ("图.png", PNG), ("扫描.pdf", pdf_bytes(None)))]
    service.bind(db, me, s.id, [uuid.UUID(i) for i in ids[:2]])
    row = db.get(ChatAttachment, uuid.UUID(ids[2]))
    row.qa_session_id = s.id
    db.commit()

    infos = api.list_for_session(db, me, s.id)
    assert [(i.name, i.kind, i.ready) for i in infos] == [("协议.docx", "word", True), ("图.png", "image", True),
                                                          ("扫描.pdf", "pdf", False)]
    assert isinstance(infos[0].id, uuid.UUID) and infos[1].mime == "image/png" and infos[0].size > 0

    text = api.read_text(db, me, ids[0])
    assert text.startswith("【一、设计条件】") and "【二、材质】" in text and "釜体 316L" in text
    assert api.read_text(db, me, uuid.UUID(ids[0]), max_chars=10) == text[:10]
    assert api.read_bytes(db, me, ids[1]) == PNG
    with pytest.raises(ApiError) as e:
        api.read_text(db, me, ids[1])
    assert e.value.code == "ATTACH_IMAGE"
    with pytest.raises(ApiError) as e:
        api.read_text(db, me, ids[2])
    assert e.value.code == "NEEDS_OCR" and "OCR" in e.value.message

    stranger = current(auth_client(permissions=["qa.internal"]).user)
    assert api.list_for_session(db, stranger, s.id) == []
    for fn in (api.read_text, api.read_bytes):
        with pytest.raises(ApiError) as e:
            fn(db, stranger, ids[0])
        assert e.value.status == 404
    with pytest.raises(ApiError):
        api.read_text(db, me, "不是编号")


def test_made_file_is_saved_listed_and_downloaded_only_by_its_owner(staff, auth_client, db, current, audit_rows):
    s = new_session(db, staff.user)
    me = current(staff.user)
    made = api.save_made_file(db, me, s.id, "out/报价单.xlsx", xlsx_bytes(),
                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    assert made.url == f"/api/chat/made-files/{made.id}" and made.name == "报价单.xlsx" and made.size == len(xlsx_bytes())
    row = db.get(MadeFile, made.id)
    assert row.kind == "xlsx" and row.ok and row.session_id == s.id and (row.expires_at - row.created_at).days == 7
    assert audit_rows("qa.file.made")[0].detail["kind"] == "xlsx" and "报价单" not in str(audit_rows("qa.file.made")[0].detail)

    r = staff.get(made.url)
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml")
    assert "filename" in r.headers["content-disposition"]
    listed = staff.get(f"/api/chat/made-files?sessionId={s.id}").json()
    assert [(f["fileName"], f["kind"], f["expired"]) for f in listed] == [("报价单.xlsx", "xlsx", False)]

    other = auth_client(permissions=["qa.internal"])
    assert other.get(made.url).json() == {"code": "NOT_FOUND", "message": "找不到这个文件"}
    assert other.get(f"/api/chat/made-files?sessionId={s.id}").json() == []

    # 工具里读回来接着改：也只有本人的拿得到
    assert api.read_made_bytes(db, me, str(made.id)) == r.content
    for who, which in ((current(other.user), made.id), (me, "不是编号"), (me, uuid.uuid4())):
        with pytest.raises(ApiError) as e:
            api.read_made_bytes(db, who, which)
        assert e.value.status == 404


def test_made_file_checks_and_expiry(staff, auth_client, db, current, set_config):
    from datetime import timedelta

    from app.core.db import utcnow

    s = new_session(db, staff.user)
    me = current(staff.user)
    for name, data, code in (("a.xlsx", b"not a zip", "MADE_BAD_FILE"), ("a.pdf", b"", "MADE_BAD_FILE"),
                             ("a.exe", b"MZ", "MADE_FORMAT"), ("", b"x", "MADE_NAME")):
        with pytest.raises(ApiError) as e:
            api.save_made_file(db, me, s.id, name, data, None)
        assert e.value.code == code
    stranger = current(auth_client(permissions=["qa.internal"]).user)
    with pytest.raises(ApiError) as e:
        api.save_made_file(db, stranger, s.id, "a.csv", b"a,b\n", "text/csv")       # 别人的对话
    assert e.value.status == 404

    set_config("assistant.file.keep_days", "3")
    made = api.save_made_file(db, me, s.id, "数据.csv", "a,b\n1,2\n".encode(), "text/csv")
    row = db.get(MadeFile, made.id)
    assert (row.expires_at - row.created_at).days == 3
    api.save_made_page(made.id, 1, b"\xff\xd8jpeg")
    assert staff.get(f"{made.url}/pages/1").content == b"\xff\xd8jpeg"
    assert staff.get(f"{made.url}/pages/2").json()["code"] == "EXPIRED"
    assert staff.get(f"{made.url}/pages/0").status_code == 404
    assert staff.get(f"{made.url}/mesh").json() == {"code": "NOT_FOUND", "message": "找不到这个三维模型"}

    row.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    r = staff.get(made.url)
    assert r.status_code == 410 and r.json()["code"] == "EXPIRED" and "保留期" in r.json()["message"]
    assert service.purge_expired(db) == 1
    db.expire_all()
    assert db.get(MadeFile, made.id).file_key is None
    assert staff.get(made.url).status_code == 410 and staff.get(f"{made.url}/pages/1").status_code == 410


def test_step_mesh_needs_the_sandbox_and_is_cached(staff, db, current):
    s = new_session(db, staff.user)
    made = api.save_made_file(db, current(staff.user), s.id, "釜体.step", b"ISO-10303-21;", "model/step")
    r = staff.get(f"{made.url}/mesh")
    assert r.status_code == 503 and r.json()["code"] == "SANDBOX_UNAVAILABLE"
    calls = []
    attachments_router.register_mesh_builder(lambda data, name: calls.append(name) or b'{"mesh":1}')
    try:
        assert staff.get(f"{made.url}/mesh").json() == {"mesh": 1}
        assert staff.get(f"{made.url}/mesh").json() == {"mesh": 1} and calls == ["釜体.step"]      # 第二次取存好的
    finally:
        attachments_router.register_mesh_builder(None)
