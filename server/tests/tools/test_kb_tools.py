"""查资料和打开原文：按权限把关的三道、引用编号在一条对话里不变。"""
from __future__ import annotations

import pytest

from app.core.kb_gateway import Chunk
from app.tools import access
from app.tools.registry import registry
from app.tools.server import conversation_key
from tests.tools.conftest import rtqen, text_of


@pytest.fixture()
def library(kb):
    """两个资料库：技术资料（两份文件）和商务资料（一份报价）。"""
    tech = kb.ensure_dataset("tech", "技术资料")
    biz = kb.ensure_dataset("biz", "商务资料")
    manual = kb.add_text(tech, "高压釜操作规程.txt",
                         "第一页 总则。\n\n密封面每次开釜后检查，发现划痕要研磨。\f"
                         "第二页 升压。\n\n升压速率不超过 0.5 MPa/min。\f"
                         "第三页 泄压。\n\n泄压前先降温到 60 ℃ 以下。\n\n附表：密封垫片规格。")
    spec = kb.add_text(tech, "尼龙66聚合釜技术协议.txt", "设计压力 2.5 MPa，设计温度 320 ℃。\n\n釜体材质 316L。")
    quote = kb.add_text(biz, "某客户报价单.txt", "高压釜报价 合同金额 128 万元，密封面另计。")
    return {"tech": tech, "biz": biz, "manual": manual, "spec": spec, "quote": quote}


def test_search_returns_numbered_passages_with_doc_refs(run_tool, make_user, library):
    user = make_user(permissions=["qa.internal"])
    r = run_tool(user, "search_knowledge", {"query": "密封面 检查"})
    text = text_of(r)
    assert "[1] 《高压釜操作规程.txt》（D1） 第1页" in text
    assert "密封面每次开釜后检查" in text
    src = rtqen(r)["sources"]
    assert src[0]["n"] == 1 and src[0]["kind"] == "doc" and src[0]["docRef"] == "D1" and src[0]["pageNo"] == 1
    assert src[0]["title"] == "高压釜操作规程.txt" and src[0]["docId"] == library["manual"] and src[0]["score"] > 0
    assert rtqen(r)["step"]["result"].startswith("找到 ")


def test_numbers_and_doc_refs_stay_the_same_within_a_conversation(run_tool, make_user, library):
    user = make_user(permissions=["qa.internal"])
    first = rtqen(run_tool(user, "search_knowledge", {"query": "密封面 检查"}))["sources"]
    other = rtqen(run_tool(user, "search_knowledge", {"query": "设计压力 材质"}))["sources"]
    again = rtqen(run_tool(user, "search_knowledge", {"query": "密封面 划痕 研磨"}))["sources"]
    by_text = {s["text"]: s["n"] for s in first}
    # 同一段再查到还是原来的编号；新的一段接着往下编，不和别人撞
    assert all(by_text[s["text"]] == s["n"] for s in again if s["text"] in by_text)
    assert not {s["n"] for s in other} & {s["n"] for s in first}
    # 一份文件一个代号，不管查到几次
    pairs = {(s["title"], s["docRef"]) for s in first + other + again}
    assert len(pairs) == len({t for t, _ in pairs}) == len({r for _, r in pairs})
    assert ("高压釜操作规程.txt", "D1") in pairs

    # 另一条对话、另一个人：各编各的
    fresh = rtqen(run_tool(user, "search_knowledge", {"query": "设计压力"}, session="s2"))["sources"]
    assert fresh[0]["n"] == 1 and fresh[0]["docRef"] == "D1"
    colleague = make_user(permissions=["qa.internal"])
    theirs = rtqen(run_tool(colleague, "search_knowledge", {"query": "设计压力"}, session="s1"))["sources"]
    assert theirs[0]["n"] == 1


def test_numbering_survives_a_snapshot_and_restore(run_tool, make_user, library):
    user = make_user(permissions=["qa.internal"])
    first = rtqen(run_tool(user, "search_knowledge", {"query": "密封面 检查"}))["sources"]
    key = conversation_key(user.id, "s1")
    state = registry.snapshot(key)
    registry.clear()                       # 进程重启
    registry.restore(key, state)
    again = rtqen(run_tool(user, "search_knowledge", {"query": "密封面 检查"}, session="s1"))["sources"]
    assert [(s["n"], s["docRef"]) for s in again] == [(s["n"], s["docRef"]) for s in first]
    new = rtqen(run_tool(user, "search_knowledge", {"query": "设计压力"}, session="s1"))["sources"]
    assert min(s["n"] for s in new) > max(s["n"] for s in first)


