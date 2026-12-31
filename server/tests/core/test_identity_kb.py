"""给 goose 调工具用的身份令牌，和假知识库。"""
import uuid

import pytest

from app.core import identity
from app.core.errors import ApiError
from app.core.kb_gateway import Chunk, InMemoryKbGateway, KbGateway, get_kb_gateway, match_metadata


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
    # 令牌里的是对话编号（qa_session.id）；老键名 goose_session_id 留着，值一样
    assert me.extra["session_id"] == "goose-9" and me.extra["goose_session_id"] == "goose-9"

    # 后台发起的（令牌没绑登录）不看网页上在不在线；只开资料夹时权限照样收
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


def test_tool_token_of_a_login_dies_with_that_login(app, db, make_user, login_as, admin_client):
    """从登录着的人发起的对话，令牌跟着那次登录：别处登录、退出、重置口令以后都不能再用工具。"""
    from app.core.deps import build_current_user
    from app.modules.accounts.models import AppUser

    user = make_user("bound1")

    def token() -> str:
        db.expire_all()
        sid = db.get(AppUser, user.id).active_session_id
        return identity.issue_tool_token(build_current_user(db, user.id, session_id=sid), "s")

    def code(t: str) -> str | None:
        db.expire_all()
        try:
            identity.user_from_tool_token(db, t)
        except ApiError as e:
            assert e.status == 401
            return e.code
        return None

    web = login_as("bound1")
    first = token()
    assert code(first) is None and identity.verify_tool_token(first).login_id is not None
    desktop = login_as("bound1", terminal_id="t-desktop")               # 桌面端登录：网页那边被顶下线
    assert web.get("/api/auth/me").status_code == 401
    assert code(first) == "SESSION_SUPERSEDED"
    second = token()
    assert code(second) is None
    assert desktop.post("/api/auth/logout").status_code < 300
    assert code(second) == "SESSION_SUPERSEDED"
    login_as("bound1")
    third = token()
    assert code(third) is None
    assert admin_client.post(f"/api/users/{user.id}/reset-password", json={"newPassword": "12345678"}).status_code < 300
    assert code(third) == "SESSION_SUPERSEDED"
    # 后台自己发起的没有登录，不受影响（这个人现在要先改口令，另外拦）
    assert identity.verify_tool_token(identity.issue_tool_token(user.id, "s")).login_id is None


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


def test_fake_kb_chunks_say_where_they_come_from(kb: InMemoryKbGateway):
    ds = kb.ensure_dataset("c", "C")
    doc = kb.add_text(ds, "手册.txt", "第一段 高压釜\n\n第二段 高压釜")
    hits = kb.retrieve("高压釜", [ds])
    assert {h.dataset_id for h in hits} == {ds}
    assert sorted(h.chunk_id for h in hits) == [f"{doc}:0", f"{doc}:1"]
    assert all(h.image_id is None and h.image_url is None for h in hits)
    # 老写法（不给这几样）照样能建
    plain = Chunk(doc_id="d", doc_name="n", text="t")
    assert plain.chunk_id == "" and plain.dataset_id is None and plain.image_id is None


def test_fake_kb_list_datasets(kb: InMemoryKbGateway):
    assert kb.list_datasets() == []
    a = kb.ensure_dataset("kb:1", "私有库")
    b = kb.ensure_dataset("kb:2", "公开库")
    assert kb.list_datasets() == [{"id": a, "name": "私有库", "key": "kb:1"}, {"id": b, "name": "公开库", "key": "kb:2"}]
    assert kb.find_dataset("kb:2") == b and kb.find_dataset("kb:3") is None and len(kb.datasets) == 2     # 只找不建


def test_fake_kb_list_chunks_pages_in_document_order(kb: InMemoryKbGateway):
    ds = kb.ensure_dataset("l", "L")
    other = kb.ensure_dataset("o", "O")
    doc = kb.add_text(ds, "长文.txt", "\n\n".join(f"第{i}段" for i in range(1, 8)))

    rows, total = kb.list_chunks(ds, doc)
    assert total == 7 and [c.text for c in rows] == [f"第{i}段" for i in range(1, 8)]
    assert all(c.doc_id == doc and c.doc_name == "长文.txt" and c.dataset_id == ds for c in rows)
    assert [c.chunk_id for c in rows] == [f"{doc}:{i}" for i in range(7)]

    rows, total = kb.list_chunks(ds, doc, page=2, page_size=3)                    # 关键字写法
    assert total == 7 and [c.text for c in rows] == ["第4段", "第5段", "第6段"]
    rows, total = kb.list_chunks(ds, doc, 3, 3)                                   # 位置写法
    assert total == 7 and [c.text for c in rows] == ["第7段"]
    assert kb.list_chunks(ds, doc, page=4, page_size=3) == ([], 7)                # 翻过头

    kb.set_enabled(ds, doc, False)                                                # 停用只管查不查得到
    assert kb.list_chunks(ds, doc)[1] == 7 and kb.retrieve("第1段", [ds]) == []

    raw = kb.upload_document(ds, "没解析.txt", "内容".encode())
    assert kb.list_chunks(ds, raw) == ([], 0)
    with pytest.raises(KeyError):
        kb.list_chunks(other, doc)                                                # 不在这个库里
    with pytest.raises(KeyError):
        kb.list_chunks(ds, "doc-nope")


