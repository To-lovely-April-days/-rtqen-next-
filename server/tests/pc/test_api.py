"""电脑助手的接口：真起后端走 HTTP，模型是假的，「页面」照 web/src/lib/pc.ts 的样子收事件、回话。"""
from __future__ import annotations

import base64
import json
import threading
import time
import uuid
from typing import Any

import httpx
import pytest
import uvicorn

from app.goose import runner as goose_runner
from app.goose.settings import goose_settings
from app.modules.pc import agent as pc
from app.modules.pc import router as pc_router
from app.modules.pc.agent import Waits
from app.tools import pc_tools
from tests.conftest import DEFAULT_PASSWORD
from tests.goose.harness import free_port, parse_sse, wait_port
from tests.pc.company_model import CompanyModel
from tests.pc.conftest import DONE, JPEG, no_pause, step

CLICK = step("点微信里的「郭鹏飞」", "click", x=300, y=400)
SEND = step("点「发送」按钮", "click", x=800, y=900)


@pytest.fixture()
def model(monkeypatch):
    m = CompanyModel()
    monkeypatch.setattr(goose_settings, "openai_host", m.url)
    monkeypatch.setattr(goose_settings, "openai_api_key", "k")
    monkeypatch.setattr(goose_settings, "goose_model", "fake-model")
    yield m
    m.close()


@pytest.fixture()
def live(app, model, monkeypatch, tmp_path):
    """真起后端（用文件库），返回 login(账号) → httpx 客户端。步和步之间不歇。"""
    from app.modules.chat.turns import manager

    real = pc.PcAgent
    for owner in (pc_router.pc, pc_tools.pc):
        monkeypatch.setattr(owner, "PcAgent", lambda me, bridge, memory: real(me, bridge, memory, pause=no_pause, waits=Waits(5, 5, 5)))
    port = free_port()
    monkeypatch.setattr(goose_settings, "goose_provider", "openai")
    monkeypatch.setattr(goose_settings, "goose_mode", "auto")
    monkeypatch.setattr(goose_settings, "goose_root", str(tmp_path / "goose"))
    monkeypatch.setattr(goose_settings, "goose_developer_tools", [])
    monkeypatch.setattr(goose_settings, "steward_mcp_url", f"http://127.0.0.1:{port}/mcp")
    goose_runner.set_runner(None)
    manager.runs.clear()
    pc_router.memory.__init__()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_port(port)
    clients: list[httpx.Client] = []

    def login(user: Any) -> httpx.Client:
        terminal = f"t-{uuid.uuid4().hex[:8]}"
        c = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=40, trust_env=False, headers={"X-Terminal-Id": terminal})
        clients.append(c)
        r = c.post("/api/auth/login", json={"username": user.username, "password": DEFAULT_PASSWORD, "terminalId": terminal})
        c.headers["Authorization"] = f"Bearer {r.json()['token']}"
        return c

    yield login
    for c in clients:
        c.close()
    server.should_exit = True
    thread.join(30)
    runner = goose_runner._runner
    if isinstance(runner, goose_runner.LocalProcessRunner):
        runner.kill_all_now()
    goose_runner.set_runner(None)
    manager.runs.clear()


class Page:
    """照 lib/pc.ts：收到要做的事先回「收到了」，做完把结果送回去。``on(事件名, 内容)`` 返回 False = 这一件不回话，None = 断开。"""

    def __init__(self, client: httpx.Client, on: Any = None) -> None:
        self.client, self.on = client, on or (lambda kind, p: True)
        self.events: list[tuple[str, Any]] = []

    def kinds(self) -> list[str]:
        return [k for k, _ in self.events]

    def of(self, kind: str) -> list[Any]:
        return [p for k, p in self.events if k == kind]

    def talk(self, path: str, body: dict[str, Any]) -> "Page":
        with self.client.stream("POST", path, json=body) as r:
            assert r.status_code == 200, r.read()
            buf = ""
            for chunk in r.iter_text():
                buf += chunk
                while "\n\n" in buf:
                    frame, buf = buf.split("\n\n", 1)
                    for kind, p in parse_sse(frame):
                        self.events.append((kind, p))
                        said = self.on(kind, p)
                        if said is None:
                            return self                         # 断开
                        if said:
                            self.handle(kind, p)
        return self

    def handle(self, kind: str, p: Any) -> None:
        if kind not in ("need", "pc_need", "pc_allow", "pc_start"):
            return
        assert self.client.post("/api/pc/seen", json={"id": p["id"]}).json() == {"ok": True}
        body = {"id": p["id"], "ok": True, "error": None}
        if p.get("op") == "shot":
            body["image"] = base64.b64encode(JPEG).decode()
        elif p.get("op") == "act":
            body["moved"] = False
        r = self.client.post("/api/pc/reply", json=body)
        assert r.status_code == 200, r.text