def test_search_only_looks_where_the_user_may(run_tool, make_user, library, kb, monkeypatch):
    """第一道和第二道：算出来的范围原样交给知识库。"""
    asked: list[tuple] = []
    real = kb.retrieve

    def spy(question, dataset_ids, document_ids=None, top_k=8):
        asked.append((list(dataset_ids), None if document_ids is None else list(document_ids), top_k))
        return real(question, dataset_ids, document_ids, top_k)

    monkeypatch.setattr(kb, "retrieve", spy)
    access.install(allowed_scope=lambda db, user: ([library["tech"]], [library["manual"]], lambda c: True))
    user = make_user(permissions=["qa.internal"])
    r = run_tool(user, "search_knowledge", {"query": "高压釜 密封面 设计压力 报价"})
    assert asked == [([library["tech"]], [library["manual"]], 6)]
    titles = {s["title"] for s in rtqen(r)["sources"]}
    assert titles == {"高压釜操作规程.txt"}
    assert "128 万元" not in text_of(r) and "2.5 MPa" not in text_of(r)


def test_every_returned_chunk_is_checked_again(run_tool, make_user, library, kb, monkeypatch):
    """第三道：知识库不听话（回了范围外的东西），工具这边照样挡住。"""
    def leaky(question, dataset_ids, document_ids=None, top_k=8):
        return [
            Chunk(doc_id=library["quote"], doc_name="某客户报价单.txt", text="合同金额 128 万元", score=0.99),
            Chunk(doc_id=library["manual"], doc_name="高压釜操作规程.txt", text="密封面每次开釜后检查", page=1, score=0.5),
            Chunk(doc_id=library["spec"], doc_name="尼龙66聚合釜技术协议.txt", text="机密：设计压力 2.5 MPa", score=0.4),
        ]

    monkeypatch.setattr(kb, "retrieve", leaky)
    # 只许看操作规程和技术协议两份；技术协议里带「机密」的段落过不了最后一道
    access.install(allowed_scope=lambda db, user: (
        [library["tech"]], [library["manual"], library["spec"]], lambda c: "机密" not in c.text))
    user = make_user(permissions=["qa.internal"])
    r = run_tool(user, "search_knowledge", {"query": "高压釜"})
    text = text_of(r)
    assert "密封面每次开釜后检查" in text
    assert "128 万元" not in text and "2.5 MPa" not in text
    assert [s["title"] for s in rtqen(r)["sources"]] == ["高压釜操作规程.txt"]
    assert "128" not in str(r.structured_content)

    # 核对函数自己出错：宁可不给
    access.install(allowed_scope=lambda db, user: ([library["tech"]], None, lambda c: 1 / 0))
    r = run_tool(user, "search_knowledge", {"query": "高压釜 密封"})
    assert rtqen(r)["sources"] == [] and "没有搜到" in text_of(r)


def test_no_scope_means_no_search(run_tool, make_user, library, kb, monkeypatch):
    monkeypatch.setattr(kb, "retrieve", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该去查")))
    user = make_user(permissions=["qa.internal"])
    for scope in (([], None, lambda c: True), ([library["tech"]], [], lambda c: True)):
        access.install(allowed_scope=lambda db, user, scope=scope: scope)
        r = run_tool(user, "search_knowledge", {"query": "密封面"})
        assert "没有可以查的资料" in text_of(r) and rtqen(r)["sources"] == []


def test_default_scope_needs_qa_permission_and_can_be_narrowed_in_settings(run_tool, make_user, library, set_config, audit_rows):
    nobody = make_user(permissions=["translate"])
    r = run_tool(nobody, "search_knowledge", {"query": "密封面"})
    assert r.is_error and "密封面每次" not in text_of(r)       # 工具不在他的清单里
    assert audit_rows("tool.denied")

    user = make_user(permissions=["qa.public"])
    assert "128 万元" in text_of(run_tool(user, "search_knowledge", {"query": "报价 合同金额"}))
    set_config(access.CONFIG_DATASETS, library["tech"])
    r = run_tool(user, "search_knowledge", {"query": "报价 合同金额 密封面"}, session="s2")
    assert "128 万元" not in text_of(r) and "密封面每次" in text_of(r)


def test_kb_trouble_does_not_break_the_conversation(run_tool, make_user, library, kb, monkeypatch):
    monkeypatch.setattr(kb, "retrieve", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("connection refused")))
    user = make_user(permissions=["qa.internal"])
    r = run_tool(user, "search_knowledge", {"query": "密封面"})
    assert r.is_error and "资料库现在查不了" in text_of(r) and "connection refused" not in text_of(r)


