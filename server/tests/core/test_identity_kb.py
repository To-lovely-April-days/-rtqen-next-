"""给 goose 调工具用的身份令牌，和假知识库。"""
import uuid

import pytest

from app.core import identity
from app.core.errors import ApiError
from app.core.kb_gateway import Chunk, InMemoryKbGateway, KbGateway, get_kb_gateway


def test_tool_token_round_trip():
    uid = uuid.uuid4()
    token = identity.issue_tool_token(uid, "goose-session-1")
    ident = identity.verify_tool_token(token)
    assert ident.user_id == uid and ident.session_id == "goose-session-1"
    assert identity.verify_tool_token("Bearer " + token).user_id == uid


def test_tool_token_tampered_expired_or_garbage():
    token = identity.issue_tool_token(uuid.uuid4(), "s")
    body, sig = token.split(".")
    other = identity.issue_tool_token(uuid.uuid4(), "s").split(".")[0]
    for bad in (other + "." + sig, body + "." + sig[:-2] + "xx", body, "", None, "a.b.c", "Bearer "):
        with pytest.raises(identity.ToolTokenError):
            identity.verify_tool_token(bad)
    with pytest.raises(identity.ToolTokenError):
        identity.verify_tool_token(identity.issue_tool_token(uuid.uuid4(), "s", ttl_minutes=-1))


def test_tool_token_is_not_a_login_token(app, client, make_user):
    user = make_user("tool1")
    token = identity.issue_tool_token(user.id, "s")
    r = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401 and r.json()["code"] == "SESSION_EXPIRED"


def test_user_from_tool_token_checks_db_each_time(app, db, auth_client, admin_client, set_config):
    c = auth_client(permissions=["qa.internal", "price.view"], classifications=["Internal"])
    token = identity.issue_tool_token(c.user, "goose-9")

    me = identity.user_from_tool_token(db, token)
    assert me.id == c.user.id and me.username == c.user.username
    assert me.permissions == {"qa.internal", "price.view"} and me.classifications == {"Internal"}
    assert me.extra["goose_session_id"] == "goose-9"

    # 人在网页上被顶下线不影响工具令牌；只开资料夹时权限照样收
    set_config("app.drive_only", "on")
    db.rollback()
    assert identity.user_from_tool_token(db, token).permissions == frozenset()

    # 停用以后工具马上认不了
    assert admin_client.post(f"/api/users/{c.user.id}/deactivate").status_code == 204
    db.expire_all()
    with pytest.raises(ApiError) as e:
        identity.user_from_tool_token(db, token)
    assert e.value.status == 401 and e.value.code == "ACCOUNT_DISABLED"

    with pytest.raises(ApiError) as e:
        identity.user_from_tool_token(db, "garbage")
    assert e.value.status == 401 and e.value.code == "TOOL_TOKEN_INVALID"


# ── 假知识库 ──

def test_fake_kb_is_the_default_gateway(kb):
    assert get_kb_gateway() is kb
    assert isinstance(kb, KbGateway)


def test_fake_kb_upload_parse_retrieve(kb: InMemoryKbGateway):
    ds = kb.ensure_dataset("kb:1", "本公司私有库")
    assert kb.ensure_dataset("kb:1", "改了名") == ds          # 同一个键拿回同一个库
    other = kb.ensure_dataset("kb:2", "公开库")
    assert other != ds

    doc = kb.upload_document(ds, "反应釜手册.txt", "反应釜的设计压力为 10 MPa。\n\n搅拌转速 300 rpm。".encode(), {"level": "Internal"})
    assert kb.status(ds, doc).state == "pending"
    assert kb.retrieve("设计压力", [ds]) == []                 # 没解析的查不到
    kb.parse(ds, [doc])
    st = kb.status(ds, doc)
    assert st.state == "done" and st.chunk_count == 2

    hits = kb.retrieve("反应釜 设计压力", [ds])
    assert hits and isinstance(hits[0], Chunk)
    assert hits[0].doc_id == doc and hits[0].doc_name == "反应釜手册.txt" and "10 MPa" in hits[0].text
    assert 0 < hits[0].score <= 1
    assert kb.retrieve("完全无关的词xyz", [ds]) == []


def test_fake_kb_scope_enable_delete_topk(kb: InMemoryKbGateway):
    ds1 = kb.ensure_dataset("a", "A")
    ds2 = kb.ensure_dataset("b", "B")
    d1 = kb.add_text(ds1, "一.txt", "高压釜 密封 结构")
    d2 = kb.add_text(ds1, "二.txt", "高压釜 加热 方式")
    d3 = kb.add_text(ds2, "三.txt", "高压釜 报价 金额")

    assert {c.doc_id for c in kb.retrieve("高压釜", [ds1])} == {d1, d2}          # 只在给定的库里找
    assert {c.doc_id for c in kb.retrieve("高压釜", [ds1, ds2])} == {d1, d2, d3}
    assert [c.doc_id for c in kb.retrieve("高压釜", [ds1, ds2], document_ids=[d3])] == [d3]   # 只在给定的文件里找
    assert kb.retrieve("高压釜", [ds1, ds2], document_ids=[]) == []
    assert kb.retrieve("高压釜", []) == []
    assert len(kb.retrieve("高压釜", [ds1, ds2], top_k=2)) == 2
    assert kb.retrieve("高压釜 密封", [ds1, ds2])[0].doc_id == d1                # 对上的词多的排前面

    kb.set_enabled(ds1, d1, False)
    assert d1 not in {c.doc_id for c in kb.retrieve("高压釜", [ds1])}
    assert kb.status(ds1, d1).enabled is False
    kb.set_enabled(ds1, d1, True)
    assert d1 in {c.doc_id for c in kb.retrieve("高压釜", [ds1])}

    kb.delete_document(ds1, d2)
    kb.delete_document(ds1, d2)                                                  # 再删一次不报错
    assert {c.doc_id for c in kb.retrieve("高压釜", [ds1])} == {d1}
    with pytest.raises(KeyError):
        kb.status(ds1, d2)
    with pytest.raises(KeyError):
        kb.upload_document("ds-nope", "x.txt", b"x")


def test_fake_kb_pages_and_chinese_question(kb: InMemoryKbGateway):
    ds = kb.ensure_dataset("p", "P")
    kb.add_text(ds, "分页.txt", "第一页讲安装步骤\f第二页讲维护保养周期")
    hits = kb.retrieve("维护保养周期是多久", [ds])
    assert hits and hits[0].page == 2 and "维护保养" in hits[0].text
