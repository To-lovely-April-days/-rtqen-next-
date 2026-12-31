"""对话接口（不起真 goose，事件照录下来的线上样子演）。"""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import select

from app.core.identity import verify_tool_token
from app.goose.acp import events_from_frames
from app.goose.settings import goose_settings
from app.modules.chat.models import QaMessage, QaSession
from tests.chat.conftest import ask
from tests.goose.harness import kinds, load_frames, of_kind

AUTO_RESUME = "接着做：刚才连接断了一下，从中断的地方继续，前面查到的直接用，不用重新查。"


def wait_until(cond, timeout: float = 5.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "等太久了"
        time.sleep(0.02)


def messages(db, session_id):
    db.expire_all()
    return list(db.scalars(select(QaMessage).where(QaMessage.session_id == uuid.UUID(session_id))
                           .order_by(QaMessage.at)).all())


# ── 权限 ────────────────────────────────────────────────

def test_needs_login_and_qa_permission(client, chat_as, audit_rows):
    assert client.post("/api/chat/completions", json={"question": "你好"}).status_code == 401
    c = chat_as(permissions=["doc.upload"])
    r = c.post("/api/chat/completions", json={"question": "你好"})
    assert r.status_code == 403
    assert r.json() == {"code": "FORBIDDEN", "message": "你的角色没有问答权限。本次请求已被记录。"}
    row = audit_rows("authz.denied", username=c.user.username)[-1]
    assert row.result == "Denied" and "qa.*" in json.dumps(row.detail, ensure_ascii=False)


def test_public_only_user_can_chat(chat_as):
    assert "done" in kinds(ask(chat_as(permissions=["qa.public"]), "你好"))


def test_blank_question_is_rejected(chat):
    r = chat.post("/api/chat/completions", json={"question": "   "})
    assert r.status_code == 422 and r.json()["code"] == "QUESTION_REQUIRED"
    assert chat.post("/api/chat/completions", json={}).status_code == 422


# ── 一轮回答 ─────────────────────────────────────────────

def test_hello_turn_stream_and_saved_message(chat, fake_goose, db, audit_rows):
    events = ask(chat, "你好", level="deep", filters={"query": "你好", "kbIds": None, "docCategory": None},
                 attachmentIds=None, forcedIntent=None, browserTab=None, projectId=None, skill=None,
                 pptTemplate=None, off=None, drawing=None)
    assert kinds(events) == ["meta", "step", "level", "delta", "delta", "delta", "step", "evidence", "verify", "usage",
                             "done"]
    # 选的是深度：假 goose 没有思考强度可调，照实说没用上
    assert of_kind(events, "level") == [{"level": "deep", "auto": False, "reason": None, "effort": None, "applied": False}]
    assert of_kind(events, "step")[-1]["detail"] == "深度 · 想了 0 秒" or of_kind(events, "step")[-1]["detail"].startswith("深度 · ")
    meta = events[0][1]
    assert meta["intent"] == "assistant" and uuid.UUID(meta["sessionId"])
    assert "".join(p["text"] for p in of_kind(events, "delta")) == "你好，我是假模型。"
    done = events[-1][1]
    rows = messages(db, meta["sessionId"])
    assert [str(m.id) for m in rows] == [done["messageId"]]
    m = rows[0]
    assert (m.question, m.answer, m.intent) == ("你好", "你好，我是假模型。", "assistant")
    assert m.payload["kind"] == "assistant" and m.payload["level"] == "deep" and m.payload["prompt"] == 0
    assert m.payload["tokens"] == 30 and "interrupted" not in m.payload
    s = db.get(QaSession, uuid.UUID(meta["sessionId"]))
    assert (s.title, s.user_id, s.goose_session_id) == ("你好", chat.user.id, "g-1")
    assert audit_rows("qa.assistant.complete", username=chat.user.username)


def test_new_goose_session_gets_only_named_tools_and_identity(chat, fake_goose, monkeypatch):
    monkeypatch.setattr(goose_settings, "steward_mcp_url", "http://steward.test/mcp")
    sid = ask(chat, "你好")[0][1]["sessionId"]
    exts = fake_goose.acp.new_sessions[0]["enabled_extensions"]
    assert [e["type"] for e in exts] == ["mcp"]                      # 默认不开 goose 自带的跑命令、写文件
    server = exts[0]["server"]
    assert (server["type"], server["name"], server["url"]) == ("http", "steward", "http://steward.test/mcp")
    header = server["headers"][0]
    assert header["name"] == "Authorization" and header["value"].startswith("Bearer ")
    ident = verify_tool_token(header["value"])
    assert ident.user_id == chat.user.id and ident.session_id == sid   # 令牌里记的是我们这边的对话编号
    assert fake_goose.acp.new_sessions[0]["cwd"].endswith(sid)         # 每条对话自己的工作文件夹


def test_developer_tools_only_when_configured(chat, fake_goose, monkeypatch):
    monkeypatch.setattr(goose_settings, "goose_developer_tools", ["shell", "write"])
    ask(chat, "你好")
    exts = fake_goose.acp.new_sessions[0]["enabled_extensions"]
    assert exts[0] == {"type": "platform", "name": "developer", "available_tools": ["shell", "write"]}
    assert exts[1]["type"] == "mcp"


def test_customer_account_never_gets_developer_tools(chat_as, fake_goose, monkeypatch):
    monkeypatch.setattr(goose_settings, "goose_developer_tools", ["shell"])
    ask(chat_as(permissions=["qa.public"], kind="Customer"), "你好")
    assert [e["type"] for e in fake_goose.acp.new_sessions[0]["enabled_extensions"]] == ["mcp"]


def test_second_question_reuses_session(chat, fake_goose, db):
    sid = ask(chat, "你好")[0][1]["sessionId"]
    events = ask(chat, "你好呀", sid)
    assert events[0][1]["sessionId"] == sid
    assert len(fake_goose.acp.new_sessions) == 1 and fake_goose.acp.loads == []     # 令牌还新鲜，不用重开
    assert [s for s, _ in fake_goose.acp.prompts] == ["g-1", "g-1"]
    assert [m.payload["prompt"] for m in messages(db, sid)] == [0, 1]
    assert [r["id"] for r in chat.get("/api/qa-sessions").json()] == [sid]


def test_someone_elses_session_id_starts_a_new_session(chat, chat_as):
    sid = ask(chat, "你好")[0][1]["sessionId"]
    other = chat_as(permissions=["qa.internal"])
    assert ask(other, "你好", sid)[0][1]["sessionId"] != sid


def test_skill_goes_to_model_as_context_block_not_into_saved_question(chat, fake_goose, db):
    sid = ask(chat, "帮我写方案", skill="tech-agreement")[0][1]["sessionId"]
    blocks = fake_goose.acp.prompts[0][1]
    assert len(blocks) == 2 and blocks[0]["text"].startswith("<rtqen-context>")
    assert "点名要用技能「技术协议与偏离答复」" in blocks[0]["text"] and "name 填 tech-agreement" in blocks[0]["text"]
    assert blocks[1] == {"type": "text", "text": "帮我写方案"}
    assert messages(db, sid)[0].question == "帮我写方案"
    assert db.get(QaSession, uuid.UUID(sid)).skill_code == "tech-agreement"
    # 没有的技能（或这个人不能用的）：不往提示里写
    ask(chat, "再写一份", skill="no-such-skill")
    assert len(fake_goose.acp.prompts[1][1]) == 1


def test_each_new_question_tells_listeners_a_turn_began(chat, fake_goose):
    from app.modules.chat import service

    seen = []
    listener = lambda me, session_id: seen.append((me.username, str(session_id)))  # noqa: E731
    service.register_turn_listener(listener)
    try:
        sid = ask(chat, "请查资料：高压釜密封")[0][1]["sessionId"]
        ask(chat, "允许这一次", sid)                 # 接着刚才那一问做，不算新的一轮
        ask(chat, "你好", sid)
    finally:
        service._turn_listeners.remove(listener)
    assert seen == [(chat.user.username, sid)] * 2


def test_turn_context_is_visible_to_tools_while_running(chat, fake_goose):
    from app.modules.chat import service
    from app.modules.chat.turns import turn_context

    seen = {}

    def spy(db, me, session, body):
        seen["ctx"] = turn_context(session.id)
        return "附件：a.pdf"

    service.register_prompt_context(spy)
    try:
        sid = ask(chat, "你好", filters={"query": "你好", "kbIds": ["k1"], "docCategory": "规程"}, off=["web"])[0][1]["sessionId"]
    finally:
        service._prompt_context.remove(spy)
    assert seen["ctx"]["filters"]["kbIds"] == ["k1"] and seen["ctx"]["off"] == ["web"]
    assert "附件：a.pdf" in fake_goose.acp.prompts[0][1][0]["text"]
    assert turn_context(sid) is None                    # 答完就没有了


# ── 工具要批准 ───────────────────────────────────────────

def test_tool_turn_asks_then_continues_when_option_is_sent_as_next_message(chat, fake_goose, db, audit_rows):
    first = ask(chat, "请查资料：高压釜密封")
    assert kinds(first) == ["meta", "step", "level", "delta", "delta", "step", "ask", "done"]
    sid = first[0][1]["sessionId"]
    card = of_kind(first, "ask")[0]
    assert card["question"] == "助手要用「搜资料」：高压釜 密封。允许吗？"
    assert [o["label"] for o in card["options"]] == ["一直允许", "允许这一次", "这次不允许", "一直不允许"]
    ask_row = messages(db, sid)[0]
    assert str(ask_row.id) == first[-1][1]["messageId"]
    assert ask_row.payload["ask"]["question"] == card["question"] and "answered" not in ask_row.payload
    assert ask_row.answer.startswith(card["question"]) and "· 允许这一次" in ask_row.answer
    assert audit_rows("qa.assistant.ask", username=chat.user.username)
    state = chat.get(f"/api/chat/pending?sessionId={sid}").json()
    assert state["ask"]["question"] == card["question"] and state["options"][1] == {
        "optionId": "allow_once", "kind": "allow_once", "label": "允许这一次"}

    # 聊天页点了选项：把选项上的字当下一句话发来
    second = ask(chat, "允许这一次", sid)
    assert fake_goose.acp.permission_answers == ["allow_once"]
    assert len(fake_goose.acp.prompts) == 1                       # 没有另起一问，是接着刚才那一问
    assert kinds(second)[:3] == ["meta", "step", "step"]
    assert second[2][1]["id"] == "call_fake_1" and second[2][1]["status"] == "running"
    assert "artifact" in kinds(second) and kinds(second)[-4:] == ["evidence", "verify", "usage", "done"]
    assert of_kind(second, "artifact")[0]["step"] == "call_fake_1"
    assert of_kind(second, "evidence")[0]["used"][0]["title"] == "高压釜操作规程.pdf"
    assert of_kind(second, "verify")[0]["verified"] == 1
    rows = messages(db, sid)
    assert len(rows) == 2 and rows[0].payload["answered"] == "允许这一次"
    assert (rows[1].question, rows[1].answer) == ("允许这一次", "密封面每次开釜后都要检查，压力不超过 10 MPa [1]。")
    assert rows[1].payload["prompt"] == rows[0].payload["prompt"] == 0
    assert chat.get(f"/api/chat/pending?sessionId={sid}").json() == {"running": False, "ask": None, "options": []}


def test_tool_ask_shows_a_card_stops_the_turn_and_the_answer_is_the_next_question(chat, fake_goose, db):
    """工具自己停下来问用户（ask_user）：出问题卡，这一轮停下；用户点的选项是下一问，不是「让不让用工具」那种回话。"""
    from tests.chat.conftest import ASK_CARD

    first = ask(chat, "帮我报价，先问用户")
    ks = kinds(first)
    assert ks[-2:] == ["ask", "done"] and "error" not in ks and "verify" not in ks
    sid = first[0][1]["sessionId"]
    assert of_kind(first, "ask")[0] == ASK_CARD
    assert "".join(p["text"] for p in of_kind(first, "delta")) == "我先确认一下。"       # 问了以后模型再写的字没有发出来
    step = [p for p in of_kind(first, "step") if p["id"] == "call_a1"][-1]
    assert step["status"] == "done" and step["result"] == "2 个选项，等你选"
    wait_until(lambda: fake_goose.acp.cancels == ["g-1"])                              # goose 那边这一问被停掉了
    wait_until(lambda: chat.get(f"/api/chat/pending?sessionId={sid}").json()["running"] is False)
    (row,) = messages(db, sid)
    assert str(row.id) == first[-1][1]["messageId"]
    assert row.payload["ask"] == ASK_CARD and "answered" not in row.payload and "interrupted" not in row.payload
    assert row.answer == "要哪一台？\n· 50L 加氢釜\n· 100L 反应釜"
    # 不是等 goose 回话的那种：没有挂着的确认
    assert chat.get(f"/api/chat/pending?sessionId={sid}").json() == {"running": False, "ask": None, "options": []}

    second = ask(chat, "50L 加氢釜", sid)
    assert kinds(second)[-1] == "done" and "error" not in kinds(second)
    assert len(fake_goose.acp.prompts) == 2 and fake_goose.acp.prompts[1][0] == "g-1"   # 同一个 goose 会话里的下一问
    assert fake_goose.acp.prompts[1][1][-1]["text"].endswith("50L 加氢釜")
    assert fake_goose.acp.permission_answers == []
    db.expire_all()
    rows = messages(db, sid)
    assert len(rows) == 2 and rows[0].payload["answered"] == "50L 加氢釜"
    assert rows[1].payload["prompt"] == rows[0].payload["prompt"] + 1
    # 再问一句：前面那张卡的回答不会被改掉
    ask(chat, "你好", sid)
    db.expire_all()
    assert messages(db, sid)[0].payload["answered"] == "50L 加氢釜"


def test_reject_option(chat, fake_goose, db):
    sid = ask(chat, "请查资料：高压釜密封")[0][1]["sessionId"]
    events = ask(chat, "这次不允许", sid)
    assert fake_goose.acp.permission_answers == ["reject_once"]
    step = [p for p in of_kind(events, "step") if p["id"] == "call_fake_1"][-1]
    assert step["status"] == "error" and step["result"] == "没有同意"
    assert messages(db, sid)[1].answer == "那就不查了。"


def test_other_text_instead_of_option_drops_the_ask_and_starts_a_new_turn(chat, fake_goose, db):
    sid = ask(chat, "请查资料：高压釜密封")[0][1]["sessionId"]
    events = ask(chat, "你好", sid)
    assert fake_goose.acp.permission_answers == [None] and fake_goose.acp.cancels == ["g-1"]
    assert len(fake_goose.acp.prompts) == 2
    assert "".join(p["text"] for p in of_kind(events, "delta")) == "你好，我是假模型。"
    rows = messages(db, sid)
    assert rows[0].payload["answered"] == "你好" and [r.payload["prompt"] for r in rows] == [0, 1]


def test_explicit_answer_endpoint(chat, fake_goose):
    sid = ask(chat, "请查资料：高压釜密封")[0][1]["sessionId"]
    assert chat.post("/api/chat/answer", json={"sessionId": sid, "optionId": "nope"}).status_code == 422
    r = chat.post("/api/chat/answer", json={"sessionId": sid, "optionId": "allow_always"})
    assert r.status_code == 200 and "event: artifact" in r.text and "event: done" in r.text
    assert fake_goose.acp.permission_answers == ["allow_always"]
    r = chat.post("/api/chat/answer", json={"sessionId": sid, "optionId": "allow_once"})
    assert r.status_code == 409 and r.json()["code"] == "NO_PENDING_ASK"


def test_stop_endpoint_drops_a_pending_ask(chat, chat_as, fake_goose, db):
    sid = ask(chat, "请查资料：高压釜密封")[0][1]["sessionId"]
    other = chat_as(permissions=["qa.internal"])
    assert other.post("/api/chat/stop", json={"sessionId": sid}).status_code == 404
    assert chat.post("/api/chat/stop", json={"sessionId": sid}).json() == {"stopped": True}
    assert fake_goose.acp.cancels == ["g-1"]
    assert "停止" in messages(db, sid)[0].payload["answered"]
    assert chat.post("/api/chat/stop", json={"sessionId": sid}).json() == {"stopped": False}


# ── 出错 ────────────────────────────────────────────────

def test_mid_stream_error_is_delivered_as_error_event(chat, fake_goose, db):
    events = ask(chat, "这次会出错")
    assert kinds(events) == ["meta", "step", "level", "error"]
    assert events[-1][1]["code"] == "INTERNAL_ERROR" and "接着做" in events[-1][1]["message"]
    assert messages(db, events[0][1]["sessionId"]) == []            # 什么都没做出来，不留空回答


def test_goose_unavailable_is_a_clear_error_event(chat, fake_goose):
    fake_goose.unavailable = "还没有配置公司模型的地址（OPENAI_HOST）。"
    events = ask(chat, "你好")
    assert events[-1] == ("error", {"code": "GOOSE_UNAVAILABLE", "message": "还没有配置公司模型的地址（OPENAI_HOST）。"})
    # 修好以后同一条对话接着能问
    fake_goose.unavailable = None
    assert "done" in kinds(ask(chat, "你好", events[0][1]["sessionId"]))


def test_lost_goose_session_starts_fresh_with_a_notice(chat, fake_goose, db):
    sid = ask(chat, "你好")[0][1]["sessionId"]
    fake_goose.instances[str(chat.user.id)].opened.clear()          # 像是 goose 重启过
    fake_goose.acp.lost = True
    events = ask(chat, "你好", sid)
    assert of_kind(events, "notice") == [{"message": "这条对话助手那边的记录找不到了，已经把最近几轮重新告诉它，更早的它不记得。"}]
    assert "用户：你好" in str(fake_goose.acp.prompts[-1][1][0])
    db.expire_all()
    assert db.get(QaSession, uuid.UUID(sid)).goose_session_id == "g-2"


def test_chat_moved_from_the_old_system_goes_on_with_what_was_said(chat, fake_goose, db):
    """老系统搬过来的对话没有 goose 的会话编号：接着问时把最近几轮告诉助手，旧的引用编号去掉；下一问就不用再带。"""
    s = QaSession(user_id=chat.user.id, company_id=chat.user.company_id, title="老对话")
    db.add(s)
    db.flush()
    db.add(QaMessage(session_id=s.id, question="反应釜多大", answer="50L [1][2]，设计压力 10 MPa [3]。"))
    db.commit()
    events = ask(chat, "你好", str(s.id))
    assert "done" in kinds(events) and of_kind(events, "notice") == []
    sent = str(fake_goose.acp.prompts[0][1])
    assert "反应釜多大" in sent and "50L，设计压力 10 MPa。" in sent and "[1]" not in sent
    ask(chat, "你好", str(s.id))
    assert "反应釜多大" not in str(fake_goose.acp.prompts[1][1])
    turns = chat.get(f"/api/qa-sessions/{s.id}/timeline").json()
    assert "反应釜多大" in str(turns) and "rtqen-context" not in str(turns)


def test_reopening_session_after_goose_restart_refreshes_identity(chat, fake_goose, monkeypatch):
    monkeypatch.setattr(goose_settings, "steward_mcp_url", "http://steward.test/mcp")
    sid = ask(chat, "你好")[0][1]["sessionId"]
    fake_goose.instances[str(chat.user.id)].opened.clear()
    ask(chat, "你好", sid)
    load = fake_goose.acp.loads[0]
    assert load["session_id"] == "g-1" and len(fake_goose.acp.new_sessions) == 1
    token = load["mcp_servers"][0]["headers"][0]["value"]
    assert verify_tool_token(token).session_id == sid


def test_tools_get_a_long_time_limit_on_new_and_reopened_sessions(chat, fake_goose, monkeypatch):
    monkeypatch.setattr(goose_settings, "goose_tool_timeout", 1234)
    sid = ask(chat, "你好")[0][1]["sessionId"]
    assert fake_goose.acp.new_sessions[0]["enabled_extensions"][0]["timeout"] == 1234
    fake_goose.instances[str(chat.user.id)].opened.clear()
    ask(chat, "你好", sid)
    assert fake_goose.acp.loads[0]["mcp_servers"][0]["_meta"] == {"timeout": 1234}      # 重开时 goose 只认这里
    assert type(goose_settings).model_fields["goose_tool_timeout"].default >= 1800


def test_logging_in_again_puts_a_fresh_token_into_the_session(chat, fake_goose, login_as, db):
    """重新登录以后老令牌作废：接着问同一条对话时要把会话重开一下，换上新令牌，工具才用得了。"""
    from app.core.errors import ApiError
    from app.core.identity import user_from_tool_token

    sid = ask(chat, "你好")[0][1]["sessionId"]
    old = fake_goose.acp.new_sessions[0]["enabled_extensions"][0]["server"]["headers"][0]["value"]
    ask(chat, "你好", sid)
    assert fake_goose.acp.loads == [] and user_from_tool_token(db, old).id == chat.user.id      # 同一次登录不用重开
    again = login_as(chat.user.username)
    chat.headers.update({"Authorization": f"Bearer {again.token}", "X-Terminal-Id": again.terminal_id})
    ask(chat, "你好", sid)
    (load,) = fake_goose.acp.loads
    new = load["mcp_servers"][0]["headers"][0]["value"]
    db.rollback()
    assert user_from_tool_token(db, new).id == chat.user.id
    with pytest.raises(ApiError) as e:
        user_from_tool_token(db, old)
    assert e.value.code == "SESSION_SUPERSEDED"
    ask(chat, "你好", sid)
    assert len(fake_goose.acp.loads) == 1


# ── 清单、历史、改名、删除 ──────────────────────────────────

def test_list_rename_hide_delete(chat, chat_as, db):
    a = ask(chat, "第一条对话的问题很长" * 8)[0][1]["sessionId"]
    b = ask(chat, "你好")[0][1]["sessionId"]
    rows = chat.get("/api/qa-sessions").json()
    assert [r["id"] for r in rows] == [b, a]
    assert set(rows[0]) == {"id", "title", "createdAt", "updatedAt", "projectId", "local"} and rows[0]["local"] is None
    assert len(rows[1]["title"]) == 40                                # 标题取问题的前 40 个字

    other = chat_as(permissions=["qa.internal"])
    assert other.get("/api/qa-sessions").json() == []
    assert other.put(f"/api/qa-sessions/{a}", json={"title": "x"}).status_code == 404
    assert other.get(f"/api/qa-sessions/{a}/timeline").status_code == 404
    assert other.get(f"/api/qa-sessions/{a}").status_code == 404

    assert chat.put(f"/api/qa-sessions/{a}", json={"title": "  高压釜  方案 "}).json()["title"] == "高压釜 方案"
    assert chat.put(f"/api/qa-sessions/{a}", json={"title": " "}).status_code == 422

    assert chat.post("/api/qa-sessions/hide", json={"ids": []}).status_code == 400
    assert other.post("/api/qa-sessions/hide", json={"ids": [a]}).json() == {"hidden": 0}
    assert chat.post("/api/qa-sessions/hide", json={"ids": [a, a]}).json() == {"hidden": 1}
    assert [r["id"] for r in chat.get("/api/qa-sessions").json()] == [b]
    assert chat.delete(f"/api/qa-sessions/{b}").status_code == 204
    assert chat.get("/api/qa-sessions").json() == []
    db.expire_all()
    assert db.get(QaSession, uuid.UUID(a)).hidden_at is not None      # 只是藏起来，记录还在
    assert len(messages(db, a)) == 1


def test_set_project(chat, db):
    from app.modules.chat import service

    sid = ask(chat, "你好")[0][1]["sessionId"]
    pid = chat.post("/api/chat-projects", json={"name": "加氢中试"}).json()["id"]
    assert chat.put(f"/api/qa-sessions/{sid}/project", json={"projectId": pid}).status_code == 204
    assert chat.get("/api/qa-sessions").json()[0]["projectId"] == pid
    # 不是自己的项目（随便一个编号）：按「没有这个项目」
    assert chat.put(f"/api/qa-sessions/{sid}/project", json={"projectId": str(uuid.uuid4())}).status_code == 404
    deny = lambda db_, me, project_id: False  # noqa: E731
    service.register_project_check(deny)
    try:
        assert chat.put(f"/api/qa-sessions/{sid}/project", json={"projectId": str(uuid.uuid4())}).status_code == 404
    finally:
        service._project_checks.remove(deny)
    assert chat.put(f"/api/qa-sessions/{sid}/project", json={"projectId": None}).status_code == 204
    assert chat.get("/api/qa-sessions").json()[0]["projectId"] is None


def test_timeline_replays_from_goose_with_our_ids_and_feedback(chat, fake_goose, db):
    sid = ask(chat, "你好")[0][1]["sessionId"]
    mid = str(messages(db, sid)[0].id)
    assert chat.post(f"/api/qa-sessions/messages/{mid}/feedback", json={"helpful": False, "reason": "wrong"}).status_code == 204
    # goose 重发的历史：字和我们存的不一样，好认出来用的是哪边的
    fake_goose.acp.history = [e for e in events_from_frames(load_frames("load"))][:3]
    fake_goose.acp.history[2].text = "你好，我是 goose 存的那份。"
    tl = chat.get(f"/api/qa-sessions/{sid}/timeline").json()
    assert tl["resume"] is None and [t["role"] for t in tl["turns"]] == ["user", "assistant"]
    user, bot = tl["turns"]
    assert (user["id"], user["text"], user["kind"]) == (f"q{mid}", "你好", "qa")
    assert bot["text"] == "你好，我是 goose 存的那份。"                 # 聊天内容以 goose 的为准
    assert (bot["id"], bot["messageId"], bot["helpful"], bot["feedbackReason"]) == (f"a{mid}", mid, False, "wrong")
    assert set(bot) >= {"kind", "id", "role", "text", "sources", "payload", "genSessionId", "templateName", "at",
                        "intent", "messageId", "helpful", "feedbackReason"}
    payload = json.loads(bot["payload"])                              # 界面拿到的是 JSON 文字
    assert payload["kind"] == "assistant" and payload["steps"][0]["more"] == "我先想一下，看看用户要什么。"
    assert payload["tokens"] == 30 and payload["seconds"] is not None   # 用时、token 是我们存的
    assert fake_goose.acp.loads[0]["session_id"] == "g-1"

    # ?source=saved：只按我们存的
    saved = chat.get(f"/api/qa-sessions/{sid}/timeline?source=saved").json()["turns"]
    assert saved[1]["text"] == "你好，我是假模型。"


def test_timeline_falls_back_to_saved_rows(chat, fake_goose, db):
    sid = ask(chat, "请查资料：高压釜密封")[0][1]["sessionId"]
    ask(chat, "允许这一次", sid)
    # goose 用不了
    fake_goose.unavailable = "没装"
    turns = chat.get(f"/api/qa-sessions/{sid}/timeline").json()["turns"]
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant"]
    assert [t["text"] for t in turns if t["role"] == "user"] == ["请查资料：高压釜密封", "允许这一次"]
    ask_payload = json.loads(turns[1]["payload"])
    assert ask_payload["ask"]["question"].startswith("助手要用") and ask_payload["answered"] == "允许这一次"
    final = json.loads(turns[3]["payload"])
    assert final["artifacts"][0]["kind"] == "table" and final["evidence"]["used"][0]["n"] == 1
    # goose 能用，但中间停下来问过用户的那一问照我们存的原样给（确认卡和回的话都在）
    fake_goose.unavailable = None
    fake_goose.acp.history = events_from_frames(load_frames("load"))[3:9]
    again = chat.get(f"/api/qa-sessions/{sid}/timeline").json()["turns"]
    assert [t["text"] for t in again] == [t["text"] for t in turns]
    # goose 的历史和我们存的对不上（比如它整理过上下文）：按我们存的
    fake_goose.acp.history = events_from_frames(load_frames("load"))[:3]
    assert len(chat.get(f"/api/qa-sessions/{sid}/timeline").json()["turns"]) == 4


def test_timeline_from_goose_only_when_nothing_saved(chat, fake_goose, db):
    sid = ask(chat, "你好")[0][1]["sessionId"]
    for m in messages(db, sid):
        db.delete(m)
    db.commit()
    fake_goose.acp.history = events_from_frames(load_frames("load"))
    turns = chat.get(f"/api/qa-sessions/{sid}/timeline").json()["turns"]
    assert [t["text"] for t in turns if t["role"] == "user"] == ["你好", "请查资料：高压釜密封", "慢慢说", "请查资料：再来", "你好"]
    assert turns[1]["messageId"] is None and json.loads(turns[3]["payload"])["artifacts"][0]["kind"] == "table"


def test_old_messages_endpoint_and_hidden_internal_state(chat, db):
    sid = ask(chat, "你好")[0][1]["sessionId"]
    m = messages(db, sid)[0]
    m.payload = {**m.payload, "pending": {"messages": ["很长的现场"]}, "checkpoint": {"x": 1},
                 "artifacts": [{"kind": "block", "draft": "d1", "history": [{"rev": 1}]}]}
    db.commit()
    rows = chat.get(f"/api/qa-sessions/{sid}").json()
    assert set(rows[0]) == {"id", "question", "rewrittenQuery", "answer", "sources", "payload", "intent",
                            "noResultHints", "helpful", "at"}
    p = json.loads(rows[0]["payload"])
    assert "pending" not in p and "checkpoint" not in p and p["waiting"] is True
    assert "history" not in p["artifacts"][0]


def test_feedback_rules(chat, chat_as, db):
    from app.modules.chat import service

    sid = ask(chat, "你好")[0][1]["sessionId"]
    mid = messages(db, sid)[0].id
    url = f"/api/qa-sessions/messages/{mid}/feedback"
    calls = []
    listener = lambda db_, me, m, helpful, reason, comment, notify: calls.append((helpful, reason, comment, notify))  # noqa: E731
    service.register_feedback_listener(listener)
    try:
        assert chat_as(permissions=["qa.internal"]).post(url, json={"helpful": True}).status_code == 404
        assert chat.post(url, json={"helpful": False, "reason": "答非所问，没看懂", "notify": True}).status_code == 204
        row = messages(db, sid)[0]
        assert (row.helpful, row.feedback_reason) == (False, "other")      # 对不上选项的一句话当补充说明
        assert chat.post(url, json={"helpful": False, "reason": "no_docs", "comment": "缺规程"}).status_code == 204
        assert messages(db, sid)[0].feedback_reason == "no_docs"
        assert chat.post(url, json={"helpful": True, "reason": "wrong"}).status_code == 204
        row = messages(db, sid)[0]
        assert (row.helpful, row.feedback_reason) == (True, None)
    finally:
        service._feedback_listeners.remove(listener)
    assert calls == [(False, "other", "答非所问，没看懂", True), (False, "no_docs", "缺规程", False), (True, "wrong", None, False)]
    assert chat.post(f"/api/qa-sessions/messages/{uuid.uuid4()}/feedback", json={"helpful": True}).status_code == 404


def test_pid_block_save_and_history(chat, db):
    sid = ask(chat, "你好")[0][1]["sessionId"]
    m = messages(db, sid)[0]
    m.payload = {**m.payload, "artifacts": [
        {"kind": "block", "block": "pid", "draft": "call_9", "title": "流程图", "note": "", "data": {"v": 1}},
        {"kind": "block", "block": "chart", "draft": "call_8", "title": "图", "note": "", "data": {}}]}
    db.commit()
    url = f"/api/qa-sessions/{sid}/blocks/call_9"
    assert chat.put(url, json={"data": {"v": 2}, "note": "加了一个阀"}).json() == {"rev": 2}
    assert chat.put(url, json={"data": {"v": 3}, "note": "又改"}).json() == {"rev": 2}       # 一分钟内的改动算同一版
    card = messages(db, sid)[0].payload["artifacts"][0]
    assert card["data"] == {"v": 3} and card["lastNote"] == "又改"
    hist = chat.get(url + "/history").json()
    assert len(hist) == 1 and hist[0]["rev"] == 1 and hist[0]["data"] == {"v": 1}
    assert chat.put(url, json={"note": "x"}).status_code == 400
    assert chat.put(f"/api/qa-sessions/{sid}/blocks/call_8", json={"data": {}}).status_code == 400   # 只有管道仪表图能改
    assert chat.put(f"/api/qa-sessions/{sid}/blocks/nope", json={"data": {}}).status_code == 404


def test_session_for_tool_resolves_our_session(chat, db):
    from app.core.identity import issue_tool_token, user_from_tool_token
    from app.modules.chat import service

    sid = ask(chat, "你好")[0][1]["sessionId"]
    me = user_from_tool_token(db, "Bearer " + issue_tool_token(chat.user.id, sid))
    assert str(service.session_for_tool(db, me).id) == sid
    me2 = user_from_tool_token(db, issue_tool_token(chat.user.id, "g-1"))          # 给 goose 的编号也认
    assert str(service.session_for_tool(db, me2).id) == sid
    stranger = user_from_tool_token(db, issue_tool_token(chat.user.id, str(uuid.uuid4())))
    assert service.session_for_tool(db, stranger) is None


# ── 追问时引前几轮的编号 ───────────────────────────────────

def _kb_turn(chat) -> str:
    sid = ask(chat, "请查资料：高压釜密封")[0][1]["sessionId"]
    ask(chat, "允许这一次", sid)
    return sid


def test_followup_can_cite_a_source_from_an_earlier_turn(chat, fake_goose, db):
    sid = _kb_turn(chat)
    events = ask(chat, "第一条再说说", sid)
    assert len(fake_goose.acp.prompts) == 2
    ev = of_kind(events, "evidence")[0]
    assert [c["n"] for c in ev["used"]] == [1] and ev["used"][0]["title"] == "高压釜操作规程.pdf"
    verify = of_kind(events, "verify")[0]
    assert verify["missingRefs"] == [] and (verify["cited"], verify["verified"], verify["issues"]) == (1, 1, [])
    saved = messages(db, sid)[-1].payload
    assert saved["evidence"]["used"][0]["n"] == 1 and saved["verify"]["missingRefs"] == []
    # 数字和前一轮那条原文对不上：照样核出来
    wrong = of_kind(ask(chat, "说错数", sid), "verify")[0]
    assert wrong["missingRefs"] == [] and [i["value"] for i in wrong["issues"]] == ["12 MPa"]


def test_prior_evidence_prefers_the_tools_table_full_text(chat, fake_goose, db):
    from app.core.deps import build_current_user
    from app.modules.accounts.models import AppUser
    from app.modules.chat import service
    from app.tools.models import ToolConvItem
    from app.tools.registry import conversation_key

    sid = _kb_turn(chat)
    me = build_current_user(db, chat.user.id, check_session=False)
    cards, cut = service.prior_evidence(me, uuid.UUID(sid))
    assert [c["n"] for c in cards] == [1] and cut == set()
    # 我们存的只剩开头一段（当时没被引用）：标成「原文不全」
    m = messages(db, sid)[-1]
    card = {**m.payload["evidence"]["used"][0], "n": 5, "text": "头" * 160}
    m.payload = {**m.payload, "evidence": {"used": m.payload["evidence"]["used"], "other": [card]}}
    db.commit()
    cards, cut = service.prior_evidence(me, uuid.UUID(sid))
    assert [c["n"] for c in cards] == [1, 5] and cut == {5}
    # 工具那块的编号表里有全文：以它为准
    db.add(ToolConvItem(conv_key=conversation_key(me.id, sid), kind="e", code="5", n=5, ekey="k5",
                        data={"n": 5, "kind": "doc", "title": "全文.pdf", "text": "全" * 500}))
    db.commit()
    cards, cut = service.prior_evidence(me, uuid.UUID(sid))
    assert cut == set() and cards[1]["title"] == "全文.pdf" and len(cards[1]["text"]) == 500
    # 别人的对话不给
    other = build_current_user(db, db.scalar(select(AppUser.id).where(AppUser.id != chat.user.id)), check_session=False)
    assert service.prior_evidence(other, uuid.UUID(sid)) == ([], set())


# ── 画图栏改过的图，重开对话还在 ──────────────────────────────

def test_timeline_keeps_the_edited_drawing_over_goose_replay(chat, fake_goose, db):
    from app.goose.translate import ReplayTurn
    from app.modules.chat import service

    sid = ask(chat, "你好")[0][1]["sessionId"]
    m = messages(db, sid)[0]
    pid = {"kind": "block", "block": "pid", "draft": "call_9", "title": "流程图", "note": "", "data": {"v": 1}}
    table = {"kind": "table", "title": "表", "step": "call_9"}
    m.payload = {**m.payload, "artifacts": [pid, table]}
    db.commit()
    url = f"/api/qa-sessions/{sid}/blocks/call_9"
    assert chat.put(url, json={"data": {"v": 2}, "note": "加了一个阀"}).json() == {"rev": 2}
    rows = messages(db, sid)
    # goose 重发的是工具当时交出来的原样
    replay = [ReplayTurn("你好", "你好，我是假模型。", {"kind": "assistant", "steps": [], "artifacts": [
        dict(pid), dict(table), {"kind": "block", "block": "chart", "draft": "call_10", "data": {}}]})]
    turns = service.build_timeline(rows, replay, "2026-01-01T00:00:00+00:00")
    arts = json.loads(turns[1]["payload"])["artifacts"]
    assert arts[0]["data"] == {"v": 2} and arts[0]["rev"] == 2 and "history" not in arts[0]
    assert arts[1] == table and arts[2]["draft"] == "call_10"        # 别的卡片照 goose 的
    # goose 那边一张都没有：全用我们存的
    replay[0].payload["artifacts"] = []
    arts = json.loads(service.build_timeline(rows, replay, "x")[1]["payload"])["artifacts"]
    assert arts[0]["rev"] == 2 and len(arts) == 2
    # 再存一次是接在改过的那版上
    assert chat.put(url, json={"data": {"v": 3}}).json() == {"rev": 2}
    assert chat.get(url + "/history").json()[0]["data"] == {"v": 1}


# ── 答完以后：没用上资料、数字核对不上 ───────────────────────────

def test_answer_listener_and_no_result_hints(chat, fake_goose, db, audit_rows):
    from app.modules.chat import service

    seen: list[tuple] = []

    def listener(db_, me, message, info):
        seen.append((message.question, info.no_evidence, info.unverified, info.searches, info.cited, me.username))

    def broken(db_, me, message, info):
        message.answer = "被弄坏的"
        db_.flush()
        raise RuntimeError("这一块坏了")

    service.register_answer_listener(listener)
    service.register_answer_listener(broken)
    try:
        sid = ask(chat, "白查一下")[0][1]["sessionId"]
        m = messages(db, sid)[-1]
        assert json.loads(m.no_result_hints) == ["反应釜 夹套"]
        assert m.answer == "资料里没有找到这方面的内容。"            # 坏掉的那一块写的被撤了，回答照存
        assert seen[-1] == ("白查一下", True, False, ["反应釜 夹套"], 0, chat.user.username)
        assert chat.get(f"/api/qa-sessions/{sid}").json()[-1]["noResultHints"] == m.no_result_hints
        assert audit_rows("qa.assistant.complete")[-1] is not None

        # 查了、也引用了：不记缺口；数字对不上的那一轮报 unverified
        sid = _kb_turn(chat)
        assert messages(db, sid)[-1].no_result_hints is None
        assert seen[-1][:5] == ("允许这一次", False, False, ["高压釜 密封"], 1)
        n = len(seen)
        ask(chat, "说错数", sid)
        assert seen[-1][:5] == ("说错数", False, True, [], 1) and len(seen) == n + 1
        assert messages(db, sid)[-1].no_result_hints is None

        # 停下来问用户的那一段、出错的、没查资料的闲聊
        n = len(seen)
        ask(chat, "请查资料：再来")                                   # 只到确认卡
        ask(chat, "出错")
        assert len(seen) == n
        ask(chat, "你好")
        assert seen[-1][:5] == ("你好", False, False, [], 0)
    finally:
        service._answer_listeners.remove(listener)
        service._answer_listeners.remove(broken)


def test_turn_end_listener_is_called_however_the_turn_ends(chat, fake_goose, monkeypatch):
    """答完、出错、工具停下来问用户，都要叫；goose 停下来等批准的不算结束，批准了、做完才叫。"""
    from app.modules.chat import service

    ended: list[uuid.UUID] = []

    def boom(sid):
        raise RuntimeError("一块出错不耽误别的")

    monkeypatch.setattr(service, "_turn_end_listeners", [boom, ended.append])
    for question in ("你好", "出错", "先问用户"):
        sid = uuid.UUID(ask(chat, question)[0][1]["sessionId"])
        wait_until(lambda: ended == [sid])
        ended.clear()
    waiting = ask(chat, "请查资料：高压釜密封")[0][1]["sessionId"]
    assert chat.get(f"/api/chat/pending?sessionId={waiting}").json()["ask"] and ended == []
    ask(chat, "允许这一次", waiting)
    wait_until(lambda: ended == [uuid.UUID(waiting)])