def test_search_reports_progress(run_tool, make_user, library):
    seen: list[str] = []
    user = make_user(permissions=["qa.internal"])
    run_tool(user, "search_knowledge", {"query": "密封面"}, progress=lambda done, total, msg: seen.append(msg))
    assert len(seen) == 3 and "2 个资料库" in seen[0] and "核对" in seen[1]


# ── 打开原文 ──

def test_read_document_opens_consecutive_passages(run_tool, make_user, library):
    user = make_user(permissions=["qa.internal"])
    found = rtqen(run_tool(user, "search_knowledge", {"query": "升压速率"}))["sources"]
    hit = next(s for s in found if "升压速率" in s["text"])
    r = run_tool(user, "read_document", {"doc": hit["docRef"]})
    text = text_of(r)
    assert text.startswith("《高压釜操作规程.txt》（D1，共 7 段）")
    for part in ("第一页 总则", "密封面每次开釜后检查", "升压速率不超过", "附表：密封垫片规格"):
        assert part in text
    src = rtqen(r)["sources"]
    assert len(src) == 7 and [s["pageNo"] for s in src] == [1, 1, 2, 2, 3, 3, 3]
    # 搜索时编过号的那段，打开原文时还是那个号
    assert next(s["n"] for s in src if "升压速率" in s["text"]) == hit["n"]
    assert rtqen(r)["step"]["detail"] == "高压釜操作规程.txt · 第 1–3 页" and rtqen(r)["step"]["result"] == "读了 7 段"

    by_page = text_of(run_tool(user, "read_document", {"doc": "d1", "page": 3}))
    assert "第三页 泄压" in by_page and "第一页 总则" not in by_page and "升压速率" not in by_page
    # 从某一段前后开始读：它前面留两段
    around = rtqen(run_tool(user, "read_document", {"doc": "D1", "around": src[5]["n"]}))["sources"]
    assert [s["n"] for s in around] == [s["n"] for s in src[3:]]
    assert "缺 doc" in text_of(run_tool(user, "read_document", {"around": hit["n"]}))


def test_read_document_needs_a_ref_from_this_conversation(run_tool, make_user, library):
    user = make_user(permissions=["qa.internal"])
    assert "没有这个文档代号" in text_of(run_tool(user, "read_document", {"doc": "D1"}))
    assert "没有这个文档代号" in text_of(run_tool(user, "read_document", {"doc": library["quote"]}))   # 直接给文件编号也不行
    run_tool(user, "search_knowledge", {"query": "升压速率"})
    assert "升压速率" in text_of(run_tool(user, "read_document", {"doc": "D1"}))
    # 别的对话里的代号在这条对话里不认
    assert "没有这个文档代号" in text_of(run_tool(user, "read_document", {"doc": "D1"}, session="other"))


def test_read_document_rechecks_access_every_time(run_tool, make_user, library, kb, db):
    from app.modules.accounts.models import AppUser, Role

    user = make_user(permissions=["qa.internal"])
    run_tool(user, "search_knowledge", {"query": "升压速率"})
    assert "升压速率" in text_of(run_tool(user, "read_document", {"doc": "D1"}))

    # 文件被撤回（停用）
    kb.set_enabled(library["tech"], library["manual"], False)
    r = run_tool(user, "read_document", {"doc": "D1", "page": 2})
    assert "现在不能看" in text_of(r) and "升压速率" not in text_of(r)
    kb.set_enabled(library["tech"], library["manual"], True)

    # 资料那块说这份不让看了
    access.install(locate_document=lambda db, user, kb, doc_id: "")
    assert "现在不能看" in text_of(run_tool(user, "read_document", {"doc": "D1", "page": 3}))
    access.reset()

    # 范围里没有这份文件了
    access.install(allowed_scope=lambda db, user: ([library["tech"]], [library["spec"]], lambda c: True))
    assert "现在不能看" in text_of(run_tool(user, "read_document", {"doc": "D1", "around": 1}))
    access.reset()

    # 文件删了
    kb.delete_document(library["tech"], library["manual"])
    assert "现在不能看" in text_of(run_tool(user, "read_document", {"doc": "D1", "page": 1}))

    # 这个人的检索权限被收了：工具直接不给用
    role = db.get(Role, db.get(AppUser, user.id).role_id)
    role.permissions = []
    db.commit()
    assert run_tool(user, "read_document", {"doc": "D1"}).is_error


