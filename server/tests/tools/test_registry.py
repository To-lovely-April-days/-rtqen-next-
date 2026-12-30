"""每条对话一份的引用编号表。"""
from __future__ import annotations

import json
import threading

from app.tools.registry import Evidence, Registry, conversation_key


def _ev(title: str):
    return lambda n: Evidence(n, "doc", title, f"{title} 的内容")


def test_same_key_keeps_its_number():
    conv = Registry().get("u1:s1")
    a = conv.add("c1", _ev("a"))
    b = conv.add("c2", _ev("b"))
    assert (a.n, b.n) == (1, 2)
    assert conv.add("c1", _ev("换了内容也不重编")).n == 1 and conv.get(1).title == "a"
    assert conv.add("c3", _ev("c")).n == 3


def test_doc_refs_are_stable_and_case_insensitive():
    conv = Registry().get("u1:s1")
    assert conv.ref_of("kb-doc-1", dataset_id="ds1", title="协议") == "D1"
    assert conv.ref_of("kb-doc-2", title="规程") == "D2"
    assert conv.ref_of("kb-doc-1") == "D1"
    assert conv.doc_of(" d2 ").kb_doc_id == "kb-doc-2" and conv.doc_of("D9") is None
    # 后来才知道在哪个库：补上
    conv.ref_of("kb-doc-2", dataset_id="ds2")
    assert conv.doc_of("D2").dataset_id == "ds2"


def test_conversations_do_not_share_numbers():
    reg = Registry()
    reg.get("u1:s1").add("c1", _ev("a"))
    reg.get("u1:s1").add("c2", _ev("b"))
    assert reg.get("u2:s1").add("c9", _ev("x")).n == 1
    assert reg.get("u1:s2").add("c9", _ev("x")).n == 1
    assert reg.get("u1:s1").add("c3", _ev("c")).n == 3


def test_begin_turn_clears_turn_state_but_not_numbers():
    reg = Registry()
    conv = reg.get("u1:s1")
    conv.add("c1", _ev("a"))
    conv.turn.block_seen.add("x")
    conv.turn.same_calls["k"] = 2
    reg.begin_turn("u1:s1")
    assert not conv.turn.block_seen and not conv.turn.same_calls
    assert conv.add("c1", _ev("a")).n == 1 and conv.add("c2", _ev("b")).n == 2
    reg.begin_turn("没有这条对话")       # 不报错


def test_snapshot_is_plain_json_and_restores():
    reg = Registry()
    conv = reg.get("u1:s1")
    conv.ref_of("kb-doc-1", dataset_id="ds1", title="协议", doc_id="our-1")
    conv.add("c1", lambda n: Evidence(n, "doc", "协议", "设计压力 2.5 MPa", doc_ref="D1", kb_doc_id="kb-doc-1", page_no=3))
    conv.add("web:https://a", lambda n: Evidence(n, "web", "网页", "摘要", url="https://a"))
    state = json.loads(json.dumps(reg.snapshot("u1:s1"), ensure_ascii=False))

    other = Registry()
    back = other.restore("u1:s1", state)
    assert back.get(1).text == "设计压力 2.5 MPa" and back.get(1).page_no == 3 and back.get(2).url == "https://a"
    assert back.doc_of("D1").doc_id == "our-1" and back.ref_of("kb-doc-1") == "D1" and back.ref_of("kb-doc-2") == "D2"
    assert back.add("c1", _ev("x")).n == 1 and back.add("c5", _ev("y")).n == 3
    assert reg.snapshot("没有") is None


def test_old_conversations_are_dropped_when_there_are_too_many():
    reg = Registry(max_conversations=3)
    for i in range(5):
        reg.get(f"u:{i}").add("c", _ev("a"))
    assert reg.peek("u:0") is None and reg.peek("u:1") is None and reg.peek("u:4") is not None
    reg.drop("u:4")
    assert reg.peek("u:4") is None


def test_numbering_is_safe_under_concurrent_calls():
    conv = Registry().get("u1:s1")
    got: list[int] = []

    def work(i: int) -> None:
        for j in range(200):
            got.append(conv.add(f"c{j}", _ev(str(j))).n)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(set(got)) == list(range(1, 201))
    assert all(conv.keys[f"c{j}"] == conv.evidence[conv.keys[f"c{j}"]].n for j in range(200))


def test_evidence_card_has_the_fields_the_chat_page_reads():
    card = Evidence(3, "doc", "协议", "正文", doc_id="d1", page_no=2, doc_ref="D1", score=0.8).to_card()
    for key in ("n", "kind", "title", "url", "priceId", "docId", "chunkId", "section", "pageNo", "docCategory", "fileName",
                "projectNo", "classification", "text", "highlights"):
        assert key in card
    assert card["n"] == 3 and card["pageNo"] == 2 and card["highlights"] == [] and card["chunkId"] is None


def test_begin_turn_takes_user_and_session_and_a_bare_session_id_is_not_enough():
    """键是「人:会话编号」。给（人, 会话编号）或拼好的键都找得到；只给会话编号找不到（以前说明里写错过）。"""
    reg = Registry()
    conv = reg.get("u1", "s1")
    assert conv is reg.get(conversation_key("u1", "s1")) is reg.peek("u1", "s1")
    conv.turn.same_calls["k"] = 2
    reg.begin_turn("s1")
    assert conv.turn.same_calls == {"k": 2}
    reg.begin_turn("u1", "s1")
    assert not conv.turn.same_calls
    conv.turn.same_calls["k"] = 2
    reg.begin_turn(conversation_key("u1", "s1"))
    assert not conv.turn.same_calls
    assert reg.snapshot("u1", "s1") is not None
    reg.drop("u1", "s1")
    assert reg.peek("u1", "s1") is None


def test_restore_ignores_fields_it_no_longer_knows():
    reg = Registry()
    state = {"evidence": [{"n": 4, "kind": "doc", "title": "t", "text": "x", "以前有的字段": 1}], "keys": {"c": 4},
             "docRefs": [{"ref": "D1", "kb_doc_id": "k", "dataset_id": None, "title": "t", "old": 1}], "nextN": 2}
    conv = reg.restore("u1:s1", state)
    assert conv.get(4).title == "t" and conv.doc_of("D1").kb_doc_id == "k"
    assert conv.add("new", _ev("n")).n == 5
