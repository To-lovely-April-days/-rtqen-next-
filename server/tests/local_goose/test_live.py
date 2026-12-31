"""真连通：真的后端、真的 goose（由替身客户端起）、假模型。本机没有 goose 时自动跳过。"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core import db as core_db
from app.goose import runner as goose_runner
from app.goose.settings import goose_settings
from app.modules.chat.models import QaMessage
from app.modules.chat.turns import manager
from app.modules.local_goose.link import links
from tests.goose.harness import kinds, of_kind, parse_sse, read_jsonl

pytestmark = pytest.mark.goose


def do(*calls) -> str:
    return "做【" + json.dumps(list(calls), ensure_ascii=False) + "】"


def shell(command: str) -> list:
    return ["shell", {"command": command}]


def ask(client, question: str, sid: str | None = None, **body):
    with client.stream("POST", "/api/chat/completions", json={
            "sessionId": sid, "question": question, "local": {"deviceId": "pc-1"}, **body}) as r:
        text = "".join(r.iter_text())
    assert r.status_code == 200, text
    return parse_sse(text)


def answer(client, sid: str, card: dict, option: str = "allow_once"):
    r = client.post("/api/chat/answer", json={"sessionId": sid, "askId": card["action"]["askId"], "optionId": option})
    assert r.status_code == 200, r.text
    return parse_sse(r.text)


def card_of(events) -> dict:
    (card,) = of_kind(events, "ask")
    return card


def text_of(events) -> str:
    return "".join(p["text"] for p in of_kind(events, "delta"))


def rows_of(sid: str) -> list[QaMessage]:
    with core_db.session_scope() as db:
        rows = list(db.scalars(select(QaMessage).where(QaMessage.session_id == uuid.UUID(sid)).order_by(QaMessage.at)))
        db.expunge_all()
        return rows


def wait_for(cond, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := cond():
            return value
        time.sleep(0.05)
    raise AssertionError("等太久了")


@pytest.fixture()
def here(live, user, model_log, pcs):
    """登录好、电脑连上了。返回 (客户端, 电脑)。"""
    c = live.login(user.username)
    pc = pcs(c).connect()
    assert pc.up.is_set(), (pc.bye, pc.status)
    return c, pc


def test_command_asks_first_and_runs_in_the_work_folder(here, user, model_log, audit_rows):
    c, pc = here
    command = "pwd > where.txt\necho 第二行"
    first = ask(c, do(shell(command)))
    sid = first[0][1]["sessionId"]
    where = {"deviceId": "pc-1", "deviceName": "小王的电脑", "folder": pc.folder}
    assert first[0][1]["local"] == where
    card = card_of(first)
    assert card["question"] == "助手要在这台电脑上跑一条命令，允许吗？"
    assert [o["label"] for o in card["options"]] == ["允许这一次", "这次不允许"]
    a = card["action"]
    assert a == {"askId": a["askId"], "kind": "shell", "deviceName": "小王的电脑", "folder": pc.folder, "command": command,
                 "path": None, "content": None, "before": None, "after": None, "outside": None, "truncated": False, "waiting": 0}
    out = Path(pc.folder) / "where.txt"
    assert not out.exists()
    got = c.get("/api/chat/pending", params={"sessionId": sid}).json()
    assert got["ask"] == card and [o["optionId"] for o in got["options"]] == ["allow_once", "reject_once"]
    # 一直允许、别的卡的编号、不带编号，都不行，也都没有跑
    for body, code, status in (({"askId": a["askId"], "optionId": "allow_always"}, "BAD_OPTION", 422),
                               ({"askId": a["askId"], "answer": "允许这一次"}, "BAD_OPTION", 422),
                               ({"askId": str(uuid.uuid4()), "optionId": "allow_once"}, "ASK_CHANGED", 409),
                               ({"optionId": "allow_once"}, "ASK_CHANGED", 409)):
        r = c.post("/api/chat/answer", json={"sessionId": sid, **body})
        assert (r.status_code, r.json()["code"]) == (status, code)
    assert not out.exists()

    second = answer(c, sid, card)
    assert text_of(second) == "做完了。" and second[-1][0] == "done"
    assert Path(out.read_text().strip()).resolve() == Path(pc.folder).resolve()
    rows = rows_of(sid)
    assert rows[0].payload["ask"]["action"] == a and rows[0].payload["answered"] == "允许这一次"
    (log,) = audit_rows("qa.local.ask")
    assert log.result == "Success" and log.username == user.username
    detail = log.detail if isinstance(log.detail, dict) else json.loads(log.detail)
    assert detail["command"] == command and detail["decision"] == "同意" and detail["deviceId"] == "pc-1"
    assert (len(audit_rows("local.link.open")), audit_rows("qa.assistant.ask")) == (1, [])

    # 清单带着在哪台电脑；历史按存的给
    assert c.get("/api/qa-sessions").json()[0]["local"] == where
    line = c.get(f"/api/qa-sessions/{sid}/timeline").json()
    assert line["local"] == where and line["turns"]
    # 给模型的工具：自带的只有这三个和加载技能
    tools = [t["function"]["name"] for t in read_jsonl(model_log)[-1]["body"]["tools"]]
    assert {t for t in tools if not t.startswith("steward__")} == {"shell", "write", "edit", "load_skill"}
    # 服务器上没有为他起 goose
    assert goose_runner._runner is None or not goose_runner._runner._instances


def test_same_command_twice_asks_twice_and_typed_consent_is_not_consent(here, audit_rows):
    c, pc = here
    out = Path(pc.folder) / "n.txt"
    first = ask(c, do(shell("echo x >> n.txt")))
    sid = first[0][1]["sessionId"]
    answer(c, sid, card_of(first))
    again = ask(c, do(shell("echo x >> n.txt")), sid)              # 编号也和上一轮的一样
    old = card_of(again)
    assert out.read_text() == "x\n"
    typed = ask(c, "允许这一次", sid)                                # 打字不算点了同意：当新的一问
    assert text_of(typed) == "你好。" and out.read_text() == "x\n"
    assert rows_of(sid)[2].payload["answered"] == "（没有点同意，这一步没有做）"
    r = c.post("/api/chat/answer", json={"sessionId": sid, "askId": old["action"]["askId"], "optionId": "allow_once"})
    assert r.status_code == 409 and out.read_text() == "x\n"
    assert [x.result for x in audit_rows("qa.local.ask")] == ["Success", "Denied"]


def test_write_and_edit_show_the_contents_and_refusing_means_not_done(here, tmp_path):
    c, pc = here
    away = tmp_path / "外面.txt"
    first = ask(c, do(["write", {"path": str(away), "content": "机密"}]))
    sid = first[0][1]["sessionId"]
    a = card_of(first)["action"]
    assert (a["kind"], a["path"], a["content"], a["outside"], a["command"]) == ("write", str(away), "机密", True, None)
    second = answer(c, sid, card_of(first), "reject_once")
    assert not away.exists() and text_of(second) == "做完了。"
    (Path(pc.folder) / "a.txt").write_text("一二三")
    third = ask(c, do(["edit", {"path": "a.txt", "before": "二", "after": "2"}]), sid)
    a = card_of(third)["action"]
    assert (a["kind"], a["before"], a["after"], a["outside"]) == ("edit", "二", "2", False)
    answer(c, sid, card_of(third))
    assert (Path(pc.folder) / "a.txt").read_text() == "一2三"


def test_two_at_once_are_asked_one_by_one_and_company_tools_are_not_asked(here, model_log, audit_rows):
    c, pc = here
    first = ask(c, do(shell("echo 1 > one.txt"), shell("echo 2 > two.txt"), ["search_knowledge", {"query": "高压釜 密封"}]))
    sid = first[0][1]["sessionId"]
    card = card_of(first)
    assert card["action"]["waiting"] == 1 and "one.txt" in card["action"]["command"]
    second = answer(c, sid, card)
    other = card_of(second)
    assert other["action"]["askId"] != card["action"]["askId"] and "two.txt" in other["action"]["command"]
    assert other["action"]["waiting"] == 0
    assert not (Path(pc.folder) / "two.txt").exists()
    third = answer(c, sid, other)
    assert text_of(third) == "做完了。"
    assert (Path(pc.folder) / "one.txt").exists() and (Path(pc.folder) / "two.txt").exists()
    # 公司工具没有出过卡片，经转发口、两道令牌真的进了工具（goose 要等几个问题都答完才一起开始做）
    assert [r for r in audit_rows() if "search_knowledge" in json.dumps([r.target_id, r.detail], ensure_ascii=False)]
    # 等确认的时候到的事件没有丢：三步都有结果
    done = {p["id"] for ev in (first, second, third) for p in of_kind(ev, "step")
            if p["status"] in ("done", "error") and p["tool"] != "think"}
    assert len(done) == 3


def test_stop_kills_a_running_command(here):
    c, pc = here
    first = ask(c, do(shell("sleep 3; echo x > late.txt")))
    sid = first[0][1]["sessionId"]
    got: list = []
    t = threading.Thread(target=lambda: got.extend(answer(c, sid, card_of(first))))
    t.start()
    time.sleep(1)
    assert c.post("/api/chat/stop", json={"sessionId": sid}).json() == {"stopped": True}
    t.join(10)
    assert got[-1][0] == "done"
    time.sleep(3)
    assert not (Path(pc.folder) / "late.txt").exists()
    # 停在确认卡上：没有做，接着能问
    second = ask(c, do(shell("echo x > late.txt")), sid)
    assert card_of(second) and c.post("/api/chat/stop", json={"sessionId": sid}).json() == {"stopped": True}
    assert text_of(ask(c, "你好", sid)) == "你好。" and not (Path(pc.folder) / "late.txt").exists()


def test_link_lost_while_running_then_reconnect_does_not_rerun(here):
    c, pc = here
    first = ask(c, do(shell("echo x >> n.txt; sleep 4; echo y >> n.txt")))
    sid = first[0][1]["sessionId"]
    got: list = []
    t = threading.Thread(target=lambda: got.extend(answer(c, sid, card_of(first))))
    t.start()
    out = Path(pc.folder) / "n.txt"
    wait_for(out.exists)
    pc.drop()
    t.join(10)
    assert got[-1] == ("error", {"code": "LOCAL_LINK_LOST", "message": "和你的电脑断开了，做到这里为止。连上以后可以接着做。"})
    r = c.post("/api/chat/completions", json={"sessionId": sid, "question": "接着做"})
    assert r.status_code == 409 and r.json()["code"] == "LOCAL_NOT_CONNECTED" and r.json()["deviceName"] == "小王的电脑"
    assert len(rows_of(sid)) == 2                                              # 没连着：没有多出一问
    assert c.get(f"/api/qa-sessions/{sid}/timeline").json()["turns"]           # 历史照看
    pc.connect()
    assert pc.up.is_set() and pc.runs == 2
    assert text_of(ask(c, "接着做", sid)) == "你好。"
    time.sleep(4.5)
    assert out.read_text() == "x\n"                                            # 没有自己又跑一遍，也没有接着跑完


def test_link_lost_at_the_card_voids_it(here, audit_rows):
    c, pc = here
    first = ask(c, do(shell("echo x > n.txt")))
    sid = first[0][1]["sessionId"]
    pc.drop()
    wait_for(lambda: manager.run_of(uuid.UUID(sid)) is None)
    pc.connect()
    r = c.post("/api/chat/answer", json={"sessionId": sid, "askId": card_of(first)["action"]["askId"], "optionId": "allow_once"})
    assert r.status_code == 409
    assert text_of(ask(c, "你好", sid)) == "你好。"
    assert not (Path(pc.folder) / "n.txt").exists()
    assert rows_of(sid)[0].payload["answered"] == "（和电脑断开了，这一步没有做）"
    assert [x.result for x in audit_rows("qa.local.ask")] == ["Denied"]


def test_second_device_takes_over_and_old_conversation_stays_on_its_computer(here, pcs):
    c, pc = here
    sid = ask(c, "你好")[0][1]["sessionId"]
    other = pcs(c, device_id="pc-2", device_name="会议室").connect()
    assert other.up.is_set() and pc.over.wait(10) and pc.bye["code"] == "REPLACED"
    r = c.post("/api/chat/completions", json={"sessionId": sid, "question": "接着", "local": {"deviceId": "pc-2"}})
    assert (r.status_code, r.json()["code"]) == (409, "LOCAL_OTHER_DEVICE")
    assert (r.json()["deviceId"], r.json()["deviceName"]) == ("pc-1", "小王的电脑")
    assert len(rows_of(sid)) == 1
    new = ask(c, "你好", local={"deviceId": "pc-2"})
    assert new[0][1]["local"]["deviceId"] == "pc-2"


@pytest.mark.parametrize("how", ["elsewhere", "logout"])
def test_losing_the_login_cuts_the_answer_off(here, live, user, how):
    c, pc = here
    got: list = []

    def run():
        with c.stream("POST", "/api/chat/completions", json={"question": "慢慢说", "local": {"deviceId": "pc-1"}}) as r:
            got.extend(parse_sse("".join(r.iter_text())))
    t = threading.Thread(target=run)
    t.start()
    wait_for(lambda: any(r.state == "running" for r in manager.runs.values()))
    time.sleep(0.5)
    if how == "logout":
        assert c.post("/api/auth/logout").status_code == 204
    else:
        live.login(user.username)
    assert pc.over.wait(10) and pc.bye["code"] == "LOGIN"
    t.join(10)
    assert got[-1][1]["code"] == "LOCAL_LINK_LOST"


def test_rules_and_skills_arrive_before_answering(here, monkeypatch):
    c, pc = here
    ask(c, "你好")
    assert "rules.md" in pc.files and not any(".rtqen" in p for p in pc.files)
    pc.file_answer = {"t": "error", "message": "硬盘满了"}
    events = ask(c, "你好")
    assert events[-1][0] == "error" and events[-1][1]["code"] == "GOOSE_UNAVAILABLE" and "delta" not in kinds(events)


def test_changed_model_makes_the_link_restart_first(here, monkeypatch, model_log):
    c, pc = here
    sid = ask(c, "你好")[0][1]["sessionId"]
    monkeypatch.setattr(goose_settings, "goose_model", "new-model")
    old_over = pc.over

    def back():
        assert old_over.wait(15)
        assert pc.bye["code"] == "RESTART"
        pc.connect()
    t = threading.Thread(target=back)
    t.start()
    assert text_of(ask(c, "你好", sid)) == "你好。"
    t.join(20)
    assert pc.runs == 2 and read_jsonl(model_log)[-1]["body"]["model"] == "new-model"


def test_model_key_never_reaches_the_computer(here, model_log):
    c, pc = here
    ask(c, "你好")
    asked = read_jsonl(model_log)
    assert asked and all(r["headers"]["authorization"] == "Bearer test-key" for r in asked)
    assert all("x-rtqen-link" not in r["headers"] for r in asked)
    port = goose_settings.openai_host
    said = json.dumps(pc.sent, ensure_ascii=False)
    assert "test-key" not in said and port not in said
    assert not any(b"test-key" in p.read_bytes() for p in pc.home.rglob("*") if p.is_file())


def test_background_questions_stay_on_the_server(here, user, monkeypatch):
    """首页问候、文献任务这些：电脑连着也用服务器上的 goose。"""
    import asyncio

    asked: list = []

    class Runner:
        async def ensure(self, user_id):
            asked.append(user_id)
            raise goose_runner.GooseUnavailable("只看找的是哪一份")

    from app.modules.lit_tasks import oneshot

    assert links.of_user(user.id) is not None
    monkeypatch.setattr(oneshot, "get_runner", lambda: Runner())
    with pytest.raises(oneshot.ModelError):
        asyncio.run(oneshot.Conversation(user.id).ask("你好"))
    assert asked == [user.id]