def test_documents_module_can_describe_chunks(run_tool, make_user, library):
    access.install(describe_chunk=lambda db, user, chunk: access.ChunkInfo(
        doc_id="our-doc-1", title="高压釜操作规程（2024 版）", file_name="规程.pdf", doc_category="手册",
        classification="Internal", project_no="HT-2024-018", year=2024))
    user = make_user(permissions=["qa.internal"])
    r = run_tool(user, "search_knowledge", {"query": "升压速率"})
    assert "《高压釜操作规程（2024 版）》（D1 · 手册 · 2024）" in text_of(r)
    s = rtqen(r)["sources"][0]
    assert (s["docId"], s["docCategory"], s["classification"], s["fileName"], s["projectNo"]) == (
        "our-doc-1", "手册", "Internal", "规程.pdf", "HT-2024-018")


# ── 编号表存库：重启、换进程都接得上 ──

def test_numbers_and_doc_codes_survive_a_restart(run_tool, make_user, library):
    """后端重启（内存清空）之后：同一段还是原来的编号，新的接着往下编，文档代号和「前后文」照样能用。"""
    user = make_user(permissions=["qa.internal"])
    first = rtqen(run_tool(user, "search_knowledge", {"query": "密封面 检查"}))["sources"]
    assert first and first[0]["n"] == 1
    registry.clear()                       # 进程重启：内存里什么都没有了
    again = rtqen(run_tool(user, "search_knowledge", {"query": "密封面 检查"}))["sources"]
    assert [(s["n"], s["docRef"]) for s in again] == [(s["n"], s["docRef"]) for s in first]
    registry.clear()
    new = rtqen(run_tool(user, "search_knowledge", {"query": "设计压力"}))["sources"]
    fresh = [s for s in new if s["n"] not in {f["n"] for f in first}]
    assert fresh and min(s["n"] for s in fresh) > max(s["n"] for s in first)
    registry.clear()
    ref = first[0]["docRef"]
    r = run_tool(user, "read_document", {"doc": ref})
    assert not r.is_error and "没有这个文档代号" not in text_of(r) and "密封面" in text_of(r)
    # 别的对话不受影响：还是从 1 编起
    other = rtqen(run_tool(user, "search_knowledge", {"query": "设计压力"}, session="s2"))["sources"]
    assert other[0]["n"] == 1


def test_two_processes_share_one_numbering_and_one_turn(app, db):
    """两个进程各有一份内存：靠库里那份对上（编号、文档代号、新的一轮）。"""
    from app.tools import store
    from app.tools.registry import Evidence, Registry

    key = "u1:s1"
    a, b = Registry().get(key), Registry().get(key)
    a.add("c1", lambda n: Evidence(n, "doc", "协议", "设计压力 2.5 MPa", doc_ref=a.ref_of("kb-1", dataset_id="ds", title="协议")))
    store.save(db, a)
    store.sync(db, b)
    assert b.get(1).text == "设计压力 2.5 MPa" and b.doc_of("D1").kb_doc_id == "kb-1"
    assert b.add("c1", lambda n: Evidence(n, "doc", "x", "x")).n == 1          # 同一段：原来的编号
    assert b.add("c2", lambda n: Evidence(n, "doc", "规程", "泄压")).n == 2 and b.ref_of("kb-2") == "D2"
    store.save(db, b)
    store.sync(db, a)
    assert a.get(2).text == "泄压" and a.ref_of("kb-2") == "D2" and a.add("c3", lambda n: Evidence(n, "doc", "y", "y")).n == 3
    store.save(db, a)

    # 新的一轮记在库里：另一个进程下次调用前就知道
    b.turn.same_calls["k"] = 2
    b.turn.block_seen.add("x")
    store.sync(db, b)
    assert b.turn.same_calls == {"k": 2}       # 轮数没变：不清
    db.rollback()
    store.bump_turn(key)
    store.sync(db, b)
    assert not b.turn.same_calls and not b.turn.block_seen and b.get(3) is not None

    # 没有新东西就不写库
    before = b.version
    store.save(db, b)
    assert b.version == before
    db.rollback()
    store.forget(key)
    c = Registry().get(key)
    store.sync(db, c)
    assert c.get(1) is None and c.add("c9", lambda n: Evidence(n, "doc", "z", "z")).n == 1


