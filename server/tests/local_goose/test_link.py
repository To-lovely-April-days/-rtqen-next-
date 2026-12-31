"""那根线、模型口、工具口、下载：不用真 goose（替身客户端自己照剧本回 ACP）。"""
from __future__ import annotations

import json
import threading
import uuid
from types import SimpleNamespace

import pytest

from app.core import db as core_db
from app.core.identity import issue_tool_token
from app.goose.settings import goose_settings
from app.modules.chat.models import QaSession
from app.modules.local_goose import link as link_mod
from app.modules.local_goose.link import links
from app.modules.remote.models import RemoteKey
from app.modules.remote.service import gate_cache
from tests.goose.harness import kinds, of_kind
from tests.local_goose.pc import Pc
from tests.local_goose.test_live import answer, ask, card_of, rows_of, text_of, wait_for

OPTIONS = [{"optionId": k, "name": k, "kind": k} for k in ("allow_always", "allow_once", "reject_once", "reject_always")]


class Acting(Pc):
    """照剧本演的 goose。``acts``：每一问演哪一出（一个协程函数）；不给就答一句「你好。」。"""

    mode = "approve"

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, goose=False, **kw)
        self.acts: list = []
        self.got: list[dict] = []
        self.replies: dict[str, object] = {}

    async def script(self, msg):
        self.got.append(msg)
        m = msg.get("method")
        if m is None:
            self.replies[msg["id"]] = msg["result"]["outcome"].get("optionId")
        elif m == "session/new":
            await self.result(msg, {"sessionId": "g1", "_meta": {"extensionResults": [{"name": "steward", "success": True}]}})
        elif m == "session/set_config_option":
            await self.result(msg, {"configOptions": [{"id": "mode", "currentValue": self.mode, "options": []}]})
        elif m == "session/prompt":
            self.prompt = msg
            await (self.acts.pop(0) if self.acts else self.hello_act)()
        elif m == "session/cancel":
            await self.done("cancelled")
        elif "id" in msg:
            await super().script(msg) if m == "initialize" else await self.result(msg, {})

    async def result(self, msg, result):
        await self.say({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    async def update(self, **u):
        await self.say({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "g1", "update": u}})

    async def text(self, t):
        await self.update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": t})

    async def tool(self, cid, name="shell", ext="developer", raw=None):
        await self.update(sessionUpdate="tool_call", toolCallId=cid, title=name, rawInput=raw or {"command": f"echo {cid}"},
                          _meta={"goose": {"toolCall": {"toolName": name, "extensionName": ext}}})

    async def ask(self, cid, raw=None):
        await self.say({"jsonrpc": "2.0", "id": f"r-{cid}", "method": "session/request_permission", "params": {
            "sessionId": "g1", "options": OPTIONS,
            "toolCall": {"toolCallId": cid, "title": "…", "rawInput": raw or {"command": f"echo {cid}"}}}})

    async def finished(self, cid, status="completed"):
        await self.update(sessionUpdate="tool_call_update", toolCallId=cid, status=status,
                          content=[{"type": "content", "content": {"type": "text", "text": f"{cid} 的结果"}}])

    async def done(self, reason="end_turn"):
        await self.result(self.prompt, {"stopReason": reason})

    async def hello_act(self):
        await self.text("你好。")
        await self.done()


@pytest.fixture()
def acting(live, user, tmp_path):
    made = []

    def _make(c=None, **kw):
        c = c or live.login(user.username)
        kw.setdefault("folder", "/tmp/资料")
        pc = Acting(live.base, {k: c.headers[k] for k in ("Authorization", "X-Terminal-Id")}, tmp_path, **kw)
        made.append(pc)
        return c, pc.connect()
    yield _make
    for pc in made:
        pc.drop()


# ── 进门 ────────────────────────────────────────────────

def test_a_web_page_cannot_connect(acting):
    _, pc = acting(origin="http://evil.example")
    assert pc.status == 403


@pytest.mark.parametrize(("kw", "code"), [
    ({"hello": {"gooseVersion": "1.65.0"}}, "VERSION"), ({"hello": {"api": 2}}, "VERSION"),
    ({"hello": {"deviceId": "../x"}}, "PROTOCOL"), ({"hello": {"platform": "linux"}}, "PROTOCOL"),
])
def test_bad_hello(acting, audit_rows, kw, code):
    _, pc = acting(**kw)
    assert pc.bye["code"] == code and not pc.token
    assert pc.bye.get("need") == ({"gooseVersion": "1.64.0", "api": "1"}[next(iter(kw["hello"]))] if code == "VERSION" else None)
    wait_for(lambda: audit_rows("local.link.refused"))


def test_who_may_connect(live, make_user, acting):
    for columns, code in (({"permissions": ["qa.internal"], "kind": "Customer"}, "NOT_ALLOWED"), ({"permissions": []}, "NOT_ALLOWED")):
        _, pc = acting(live.login(make_user(**columns).username))
        assert pc.bye["code"] == code
    c = live.login(make_user(permissions=["qa.internal"]).username)
    c.headers["Authorization"] = "Bearer x"
    assert acting(c)[1].bye["code"] == "LOGIN"
    c = live.login(make_user(permissions=["qa.internal"], must_change_password=True).username)
    assert acting(c)[1].bye["code"] == "LOGIN"


def test_only_mcp_address_on_this_computer(acting):
    c, pc = acting()
    pc.quit()
    pc.mcp_url = "http://127.0.0.1:1@evil.example/mcp"
    pc.connect()
    assert pc.bye["code"] == "PROTOCOL" and not pc.up.is_set()


@pytest.mark.parametrize("raw", ["不是 JSON", "[]", '{"ch":"别的"}', '{"ch":"acp"}', b"\x00\x01",
                                 json.dumps({"ch": "acp", "d": "x" * 131073}), json.dumps({"ch": "ctl", "t": "x", "p": "x" * 2**20})])
def test_malformed_frames_end_the_link(acting, raw):
    _, pc = acting()
    pc.send_raw(raw)
    assert pc.over.wait(10) and pc.bye["code"] == "PROTOCOL"


def test_unknown_message_is_ignored_and_oversized_acp_is_not(acting, monkeypatch):
    monkeypatch.setattr(link_mod, "MAX_MESSAGE", 200_000)
    c, pc = acting()
    pc.send_raw('{"ch":"ctl","t":"以后才有的"}')
    assert text_of(ask(c, "你好")) == "你好。"
    pc.send_raw(json.dumps({"ch": "acp", "d": "x" * 131072, "more": True}))
    pc.send_raw(json.dumps({"ch": "acp", "d": "x" * 131072, "more": True}))
    assert pc.over.wait(10) and pc.bye["code"] == "PROTOCOL"


def test_silence_counts_as_gone(acting, monkeypatch, user):
    monkeypatch.setattr(link_mod, "SILENCE_SECONDS", 0.6)
    monkeypatch.setattr(link_mod, "PING_SECONDS", 0.2)
    _, pc = acting()
    assert pc.up.is_set() and pc.over.wait(5) and pc.bye is None
    assert any(f["t"] == "ping" for f in pc.sent) and links.of_user(user.id) is None


# ── 钥匙 ────────────────────────────────────────────────

@pytest.fixture()
def key(app, monkeypatch, user):
    """有远程钥匙的部署，来访地址是通道里的。"""
    row = RemoteKey(name="k", address="10.8.0.11", device_id="pc-1", user_id=user.id)
    with core_db.session_scope() as db:
        db.add(row)
        db.flush()
        key_id = row.id
    gate_cache.clear()
    monkeypatch.setattr(link_mod.LocalLink, "ip", property(lambda self: "10.8.0.11"))
    yield key_id
    gate_cache.clear()


def test_key_belongs_to_this_computer_and_revoking_cuts_it(key, acting, monkeypatch):
    monkeypatch.setattr(link_mod, "CHECK_BUSY_SECONDS", 0.05)
    monkeypatch.setattr(link_mod, "CHECK_SECONDS", 0.1)
    c, other = acting(device_id="pc-9")
    assert other.bye["code"] == "DEVICE"
    _, pc = acting(c)
    assert pc.up.is_set()
    from app.core.db import utcnow

    with core_db.session_scope() as db:
        db.get(RemoteKey, key).revoked_at = utcnow()
    assert pc.over.wait(10) and pc.bye["code"] == "DEVICE"


def test_address_outside_the_tunnel_is_refused(key, acting, monkeypatch):
    monkeypatch.setattr(link_mod.LocalLink, "ip", property(lambda self: "192.168.1.5"))
    assert acting()[1].bye["code"] == "DEVICE"


# ── 对话接口 ─────────────────────────────────────────────

def test_409s_leave_nothing_behind(live, user, acting, make_user):
    c = live.login(user.username)
    body = {"question": "你好", "local": {"deviceId": "pc-1"}}

    def refused():
        r = c.post("/api/chat/completions", json=body)
        assert r.status_code == 409 and c.get("/api/qa-sessions").json() == []
        return r.json()["code"]
    assert refused() == "LOCAL_NOT_CONNECTED"
    _, pc = acting(c)
    pc.folder = None
    assert refused() == "LOCAL_FOLDER_REQUIRED"
    pc.folder = "/tmp/资料"
    body["local"]["deviceId"] = "pc-7"
    assert refused() == "LOCAL_OTHER_DEVICE"
    sid = ask(c, "你好")[0][1]["sessionId"]
    pc.gone.add("/tmp/资料")
    r = c.post("/api/chat/completions", json={"sessionId": sid, "question": "再问"})
    assert (r.status_code, r.json()["code"], r.json()["folder"]) == (409, "LOCAL_FOLDER_GONE", "/tmp/资料")
    assert len(rows_of(sid)) == 1
    guest = live.login(make_user(permissions=["qa.internal"], kind="Customer").username)
    r = guest.post("/api/chat/completions", json=body)
    assert (r.status_code, r.json()["code"]) == (403, "FORBIDDEN")


def test_changing_the_folder_only_affects_new_conversations(acting):
    c, pc = acting()
    sid = ask(c, "你好")[0][1]["sessionId"]
    pc.folder = "/tmp/另一个"
    assert ask(c, "你好", sid)[0][1]["local"]["folder"] == "/tmp/资料"
    assert ask(c, "你好")[0][1]["local"]["folder"] == "/tmp/另一个"


def test_will_not_answer_when_asking_first_cannot_be_set(acting):
    c, pc = acting()
    pc.mode = "auto"
    events = ask(c, "你好")
    assert events[-1][1]["code"] == "GOOSE_UNAVAILABLE" and not [m for m in pc.got if m.get("method") == "session/prompt"]


def test_running_without_asking_shuts_it_down(acting, audit_rows):
    c, pc = acting()

    async def act():
        await pc.tool("c1")
        await pc.finished("c1")
    pc.acts.append(act)
    events = ask(c, "干活")
    assert events[-1][0] == "error" and "没有经过你同意" in events[-1][1]["message"]
    assert pc.over.wait(10) and pc.bye["code"] == "UNASKED"
    (log,) = wait_for(lambda: audit_rows("local.link.close"))
    assert log.result == "Denied" and "echo c1" in json.dumps(log.detail, ensure_ascii=False)


def test_events_during_a_card_are_kept_and_company_tools_pass(acting):
    c, pc = acting()

    async def act():
        for cid, name, ext in (("c1", "shell", "developer"), ("c2", "steward__kb", "steward"), ("c3", "shell", "developer")):
            await pc.tool(cid, name, ext)
            await pc.ask(cid)
        await pc.finished("c2")
        await pc.text("等着的时候说的话。")
    pc.acts.append(act)
    first = ask(c, "干活")
    sid, card = first[0][1]["sessionId"], card_of(first)
    assert card["action"]["command"] == "echo c1" and card["action"]["waiting"] == 1
    wait_for(lambda: pc.replies.get("r-c2") == "allow_once")
    assert set(pc.replies) == {"r-c2"}
    second = answer(c, sid, card)
    assert "等着的时候说的话。" in text_of(second)
    assert [p for p in of_kind(second, "step") if p["status"] == "done" and "kb" in p["tool"]]
    assert card_of(second)["action"]["command"] == "echo c3"
    got: list = []
    t = threading.Thread(target=lambda: got.extend(answer(c, sid, card_of(second), "reject_once")))
    t.start()
    wait_for(lambda: pc.replies.get("r-c3"))
    assert c.post("/api/chat/stop", json={"sessionId": sid}).json()["stopped"]
    t.join(10)
    assert pc.replies == {"r-c1": "allow_once", "r-c2": "allow_once", "r-c3": "reject_once"} and got[-1][0] == "done"


def test_double_click_runs_once_and_stop_voids_the_queue(acting):
    c, pc = acting()

    async def act():
        for cid in ("c1", "c2"):
            await pc.tool(cid)
            await pc.ask(cid)
    pc.acts.append(act)
    first = ask(c, "干活")
    sid, card = first[0][1]["sessionId"], card_of(first)
    codes: list[int] = []

    def click():
        codes.append(c.post("/api/chat/answer", json={"sessionId": sid, "askId": card["action"]["askId"],
                                                       "optionId": "allow_once"}).status_code)
    ts = [threading.Thread(target=click) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(15) for t in ts]
    assert sorted(codes) == [200, 409] and pc.replies == {"r-c1": "allow_once"}
    c.post("/api/chat/stop", json={"sessionId": sid})
    assert pc.replies == {"r-c1": "allow_once", "r-c2": None}


def test_too_long_command_is_refused_without_a_card(acting, audit_rows):
    c, pc = acting()
    raw = {"command": "x" * 20_001}

    async def act():
        await pc.tool("c1", raw=raw)
        await pc.ask("c1", raw)
        await pc.finished("c1", "failed")
        await pc.text("没跑成。")
        await pc.done()
    pc.acts.append(act)
    events = ask(c, "干活")
    assert "ask" not in kinds(events) and pc.replies == {"r-c1": "reject_once"}
    assert audit_rows("qa.local.ask")[0].result == "Denied"


def test_big_message_is_cut_and_joined(acting):
    c, pc = acting()
    big = "长" * 300_000

    async def act():
        whole = json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "g1", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": big}}}}, ensure_ascii=False)
        cut = [whole[i:i + 131072] for i in range(0, len(whole), 131072)]
        for i, d in enumerate(cut):
            await pc._send(ch="ctl", t="ping")                       # 中间可以夹 ctl
            await pc._send(ch="acp", d=d, more=i < len(cut) - 1)
        await pc.done()
    pc.acts.append(act)
    assert text_of(ask(c, "说长一点" * 40_000)) == big
    assert "说长一点" * 40_000 in json.dumps(pc.prompt, ensure_ascii=False)


# ── 模型口、工具口 ─────────────────────────────────────────

MODEL = "/api/local-goose/model/v1/chat/completions"


def test_model_only_while_answering(acting, model_log, live, monkeypatch):
    c, pc = acting()
    h = {"X-Rtqen-Link": pc.token}
    body = {"model": "随便写的", "messages": [{"role": "user", "content": "你好"}]}
    c.headers.pop("Authorization")
    assert c.post(MODEL, json=body).json()["code"] == "LOCAL_LINK_INVALID"
    assert c.post(MODEL, json=body, headers={"X-Rtqen-Link": "x" * 64}).status_code == 401
    r = c.post(MODEL, json=body, headers=h)
    assert (r.status_code, r.json()["code"]) == (403, "LOCAL_NO_TURN")
    (conn,) = links._all
    conn.goose.active = 1
    r = c.post(MODEL, json=body, headers=h)
    assert r.status_code == 200 and "你好。" in r.text
    from tests.goose.harness import read_jsonl
    assert read_jsonl(model_log)[-1]["body"]["model"] == "fake-model"
    # 出错的话里没有真实地址
    r = c.post(MODEL, json={"messages": [{"role": "user", "content": "模型报错"}]}, headers=h)
    port = goose_settings.openai_host.rsplit(":", 1)[1]
    assert r.status_code == 400 and "bad request" in r.text and port not in r.text and "127.0.0.1" not in r.text
    conn.model_calls = 4
    assert c.post(MODEL, json=body, headers=h).json()["code"] == "LOCAL_BUSY"
    conn.model_calls = 0
    from app.modules.local_goose import router as r_mod
    monkeypatch.setattr(r_mod, "MAX_BODY", 10)
    r = c.post(MODEL, json=body, headers=h)
    assert (r.status_code, r.json()["code"]) == (413, "TOO_LARGE")
    monkeypatch.undo()
    for method, path in (("GET", MODEL), ("GET", "/api/local-goose/model/v1/models"), ("POST", "/api/local-goose/model/v1/embeddings")):
        assert c.request(method, path, headers=h).status_code == 404
    wait_for(lambda: conn.model_calls == 0)
    conn.goose.active = 0
    pc.quit()
    assert c.post(MODEL, json=body, headers=h).status_code == 401


def test_model_down_or_not_configured(acting, monkeypatch):
    c, pc = acting()
    links._all[0].goose.active = 1
    h = {"X-Rtqen-Link": pc.token}
    monkeypatch.setattr(goose_settings, "openai_host", "http://127.0.0.1:9")
    r = c.post(MODEL, json={}, headers=h)
    assert (r.status_code, r.json()["code"]) == (502, "MODEL_UNREACHABLE") and "127.0.0.1" not in r.text
    monkeypatch.setattr(goose_settings, "openai_host", "")
    assert c.post(MODEL, json={}, headers=h).json()["code"] == "MODEL_NOT_CONFIGURED"
    links._all[0].goose.active = 0


def test_tools_need_link_token_and_matching_conversation(acting, live, make_user, user):
    c, pc = acting()
    sid = ask(c, "你好")[0][1]["sessionId"]
    (conn,) = links._all

    def call(link_token, tool_token):
        return c.post("/api/local-goose/mcp", headers={
            "X-Rtqen-Link": link_token, "Authorization": f"Bearer {tool_token}", "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).status_code
    def token(uid, session, login):
        return issue_tool_token(SimpleNamespace(id=uid, session_id=login), session)
    good = token(user.id, sid, conn.login_id)
    assert call(pc.token, good) == 200
    assert call("", good) == 401 and call(pc.token, "x") == 401
    stranger = make_user(permissions=["qa.internal"])
    assert call(pc.token, token(stranger.id, sid, conn.login_id)) == 401
    with core_db.session_scope() as db:                       # 本人的，但在服务器上跑、在别的电脑上跑的对话
        a, b = (QaSession(user_id=user.id, company_id=user.company_id, title="t", local_device_id=d) for d in (None, "pc-2"))
        db.add_all([a, b])
        db.flush()
        others = [str(a.id), str(b.id)]
    assert [call(pc.token, token(user.id, x, conn.login_id)) for x in (*others, str(uuid.uuid4()), "x")] == [401] * 4
    pc.quit()
    assert call(pc.token, good) == 401


# ── 下载 ────────────────────────────────────────────────

def test_package(auth_client, client, tmp_path, monkeypatch):
    monkeypatch.setattr(goose_settings, "local_goose_dir", str(tmp_path))
    c = auth_client()
    url = "/api/local-goose/package/1.64.0/win32-x64"
    assert client.get(url).status_code == 401
    r = c.get(url)
    assert (r.status_code, r.json()["code"]) == (404, "LOCAL_GOOSE_NOT_ON_SERVER")
    (tmp_path / "goose-win32-x64-1.64.0.tgz").write_bytes(b"0123456789")
    r = c.get(url)
    assert r.content == b"0123456789" and r.headers["content-length"] == "10" and r.headers["etag"]
    r = c.get(url, headers={"Range": "bytes=4-"})
    assert (r.status_code, r.content) == (206, b"456789")
    for bad in ("1.65.0/win32-x64", "1.64.0/linux-x64", "1.64.0/..%2F..%2Fx"):
        assert c.get(f"/api/local-goose/package/{bad}").json()["code"] == "NOT_FOUND"
    assert auth_client(kind="Customer").get(url).status_code == 403
