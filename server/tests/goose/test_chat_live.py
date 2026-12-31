"""真连通：假模型 + 真的 goose + 真起的后端，核对聊天页收到的 SSE 事件。本机没有 goose 时自动跳过。"""
from __future__ import annotations

import json
import os
import re
import signal
import time
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.core import db as core_db
from app.core.identity import verify_tool_token
from app.goose import runner as goose_runner
from app.modules.chat.models import QaMessage, QaSession
from tests.goose.harness import kinds, of_kind, parse_sse, read_jsonl

pytestmark = pytest.mark.goose


def saved(session_id: str) -> list[QaMessage]:
    with core_db.session_scope() as db:
        rows = list(db.scalars(select(QaMessage).where(QaMessage.session_id == uuid.UUID(session_id))
                               .order_by(QaMessage.at)).all())
        db.expunge_all()
        return rows


def wait_for(cond, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = cond()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("等太久了")


@pytest.fixture()
def user(make_user):
    return make_user(permissions=["qa.internal"])


def test_model_is_told_beijing_time(live, user, fake_services, monkeypatch):
    """服务器容器的时区是 UTC；goose 告诉模型的「现在」要是北京时间，不然早上 8 点以前「今天」会写成昨天。"""
    monkeypatch.setenv("TZ", "UTC")
    live.ask(live.login(user.username), "你好")
    sent = json.dumps([r["body"] for r in read_jsonl(fake_services.log_dir / "requests.jsonl")], ensure_ascii=False)
    stamps = re.findall(r"<current-time>(.*?)</?current-time>", sent)
    assert stamps and all("+08:00" in s for s in stamps), stamps
    told = datetime.fromisoformat(re.sub(r" ([+-])", r"\1", stamps[-1].strip()))
    assert abs((told - datetime.now(timezone.utc)).total_seconds()) < 120


def test_hello_turn(live, user, fake_services):
    c = live.login(user.username)
    events = live.ask(c, "你好")
    ks = kinds(events)
    assert ks[:3] == ["meta", "step", "level"] and ks[-5:] == ["step", "evidence", "verify", "usage", "done"]
    assert set(ks[3:-5]) == {"delta"}
    # 假模型在 goose 里只有「不思考」一个值：档位定了，思考强度如实说没用上
    assert of_kind(events, "level")[0]["applied"] is False
    assert "".join(p["text"] for p in of_kind(events, "delta")) == "你好，我是假模型。"
    sid = events[0][1]["sessionId"]
    think = of_kind(events, "step")[-1]
    assert think["tool"] == "think" and think["status"] == "done" and think["more"] == "我先想一下，看看用户要什么。"
    assert of_kind(events, "usage")[0]["output"] == 30
    assert of_kind(events, "usage")[0]["size"] == 1000000                 # 模型容量按配置的 100 万
    (m,) = saved(sid)
    assert str(m.id) == events[-1][1]["messageId"] and m.answer == "你好，我是假模型。"
    assert [r["id"] for r in c.get("/api/qa-sessions").json()] == [sid]
    # 这个人的 goose 起在他自己的目录里
    assert (fake_services.root / str(user.id) / "root").is_dir()
    assert (fake_services.root / str(user.id) / "work" / sid).is_dir()
    # goose 交给模型的工具：只有我们点名的（加载技能关不掉），没有跑命令、写文件、装扩展那些
    tools = [t["function"]["name"] for t in read_jsonl(fake_services.log_dir / "requests.jsonl")[-1]["body"].get("tools") or []]
    assert sorted(tools) == ["load_skill", "steward__ask_user", "steward__kb_search"]


def test_tool_turn_with_approval(live, user, fake_services):
    c = live.login(user.username)
    first = live.ask(c, "请查资料：高压釜密封")
    assert kinds(first) == ["meta", "step", "level", "delta", "delta", "step", "ask", "done"]
    sid = first[0][1]["sessionId"]
    call = first[5][1]
    assert (call["tool"], call["label"], call["detail"], call["status"]) == ("kb_search", "搜资料", "高压釜 密封", "running")
    card = of_kind(first, "ask")[0]
    assert card["question"] == "助手要用「搜资料」：高压釜 密封。允许吗？"
    assert "允许这一次" in [o["label"] for o in card["options"]]
    assert read_jsonl(fake_services.log_dir / "tool_calls.jsonl") == []          # 没批准之前工具没被调

    second = live.ask(c, "允许这一次", sid)                                        # 聊天页点选项就是这么发的
    ks = kinds(second)
    assert ks[:3] == ["meta", "step", "step"] and ks[-4:] == ["evidence", "verify", "usage", "done"]
    steps = [p for p in of_kind(second, "step") if p["id"] == call["id"]]
    assert steps[0]["status"] == "running"
    assert any("正在查第 2 个资料库" in s["detail"] for s in steps)                # 工具中途报的进度
    assert steps[-1]["status"] == "done" and steps[-1]["result"] == "1 条"
    art = of_kind(second, "artifact")[0]
    assert art["kind"] == "table" and art["step"] == call["id"] and art["rows"] == [["高压釜操作规程.pdf", "12"]]
    answer = "".join(p["text"] for p in of_kind(second, "delta"))
    assert answer == "密封面每次开釜后都要检查，压力不超过 10 MPa [1]。"
    used = of_kind(second, "evidence")[0]["used"]
    assert used[0]["n"] == 1 and used[0]["title"] == "高压釜操作规程.pdf" and used[0]["highlights"]
    assert of_kind(second, "verify")[0] == {"cited": 1, "checked": 1, "verified": 1, "issues": [], "missingRefs": []}

    # 工具收到的身份：就是这个人、这条对话
    (tool_call,) = read_jsonl(fake_services.log_dir / "tool_calls.jsonl")
    ident = verify_tool_token(tool_call["authorization"])
    assert ident.user_id == user.id and ident.session_id == sid
    # 卡片数据只给界面：模型看到的工具结果里没有
    last_request = json.dumps(read_jsonl(fake_services.log_dir / "requests.jsonl")[-1], ensure_ascii=False)
    assert "密封面每次开釜后检查" in last_request and "查到的资料" not in last_request and "rtqen" not in last_request

    rows = saved(sid)
    assert len(rows) == 2 and rows[0].payload["answered"] == "允许这一次" and rows[1].answer == answer
    assert rows[1].payload["artifacts"][0]["kind"] == "table"


def test_tool_asks_the_user_turn_stops_and_the_answer_continues_the_same_session(live, user, fake_services, monkeypatch):
    """工具停下来问用户（ask_user）：真 goose 上，问题卡出来、这一问被停掉（假模型这时还想接着写一大段）；
    用户的回答是同一个 goose 会话里的下一问，模型那时还看得到刚才的工具调用和结果。"""
    from app.goose.settings import goose_settings
    from app.modules.chat.turns import manager

    monkeypatch.setattr(goose_settings, "goose_mode", "auto")                    # 工具不用批准，只看工具自己问的这一种
    c = live.login(user.username)
    first = live.ask(c, "帮我报价，先问问用户哪一台")
    ks = kinds(first)
    assert ks[-2:] == ["ask", "done"] and "error" not in ks
    sid = first[0][1]["sessionId"]
    card = of_kind(first, "ask")[0]
    assert card["question"] == "要哪一台？" and [o["label"] for o in card["options"]] == ["50L 加氢釜", "100L 反应釜"]
    assert "".join(p["text"] for p in of_kind(first, "delta")) == "我先确认一下。"   # 问了以后模型接着写的没有发出来
    step = [p for p in of_kind(first, "step") if p["tool"] == "ask_user"][-1]
    assert step["status"] == "done" and step["result"] == "2 个选项，等你选"
    (row,) = saved(sid)
    assert row.payload["ask"]["question"] == "要哪一台？" and "answered" not in row.payload
    wait_for(lambda: manager.runs.get(uuid.UUID(sid)) is None)                    # goose 那边真的停了，没有等它写完 199 句
    assert c.get(f"/api/chat/pending?sessionId={sid}").json() == {"running": False, "ask": None, "options": []}

    second = live.ask(c, "50L 加氢釜", sid)
    assert second[-1][0] == "done" and "error" not in kinds(second)
    assert "".join(p["text"] for p in of_kind(second, "delta")) == "你好，我是假模型。"
    rows = saved(sid)
    assert len(rows) == 2 and rows[0].payload["answered"] == "50L 加氢釜"
    with core_db.session_scope() as db:
        assert len({s.goose_session_id for s in db.scalars(select(QaSession)).all()}) == 1   # 没有另开 goose 会话
    # 模型收到的最后一个请求：前面那次工具调用和它的结果都还在，后面跟着用户的回答
    msgs = read_jsonl(fake_services.log_dir / "requests.jsonl")[-1]["body"]["messages"]
    roles = [m["role"] for m in msgs]
    call_at = next(i for i, m in enumerate(msgs) if m["role"] == "assistant" and m.get("tool_calls"))
    assert msgs[call_at]["tool_calls"][0]["function"]["name"].endswith("ask_user")
    tool_at = next(i for i, m in enumerate(msgs) if m["role"] == "tool")
    assert tool_at > call_at and "问题已经交给用户" in json.dumps(msgs[tool_at], ensure_ascii=False)
    assert roles[-1] == "user" and "50L 加氢釜" in json.dumps(msgs[-1], ensure_ascii=False)
    assert "rtqen" not in json.dumps(msgs, ensure_ascii=False)                    # 问题卡只给界面
    # 重新打开对话：停下来问的那一轮按我们存的给，卡片还在、写着答了什么
    turns = c.get(f"/api/qa-sessions/{sid}/timeline").json()["turns"]
    asked = json.loads(next(t["payload"] for t in turns if t.get("payload") and "ask" in json.loads(t["payload"])))
    assert asked["ask"]["question"] == "要哪一台？" and asked["answered"] == "50L 加氢釜"


def test_cancel_by_disconnect_saves_half_answer_and_session_stays_usable(live, user, fake_services):
    c = live.login(user.username)
    sid = None
    text = ""
    with c.stream("POST", "/api/chat/completions", json={"question": "慢慢说"}) as r:
        buf = ""
        for chunk in r.iter_text():
            buf += chunk
            events = parse_sse(buf)
            sid = events[0][1]["sessionId"] if events else None
            text = "".join(p["text"] for p in of_kind(events, "delta"))
            if "第 3 句。" in text:
                break                                   # 聊天页的「停止」：把连接断开
    assert sid
    rows = wait_for(lambda: [m for m in saved(sid) if m.payload.get("interrupted")])
    m = rows[0]
    assert m.question == "慢慢说" and m.answer.startswith("第 1 句。第 2 句。第 3 句。")
    assert len(m.answer) < len("第 199 句。") * 100            # goose 真的停了，没有说完
    assert m.payload["steps"][0]["more"].startswith("想第 1 点。")
    from app.modules.chat.turns import manager
    wait_for(lambda: manager.runs.get(uuid.UUID(sid)) is None)
    # 明确的停止接口：没有在答的时候返回 false
    assert c.post("/api/chat/stop", json={"sessionId": sid}).json() == {"stopped": False}
    # 同一条对话接着能问
    events = live.ask(c, "你好", sid)
    assert events[-1][0] == "done" and "".join(p["text"] for p in of_kind(events, "delta")) == "你好，我是假模型。"


def test_stop_endpoint_ends_the_stream_normally(live, user):
    import threading

    c = live.login(user.username)
    c2 = live.login(user.username) if False else c
    got: dict = {}

    def listen() -> None:
        with c.stream("POST", "/api/chat/completions", json={"question": "慢慢说"}) as r:
            buf = ""
            for chunk in r.iter_text():
                buf += chunk
                got["events"] = parse_sse(buf)

    t = threading.Thread(target=listen)
    t.start()
    wait_for(lambda: of_kind(got.get("events") or [], "delta"))
    sid = got["events"][0][1]["sessionId"]
    assert c2.post("/api/chat/stop", json={"sessionId": sid}).json() == {"stopped": True}
    t.join(20)
    assert not t.is_alive() and got["events"][-1][0] == "done"          # 喊停也算正常结束
    assert saved(sid)[0].payload["interrupted"] is True


def test_history_reload_from_goose(live, user, fake_services):
    c = live.login(user.username)
    sid = live.ask(c, "你好")[0][1]["sessionId"]
    live.ask(c, "请查资料：高压釜密封", sid)
    live.ask(c, "允许这一次", sid)
    live.ask(c, "你好", sid)
    rows = saved(sid)
    assert len(rows) == 4
    # 把我们存的第一条回答改掉：时间线里还是 goose 存的原话，说明聊天内容是从 goose 重发来的
    with core_db.session_scope() as db:
        db.get(QaMessage, rows[0].id).answer = "（我们这边存的被改过）"

    def check() -> None:
        tl = c.get(f"/api/qa-sessions/{sid}/timeline").json()
        turns = tl["turns"]
        assert [t["text"] for t in turns if t["role"] == "user"] == ["你好", "请查资料：高压釜密封", "允许这一次", "你好"]
        bots = [t for t in turns if t["role"] == "assistant"]
        assert bots[0]["text"] == "你好，我是假模型。" and bots[0]["messageId"] == str(rows[0].id)
        p0 = json.loads(bots[0]["payload"])
        assert p0["kind"] == "assistant" and p0["steps"][0]["more"] == "我先想一下，看看用户要什么。"
        assert p0["seconds"] is not None and p0["tokens"] == 30               # 用时和 token 是我们存的
        # 停下来问过用户的那一问：确认卡、回的话、接着做出来的卡片和依据都在
        ask_p, final_p = json.loads(bots[1]["payload"]), json.loads(bots[2]["payload"])
        assert ask_p["ask"]["question"].startswith("助手要用「搜资料」") and ask_p["answered"] == "允许这一次"
        assert final_p["artifacts"][0]["kind"] == "table" and final_p["evidence"]["used"][0]["n"] == 1
        assert bots[3]["text"] == "你好，我是假模型。" and bots[3]["messageId"] == str(rows[3].id)

    check()
    # 后端那份 goose 重启以后（闲置被关、机器重启）：历史还在，照样重发出来
    inst = goose_runner.get_runner().get(user.id)
    old_pid = inst.process.pid
    os.kill(old_pid, signal.SIGKILL)
    wait_for(lambda: inst.process.returncode is not None)
    check()
    assert goose_runner.get_runner().get(user.id).process.pid != old_pid
    # 重开的会话接着能用，工具拿到的还是这个人的身份（新发的令牌）
    live.ask(c, "请查资料：再查一次", sid)
    events = live.ask(c, "允许这一次", sid)
    assert events[-1][0] == "done" and of_kind(events, "artifact")
    calls = read_jsonl(fake_services.log_dir / "tool_calls.jsonl")
    assert len(calls) == 2
    assert all(verify_tool_token(x["authorization"]).user_id == user.id for x in calls)
    with core_db.session_scope() as db:
        assert db.get(QaSession, uuid.UUID(sid)).goose_session_id      # 还是原来那个 goose 会话
    assert of_kind(events, "notice") == []


def test_each_user_gets_their_own_goose_and_cannot_open_others_history(live, make_user, fake_services):
    a, b = make_user(permissions=["qa.internal"]), make_user(permissions=["qa.internal"])
    ca, cb = live.login(a.username), live.login(b.username)
    sid = live.ask(ca, "你好")[0][1]["sessionId"]
    live.ask(cb, "你好")
    runner = goose_runner.get_runner()
    ia, ib = runner.get(a.id), runner.get(b.id)
    assert ia.process.pid != ib.process.pid and ia.root_dir != ib.root_dir
    assert cb.get(f"/api/qa-sessions/{sid}/timeline").status_code == 404
    assert cb.post("/api/chat/stop", json={"sessionId": sid}).status_code == 404


def test_model_down_becomes_error_event(live, user, fake_services, monkeypatch):
    from app.goose.settings import goose_settings

    c = live.login(user.username)
    # 模型地址指到一个没人听的端口：这一轮以 error 事件收场，不挂着不动，也不把 goose 的英文报错当回答
    monkeypatch.setattr(goose_settings, "openai_host", "http://127.0.0.1:9")
    events = live.ask(c, "你好")
    assert events[-1][0] == "error" and events[-1][1]["code"] == "MODEL_UNAVAILABLE"
    assert "连不上公司的模型" in events[-1][1]["message"]
    assert of_kind(events, "replace")[-1] == {"text": ""}
    assert saved(events[0][1]["sessionId"]) == []


def test_whole_chain_with_our_real_tools(live, user, fake_services, kb, monkeypatch):
    """不用假工具：goose 连后端自己的 /mcp（app/tools），带着我们发的身份令牌，查的是这个人看得到的资料。"""
    pytest.importorskip("app.tools.server")
    from app.goose.settings import goose_settings

    monkeypatch.setattr(goose_settings, "steward_mcp_url", f"{live.base}/mcp")
    monkeypatch.setattr(goose_settings, "goose_mode", "auto")              # 我们自己的工具不用每次问
    ds = kb.ensure_dataset("tech", "技术资料")
    kb.add_text(ds, "高压釜操作规程.txt", "密封面每次开釜后检查，发现划痕要研磨。设计压力 10 MPa。")
    c = live.login(user.username)
    events = live.ask(c, "请查资料：高压釜密封")
    assert events[-1][0] == "done", events
    assert "ask" not in kinds(events) and of_kind(events, "notice") == []
    steps = [p for p in of_kind(events, "step") if p["tool"] == "search_knowledge"]
    assert steps and steps[0]["status"] == "running" and steps[-1]["status"] == "done"
    # 这一步的名字和右边那句结果是工具自己报的（工具认出了令牌里的人，才会走到这一步）
    assert steps[-1]["label"] == "搜索资料" and steps[-1]["result"]
    m = saved(events[0][1]["sessionId"])[0]
    assert "interrupted" not in m.payload and [x["tool"] for x in m.payload["steps"]] == ["think", "search_knowledge"]
    # 查不查得到要看资料那块给这个人算出的可见范围；查到了的话，依据要按引用进「用到的」
    if steps[-1]["result"].startswith("找到"):
        used = of_kind(events, "evidence")[0]["used"]
        assert [u["n"] for u in used] == [1] and used[0]["title"] == "高压釜操作规程.txt"
        assert of_kind(events, "verify")[0]["verified"] == 1


# ── 技能和规矩（真 goose）────────────────────────────────────

def _system_prompts(fake_services) -> list[str]:
    """goose 发给模型的每个带工具的请求里的系统提示词（起标题的那种请求不算）。"""
    out = []
    for q in read_jsonl(fake_services.log_dir / "requests.jsonl"):
        body = q["body"]
        if body.get("tools"):
            out.append("\n".join(str(m.get("content")) for m in body["messages"] if m.get("role") == "system"))
    return out


def test_skills_and_rules_reach_the_model_and_load_skill_works(live, make_user, fake_services):
    """这个人角色能用的技能进了 goose 的技能清单、规矩进了系统提示词、模型能用 load_skill 拿到技能全文；
    「每个工具都问」的模式下加载技能也不去问用户。"""
    from app.modules.skills.models import AssistantSkill, SkillUse

    u = make_user(role="presales")
    c = live.login(u.username)
    events = live.ask(c, "请 用技能 quotation 报个价", skill="quotation")
    ks = kinds(events)
    assert "ask" not in ks and ks[-1] == "done", ks
    steps = of_kind(events, "step")
    load = [s for s in steps if s["tool"] == "load_skill"]
    assert load and load[0]["label"] == "加载技能" and load[0]["detail"] == "quotation" and load[-1]["status"] == "done"
    answer = "".join(p["text"] for p in of_kind(events, "delta"))
    assert answer.startswith("技能看过了：# Loaded Skill: quotation")           # goose 把技能全文交给了模型

    system = _system_prompts(fake_services)[0]
    assert "你是上海霍桐实验仪器有限公司自己开发的企业智能助手" in system          # 规矩（.goosehints）进了系统提示词
    assert "标注编号" in system and f"提问人：{u.display_name}" in system
    assert "- quotation: " in system and "报价答复与成本估算" in system            # 技能清单里有它
    assert "- company-profile: " in system                                       # 不进「＋」清单的照样给模型
    assert "Reference goose documentation" not in system and "DuckDuckGo" not in system    # goose 自带的两个被盖掉了
    # 这一问点名的技能：话在用户那一句前面
    reqs = [q["body"] for q in read_jsonl(fake_services.log_dir / "requests.jsonl") if q["body"].get("tools")]
    users = [str(m.get("content")) for m in reqs[0]["messages"] if m.get("role") == "user"]
    assert any("name 填 quotation" in t for t in users)

    with core_db.session_scope() as db:
        uses = db.execute(select(AssistantSkill.code).join(SkillUse, SkillUse.skill_id == AssistantSkill.id)).all()
    assert [code for (code,) in uses] == ["quotation"]

    # 卸载以后的下一问：清单里没有它了（goose 每一问都重新读工作文件夹）
    assert c.delete("/api/skill-store/quotation/install").status_code == 200
    live.ask(c, "你好", events[0][1]["sessionId"])
    assert "- quotation: " not in _system_prompts(fake_services)[-1]
    assert "- datasheet: " in _system_prompts(fake_services)[-1]


def test_a_customer_sees_no_internal_skills(live, make_user, fake_services):
    u = make_user(permissions=["qa.public"], kind="Customer")
    c = live.login(u.username)
    events = live.ask(c, "你好")
    assert kinds(events)[-1] == "done"
    system = _system_prompts(fake_services)[0]
    assert "企业智能助手" in system
    assert "- quotation: " not in system and "- datasheet: " not in system