def test_a_new_user_turn_resets_the_per_turn_limits(run_tool, make_user, library):
    """两轮：同样的查询一轮里最多真查两次；用户又发了一句（对话那块的 begin_turn）之后可以再查。
    哪怕这时工具调用落在刚重启过的进程上（内存里没有这条对话）。"""
    import uuid
    from types import SimpleNamespace

    from app.modules.chat import service as chat_service

    user = make_user(permissions=["qa.internal"])
    qa_session = uuid.uuid4()                  # 身份令牌里记的就是我们这边的对话编号
    sid = str(qa_session)
    args = {"query": "聚合釜 设计压力"}
    for _ in range(2):
        assert rtqen(run_tool(user, "search_knowledge", args, session=sid))["sources"]
    blocked = run_tool(user, "search_knowledge", args, session=sid)
    assert "已经查过两次" in text_of(blocked) and rtqen(blocked)["sources"] == []

    chat_service.begin_turn(SimpleNamespace(id=user.id), qa_session)      # 第二轮：对话那块就是这么调的
    second = run_tool(user, "search_knowledge", args, session=sid)
    assert "已经查过两次" not in text_of(second) and rtqen(second)["sources"]

    # 再来一轮，这次本进程内存里没有这条对话（重启过 / 上一次落在别的进程）：新的一轮照样记得住
    run_tool(user, "search_knowledge", args, session=sid)
    assert "已经查过两次" in text_of(run_tool(user, "search_knowledge", args, session=sid))
    registry.clear()
    chat_service.begin_turn(SimpleNamespace(id=user.id), qa_session)
    assert rtqen(run_tool(user, "search_knowledge", args, session=sid))["sources"]


def test_search_also_looks_for_the_standard_terms(run_tool, make_user, library, kb, db, monkeypatch):
    """公司词表里的别名、审定过的中英对照并进搜索词；界面上还是原来那句；客户全名不给外部客户的检索用。"""
    from app.core.db import utcnow
    from app.modules.terms.models import Term
    from app.modules.vocab.models import VocabTerm

    asked: list[str] = []
    real = kb.retrieve
    monkeypatch.setattr(kb, "retrieve", lambda q, *a, **k: asked.append(q) or real(q, *a, **k))
    db.add_all([VocabTerm(vocab_key="common_term", value="高压釜", aliases="压力锅"),
                VocabTerm(vocab_key="customer_name", value="华东理工大学", aliases="华理"),
                Term(domain="设备", zh="密封面", en="sealing face", created_at=utcnow()),
                Term(domain="设备", zh="釜体", en="vessel body", created_at=utcnow()),
                Term(domain="设备", zh="压力锅", en="cooker", status="Pending", created_at=utcnow())])
    db.commit()
    r = run_tool(make_user(permissions=["qa.internal"]), "search_knowledge", {"query": "华理 压力锅 vessel body"})
    assert asked[0].startswith("华理 压力锅 vessel body ") and set(asked[0].split()[4:]) == {"高压釜", "华东理工大学", "釜体"}
    assert "高压釜报价" in text_of(r) and rtqen(r)["step"]["detail"] == "华理 压力锅 vessel body"
    run_tool(make_user(permissions=["qa.public"]), "search_knowledge", {"query": "华理 密封面"})
    assert asked[1] == "华理 密封面 sealing face"
    run_tool(make_user(permissions=["qa.internal"]), "search_knowledge", {"query": "升压速率"})
    assert asked[2] == "升压速率"