def _wait_for(get, seconds: float = 5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if got := get():
            return got
        time.sleep(0.05)
    raise AssertionError("等不到")


@pytest.mark.file_db
def test_the_small_window_does_a_whole_job(live, model, make_user, audit_rows):
    model.steps = [CLICK, SEND, SEND, DONE]
    user = make_user(permissions=["qa.internal"])
    page = Page(live(user)).talk("/api/pc/run", {"what": " 给郭鹏飞发个消息 ", "ack": True})
    assert page.of("end") == [{"ok": True, "text": "写好了", "steps": 2}]
    assert [p["op"] for p in page.of("need")] == ["shot", "act", "shot", "confirm", "shot", "act", "shot"]
    act = page.of("need")[1]
    assert {k: act[k] for k in ("kind", "x", "y", "text", "keys", "direction", "amount", "enter")} == {
        "kind": "click", "x": 300, "y": 400, "text": "", "keys": "", "direction": "down", "amount": 3, "enter": False}

    # 问模型的样子：规矩在 system，这一步的话和截图在 user，温度 0
    ask = model.looks[0]
    assert ask["model"] == "fake-model" and ask["temperature"] == 0 and ask["max_tokens"] == 800
    assert "你在替用户操作这台 Windows 电脑" in ask["messages"][0]["content"]
    text, image = ask["messages"][1]["content"]
    assert "用户要做的事：给郭鹏飞发个消息" in text["text"]
    assert image["image_url"]["url"] == "data:image/jpeg;base64," + base64.b64encode(JPEG).decode()

    row = audit_rows("pc.run")[-1]
    assert row.result == "Success" and row.username == user.username and row.detail["why"] == "done" and row.detail["done"] == 2
    assert base64.b64encode(JPEG).decode() not in json.dumps(row.detail)          # 截屏不留


@pytest.mark.file_db
def test_closing_the_window_stops_at_once(live, model, make_user, audit_rows):
    model.steps = [CLICK]
    page = Page(live(make_user(permissions=["qa.public"])), on=lambda k, p: None if p.get("op") == "act" else True)
    page.talk("/api/pc/run", {"what": "点一下", "ack": True})
    row = _wait_for(lambda: audit_rows("pc.run"))[-1]
    assert row.result == "Failed" and row.detail["why"] == "cut" and row.detail["seconds"] < 4


def test_who_can_use_it(auth_client, set_config):
    staff = auth_client(permissions=["qa.internal"])
    assert staff.get("/api/pc/status").json() == {"enabled": True}
    for what, message in (("  ", "先说要做什么。"), ("长" * 2001, "话太长了，说短一点。")):
        r = staff.post("/api/pc/run", json={"what": what})
        assert r.status_code == 400 and r.json() == {"code": "BAD_REQUEST", "message": message}
    no_qa = auth_client(permissions=["price.view"])
    assert no_qa.get("/api/pc/status").json() == {"enabled": False}
    assert no_qa.post("/api/pc/run", json={"what": "x"}).json() == {"code": "FORBIDDEN", "message": "电脑助手没有开，或者你的账号用不了。"}
    set_config("pc.enabled", "off")
    assert staff.get("/api/pc/status").json() == {"enabled": False}
    assert staff.post("/api/pc/run", json={"what": "x"}).status_code == 403


def test_replies_are_checked(client, auth_client, monkeypatch):
    assert client.post("/api/pc/reply", json={"id": "a"}).status_code == 401
    c = auth_client(permissions=["qa.internal"])
    assert c.post("/api/pc/seen", json={"id": "没有"}).json() == {"ok": False}
    assert c.post("/api/pc/stop", json={}).json() == {"ok": False}
    for body, status, message in (({"ok": True}, 400, "少了编号"), ({"id": "a", "image": "不是图"}, 400, "截屏读不了"),
                                  ({"id": "a", "ok": True}, 404, "这一步已经过了（等太久，或者已经回过了）")):
        r = c.post("/api/pc/reply", json=body)
        assert r.status_code == status and r.json()["message"] == message
    assert c.post("/api/pc/reply", content=b"[1").status_code == 400
    monkeypatch.setattr(pc_router, "MAX_REPLY_BYTES", 100)
    assert c.post("/api/pc/reply", json={"id": "a", "image": "A" * 200}).status_code == 413


@pytest.mark.parametrize("status,text", [(400, "模型现在看不了图"), (500, "模型服务现在连不上")])
async def test_a_model_that_takes_no_pictures_is_reported(app, monkeypatch, status, text):
    """公司模型收不收图还不知道：不收（400）时要停下来说清楚，不是报「出错了」。"""
    from app.modules.pc import vision
    from app.tools import services
    from tests.pc.conftest import FakePage, run_agent

    monkeypatch.setattr(goose_settings, "openai_host", "http://model")
    monkeypatch.setattr(services, "http_transport", httpx.MockTransport(lambda r: httpx.Response(status, json={"error": "x"})))
    end = await run_agent(FakePage(), vision.ask, wait=5)
    assert not end["ok"] and text in end["text"]


# ── 对话里交给电脑助手：真 goose、真工具 ──

def _ask(page: Page, question: str = "请在电脑上把页面发给郭鹏飞", **more: Any) -> Page:
    return page.talk("/api/chat/completions", {"question": question, **more})


@pytest.mark.goose
@pytest.mark.file_db
def test_the_assistant_hands_work_to_the_computer(live, model, make_user, audit_rows, monkeypatch):
    model.call = {"task": "用微信把 out/骑车.html 发给郭鹏飞", "save": [{"name": "骑车.html", "text": "<html></html>"}]}
    model.steps = [CLICK, DONE]
    monkeypatch.setattr(pc_tools, "WAIT_SLICE", 0.6)                 # 等满一段就先回去，看模型再调一次接不接得上

    def slow(kind: str, p: Any) -> bool:
        if kind == "pc_start":
            time.sleep(1.0)
        return True

    page = _ask(Page(live(make_user(permissions=["qa.internal"])), slow), pc=True)
    kinds = page.kinds()
    pc_kinds = [k for k in kinds if k.startswith("pc_")]
    assert pc_kinds == ["pc_allow", "pc_start", "pc_need", "pc_step", "pc_need", "pc_step", "pc_need", "pc_end"]
    assert page.of("pc_allow")[0]["files"] == ["骑车.html"]
    assert page.of("pc_start")[0]["files"] == [{"name": "骑车.html", "url": None, "text": "<html></html>"}]
    assert page.of("pc_end") == [{"ok": True, "text": "写好了"}]
    assert kinds.index("pc_end") < kinds.index("delta") and kinds[-1] == "done"       # 做完回来，回答接着写

    assert any("还在做" in r for r in model.results) and "电脑上的操作做完了：写好了" in model.results[-1]
    assert "能用 use_computer 替他操作这台电脑" in model.contexts[0]
    assert "「下载」文件夹里：骑车.html" in model.looks[0]["messages"][1]["content"][0]["text"]
    steps = page.of("step")
    assert any(s.get("label") == "操作这台电脑" and s.get("result") == "做完了" for s in steps), steps
    assert audit_rows("pc.run")[-1].detail["why"] == "done"
    assert not pc_tools._turns


@pytest.mark.goose
@pytest.mark.file_db
def test_outside_the_desktop_client_it_says_so(live, model, make_user):
    model.call = {"task": "打开记事本"}
    page = _ask(Page(live(make_user(permissions=["qa.internal"]))))
    assert not [k for k in page.kinds() if k.startswith("pc_")] and page.kinds()[-1] == "done"
    assert "不是在 Windows 电脑的 RTQEN 桌面端里说的" in model.results[-1]
    assert "能用 use_computer 替他操作这台电脑" not in model.contexts[0]


@pytest.mark.goose
@pytest.mark.file_db
def test_stopping_the_answer_stops_the_mouse(live, model, make_user, audit_rows):
    model.call = {"task": "点一下"}
    model.steps = [CLICK]
    page = Page(live(make_user(permissions=["qa.internal"])), lambda k, p: None if p.get("op") == "act" else True)
    _ask(page, pc=True)
    row = _wait_for(lambda: audit_rows("pc.run"))[-1]
    assert row.detail["why"] == "cut" and row.detail["seconds"] < 4
    _wait_for(lambda: not pc_tools._turns)


@pytest.mark.goose
@pytest.mark.file_db
def test_the_stop_button_keeps_the_answer_going(live, model, make_user):
    model.call = {"task": "点一下"}
    model.steps = [CLICK]
    client = live(make_user(permissions=["qa.internal"]))

    def stop(kind: str, p: Any) -> bool:
        if p.get("op") == "act":
            assert client.post("/api/pc/stop", json={}).json() == {"ok": True}
            return False
        return True

    page = _ask(Page(client, stop), pc=True)
    assert page.of("pc_end") == [{"ok": False, "text": "用户让停下了。"}] and page.kinds()[-1] == "done"
    assert "不要说成做完了" in model.results[-1]