def test_fake_kb_pages_survive_list_chunks(kb: InMemoryKbGateway):
    ds = kb.ensure_dataset("pg", "PG")
    doc = kb.add_text(ds, "分页.txt", "第一页\f第二页")
    assert [(c.page, c.text) for c in kb.list_chunks(ds, doc)[0]] == [(1, "第一页"), (2, "第二页")]


def test_fake_kb_retrieve_with_metadata_condition(kb: InMemoryKbGateway):
    ds = kb.ensure_dataset("m", "M")
    internal = kb.add_text(ds, "内部.txt", "高压釜 内部报价", {"level": "Internal", "year": 2024, "tags": ["报价", "釜"]})
    public = kb.add_text(ds, "公开.txt", "高压釜 公开样本", {"level": "Public", "year": 2021})
    bare = kb.add_text(ds, "没填.txt", "高压釜 没有元数据")

    def found(condition):
        return {c.doc_id for c in kb.retrieve("高压釜", [ds], metadata_condition=condition)}

    def one(name, op, value=None):
        return {"conditions": [{"name": name, "comparison_operator": op, "value": value}]}

    assert found(None) == found({}) == found({"conditions": []}) == {internal, public, bare}
    assert found(one("level", "=", "Internal")) == {internal}
    assert found(one("level", "is", "internal")) == {internal}                    # 不分大小写
    assert found(one("level", "≠", "Internal")) == {public, bare}
    assert found(one("year", ">", 2022)) == {internal}
    assert found(one("year", "≤", "2021")) == {public}
    assert found(one("tags", "contains", "报")) == {internal}
    assert found(one("level", "start with", "pub")) == {public}
    assert found(one("level", "end with", "nal")) == {internal}
    assert found(one("level", "empty")) == {bare}
    assert found(one("level", "not empty")) == {internal, public}
    assert found(one("level", "看不懂的比较符", "x")) == set()                      # 不认识的当不满足

    both = [{"name": "level", "comparison_operator": "=", "value": "Public"},
            {"name": "year", "comparison_operator": ">", "value": 2022}]
    assert found({"logic": "and", "conditions": both}) == set()
    assert found({"logic": "or", "conditions": both}) == {internal, public}
    # 和 document_ids 一起用：两道都要过
    assert {c.doc_id for c in kb.retrieve("高压釜", [ds], [public, bare], metadata_condition=one("level", "not empty"))} == {public}


def test_match_metadata_on_its_own():
    cond = {"conditions": [{"name": "date", "comparison_operator": "≥", "value": "2025-09-01"}]}
    assert match_metadata({"date": "2025-10-02"}, cond) and not match_metadata({"date": "2025-01-02"}, cond)
    assert not match_metadata(None, cond) and match_metadata(None, None)


def test_fake_kb_images(kb: InMemoryKbGateway):
    ds = kb.ensure_dataset("i", "I")
    doc = kb.add_text(ds, "带图.txt", "第一段 流程图\n\n第二段 没图")
    image_id = kb.add_image(b"\x89PNG-fake", "image/png", doc_id=doc, chunk_index=0)

    assert kb.fetch_image(image_id) == (b"\x89PNG-fake", "image/png")
    first, second = kb.list_chunks(ds, doc)[0]
    assert first.image_id == image_id and first.image_url and second.image_id is None and second.image_url is None
    assert kb.retrieve("流程图", [ds])[0].image_id == image_id

    loose = kb.add_image(b"jpg", "image/jpeg")                                     # 不挂在哪一段上的
    assert kb.fetch_image(loose) == (b"jpg", "image/jpeg")
    with pytest.raises(KeyError):
        kb.fetch_image("img-nope")
    with pytest.raises(KeyError):
        kb.add_image(b"x", doc_id=doc, chunk_index=9)

    kb.delete_document(ds, doc)
    assert kb.chunk_images == {}
    kb.reset()
    assert kb.images == {}


def test_real_gateway_has_everything_the_protocol_names():
    """真实现（接 RAGFlow）和假的要有一样的方法、一样的参数名，业务代码才能两边通用。"""
    import inspect

    from app.ragflow.client import RagChunk, RagflowGateway

    gw = RagflowGateway(base_url="http://ragflow.test", api_key="k")
    try:
        assert isinstance(gw, KbGateway)
    finally:
        gw.close()
    names = [n for n, v in vars(KbGateway).items() if callable(v) and not n.startswith("_")]
    assert set(names) == {"ensure_dataset", "upload_document", "parse", "status", "set_enabled", "delete_document",
                          "retrieve", "list_chunks", "list_datasets", "find_dataset", "fetch_image"}
    for name in names:
        want = inspect.signature(getattr(KbGateway, name)).parameters
        for impl in (RagflowGateway, InMemoryKbGateway):
            have = inspect.signature(getattr(impl, name)).parameters
            for pname, p in want.items():
                assert pname in have, f"{impl.__name__}.{name} 少了参数 {pname}"
                assert have[pname].kind == p.kind, f"{impl.__name__}.{name} 的 {pname} 写法不一样"
    # RAGFlow 的分块就是地基的 Chunk，多带几样
    c = RagChunk(doc_id="d", doc_name="n", text="t", chunk_id="c1", dataset_id="ds", image_id="img")
    assert isinstance(c, Chunk) and (c.chunk_id, c.dataset_id, c.image_id) == ("c1", "ds", "img")
