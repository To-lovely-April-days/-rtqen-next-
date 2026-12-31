"""复查提出的几条：整份翻译要「翻译」权限、用户这一问关掉的工具不给用、等外面的服务时不占数据库连接、
标签号不能当路径用、内置浏览器面板的接口和「停下」、问了用户以后这一轮不再做别的、PPT 模板清单。"""
from __future__ import annotations

import base64
import json
import uuid

import httpx
import pytest

from app.core import db as core_db
from app.tools import base, services
from app.tools import browser_rules as rules
from app.tools.registry import registry
from tests.tools.conftest import rtqen, text_of
from tests.tools.test_browser import PAGE


# ── 整份翻译：要有「翻译」权限 ───────────────────────

def test_translate_file_needs_the_translate_permission(run_tool, make_user, attachments, db, audit_rows):
    from app.core.deps import build_current_user

    assert base.TOOLS["translate_file"].allowed is not None
    without = make_user(permissions=["qa.internal"])
    with_it = make_user(permissions=["qa.internal", "translate"])
    spec = base.TOOLS["translate_file"]
    assert not base.tool_allowed(spec, build_current_user(db, without.id, check_session=False), db)
    assert base.tool_allowed(spec, build_current_user(db, with_it.id, check_session=False), db)

    attachments.add("规格书.docx", b"PK")
    r = run_tool(without, "translate_file", {"file": "规格书.docx", "direction": "en2zh"})
    assert r.is_error and "没有开启" in text_of(r) and attachments.made == []
    assert audit_rows("tool.denied")[-1].target_id == "translate_file"


# ── 「＋」菜单里关掉的工具 ───────────────────────────

@pytest.fixture()
def turn(monkeypatch):
    """turn(off=[...], browserTab=...)：假装这条对话正在答的这一问带了这些设置。"""
    from app.modules.chat import turns

    body: dict = {}
    monkeypatch.setattr(turns, "turn_context", lambda session_id: dict(body))

    def _set(**values) -> None:
        body.clear()
        body.update(values)

    return _set


def test_tools_the_user_switched_off_are_refused_for_that_turn(run_tool, make_user, turn, services_http, public_http):
    called: list[str] = []
    services_http(lambda request: called.append(str(request.url)) or httpx.Response(200, json={}))
    public_http(lambda request: called.append(str(request.url)) or httpx.Response(200, text="<html></html>"))
    user = make_user()

    turn(off=["browser", "web"], question="查一下价格")
    assert base.turned_off("s1") == {"browser_open", "browser_read", "browser_act", "browser_look", "web_search", "open_webpage"}
    for name, args in (("browser_open", {"url": "https://www.hd-steel.com/"}), ("browser_act", {"action": "back"}),
                       ("web_search", {"query": "316L 价格"}), ("open_webpage", {"url": "https://example.com/"})):
        r = run_tool(user, name, args)
        assert r.is_error and "关掉了" in text_of(r) and rtqen(r)["step"]["result"] == "用户关掉了", name
    assert called == []                                    # 一个请求都没发出去
    # 没关的照常能用
    assert "2" in text_of(run_tool(user, "calculate", {"expression": "1+1"}))


def test_switched_off_tools_are_not_listed_either(make_user, tool_token, turn, app):
    from app.tools import server

    user = make_user()
    token = f"Bearer {tool_token(user)}"
    turn(off=[])
    assert "browser_open" in {t.name for t in server._list_sync(token)}
    turn(off=["browser"])
    names = {t.name for t in server._list_sync(token)}
    assert "browser_open" not in names and "browser_act" not in names and "calculate" in names


def test_nothing_is_off_when_no_turn_is_running(make_user, run_tool):
    assert base.turned_off("s1") == set() and base.turned_off(str(uuid.uuid4())) == set()


# ── 等外面的服务时不占着数据库连接 ───────────────────

def test_db_connection_is_given_back_while_waiting_for_a_slow_service(run_tool, make_user, sandbox, monkeypatch):
    from app.tools import server

    opened: list = []
    real = core_db.new_session

    def spy():
        s = real()
        opened.append(s)
        return s

    monkeypatch.setattr(server.core_db, "new_session", spy)
    seen: list[bool] = []

    def other(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    real_call = sandbox.__call__

    def watching(request: httpx.Request) -> httpx.Response:
        # 请求发出去的这一刻：这次调用的会话不在事务里（连接已经还回池里了）
        seen.append(opened[-1].in_transaction())
        return real_call(request)

    services.http_transport = httpx.MockTransport(watching)
    sandbox.other = other
    sandbox.reply(stdout="42\n")
    user = make_user()
    r = run_tool(user, "run_python", {"code": "print(42)"})
    assert not r.is_error, text_of(r)
    assert seen and not any(seen)
    # 调用完了，线程上不再记着这个会话
    assert getattr(base._bound, "db", None) is None
    base.release_db()                                      # 不在工具调用里叫它：什么都不做


def test_mesh_conversion_does_not_run_inside_a_db_session(app, sandbox, monkeypatch):
    from app.tools import mesh

    inside: list[bool] = []
    scopes = {"open": 0}
    real_scope = core_db.session_scope

    from contextlib import contextmanager

    @contextmanager
    def counting():
        scopes["open"] += 1
        try:
            with real_scope() as s:
                yield s
        finally:
            scopes["open"] -= 1

    monkeypatch.setattr(mesh, "session_scope", counting)
    real_call = sandbox.__call__

    def watching(request: httpx.Request) -> httpx.Response:
        inside.append(scopes["open"] > 0)
        return real_call(request)

    services.http_transport = httpx.MockTransport(watching)
    sandbox.reply(stdout="ok", files={"mesh.csv": b'{"v":[0,0,0,1,0,0,0,1,0],"t":[0,1,2],"e":[],"parts":[],"box":[0,0,0,1,1,0]}'})
    assert mesh.build(b"ISO-10303-21;").startswith(b'{"v"')
    assert inside == [False]


# ── 标签号不能当路径用 ───────────────────────────────

@pytest.mark.parametrize("tab", ["../../bbbb/t/t1", "t1?x=1", "t1#frag", "a/b", "", "t 1", "x" * 65, "..", "%2e%2e"])
def test_browser_client_refuses_ids_that_are_not_plain(db, services_http, tab):
    sent: list[str] = []
    services_http(lambda request: sent.append(request.url.path) or httpx.Response(200, json={}))
    b = services.Browser(db)
    for call in (lambda: b.read("aaaa", tab), lambda: b.act("aaaa", tab, "click", 1, None, None, False),
                 lambda: b.input("aaaa", tab, {}), lambda: b.close_tab("aaaa", tab), lambda: b.stream_url("aaaa", tab),
                 lambda: b.open("aaaa", "https://example.com/", tab) if tab else (_ for _ in ()).throw(services.BrowserError("x")),
                 lambda: b.read(tab, "t1"), lambda: b.take_download("aaaa", tab), lambda: b.drop_download("aaaa", tab)):
        with pytest.raises(services.BrowserError):
            call()
    assert b.shot("aaaa", tab) is None and b.shot_rev(tab, "t1") is None
    assert sent == []
    assert services.browser_id_ok("2c6ba6e9") and services.browser_id_ok("t_1-A")


def test_model_cannot_reach_another_session_through_the_tab_argument(run_tool, make_user, services_http, turn):
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json={**PAGE, "tab": "t1"})

    services_http(handler)
    user = make_user()
    for name, args in (("browser_read", {"tab": "../../bbbb/t/t1"}), ("browser_act", {"action": "back", "tab": "../../bbbb/t/t1"}),
                       ("browser_look", {"question": "看什么", "tab": "t1?x"})):
        r = run_tool(user, name, args)
        assert r.is_error and "标签号不对" in text_of(r), name
    # 请求体里带来的「用户正在看的标签」不合规矩：当没有
    turn(browserTab="../../bbbb/t/t1")
    assert "还没有打开网页" in text_of(run_tool(user, "browser_read", {}))
    assert sent == []
    turn(browserTab="t9")
    run_tool(user, "browser_read", {})
    assert sent == ["/s/s1/t/t9/read"]


# ── 问了用户以后，这一轮不再做别的 ───────────────────

def test_after_asking_the_user_no_more_tools_run_in_that_turn(run_tool, make_user):
    user = make_user()
    asked = run_tool(user, "ask_user", {"question": "要哪种材质？", "options": ["316L", "C276"]})
    assert not asked.is_error and rtqen(asked)["ask"]["question"] == "要哪种材质？"
    # 模型不等用户，接着去算、再问一遍：都不做
    for name, args in (("calculate", {"expression": "1+1"}), ("ask_user", {"question": "那压力呢？", "options": ["6 MPa", "10 MPa"]})):
        r = run_tool(user, name, args)
        assert r.is_error and "已经在等用户回答了（要哪种材质？）" in text_of(r) and "ask" not in rtqen(r), name
    # 另一条对话不受影响
    assert not run_tool(user, "calculate", {"expression": "1+1"}, session="s2").is_error
    # 用户回了话（新的一轮）：照常
    registry.begin_turn(user.id, "s1")
    assert "2" in text_of(run_tool(user, "calculate", {"expression": "1+1"}))


# ── 内置浏览器面板的接口 ─────────────────────────────

class PanelBrowser:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.download = ("技术要求.txt", "3.1 设计压力不低于 10 MPa。".encode())
        self.dropped: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "browser"
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.calls.append((request.method, path, body))
        tail = path.split("/", 3)[3] if path.count("/") >= 3 else ""
        if tail == "tabs":
            return httpx.Response(200, json={"alive": True, "tabs": [{"tab": "t1", "url": "https://www.hd-steel.com/", "title": "华东特钢", "rev": 3},
                                                                     {"tab": "t2", "url": "https://example.com/", "title": "别的", "rev": 1}]})
        if tail == "downloads":
            return httpx.Response(200, json={"downloads": [{"id": "d1", "name": self.download[0], "size": len(self.download[1]), "ok": True, "note": None, "tab": "t1"},
                                                           {"id": "d2", "name": "setup.exe", "size": 9, "ok": True, "note": None, "tab": "t1"}]})
        if tail.startswith("downloads/"):
            if request.method == "DELETE":
                self.dropped.append(tail.split("/")[1])
                return httpx.Response(200, json={})
            name = self.download[0] if tail.endswith("d1") else "setup.exe"
            return httpx.Response(200, content=self.download[1], headers={"X-File-Name": base64.b64encode(name.encode()).decode()})
        if tail == "open":
            return httpx.Response(200, json={"tab": body.get("tab") or "t3", "url": body["url"], "title": "新开的", "rev": 1})
        if tail.endswith("/act") or tail.endswith("/input"):
            return httpx.Response(200, json={"tab": "t1", "url": "https://www.hd-steel.com/", "title": "华东特钢", "rev": 4})
        if tail.endswith("/shot"):
            return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"X-Rev": "7"})
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": "这个标签已经关了"})


@pytest.fixture()
def panel(make_user, login_as, services_http, tmp_path, monkeypatch):
    """一个人、他的一条真对话、登录好的客户端、假的浏览器容器：(账号, 对话编号, 客户端, 假浏览器)。"""
    from app.core.config import settings
    from app.modules.chat.models import QaSession

    monkeypatch.setattr(settings, "files_root", str(tmp_path / "files"))
    user = make_user(permissions=["qa.internal"])
    sid = uuid.uuid4()
    with core_db.session_scope() as s:
        s.add(QaSession(id=sid, user_id=user.id, company_id=user.company_id, title="测试对话"))
    fake = PanelBrowser()
    services_http(fake)
    return user, sid, login_as(user.username), fake


def test_panel_state_shows_tabs_marks_and_downloads(panel):
    user, sid, client, fake = panel
    rules.activity.begin(sid.hex, "t1", 0, "点 [5] 按钮「查询」")
    r = client.get(f"/api/browser/{sid}/state")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["alive"] is True and data["stopped"] is False
    assert data["tabs"] == [
        {"tab": "t1", "url": "https://www.hd-steel.com/", "title": "华东特钢", "rev": 3, "who": 0, "live": True, "done": False, "label": "点 [5] 按钮「查询」"},
        {"tab": "t2", "url": "https://example.com/", "title": "别的", "rev": 1, "who": None, "live": False, "done": False, "label": None}]
    assert [(d["id"], d["accepted"]) for d in data["downloads"]] == [("d1", True), ("d2", False)]
    assert fake.calls[0][1] == f"/s/{sid.hex}/tabs"


def test_panel_is_only_for_the_owner_and_only_when_the_browser_tool_is_on(panel, make_user, login_as, set_config):
    user, sid, client, fake = panel
    other = login_as(make_user(permissions=["qa.internal"]).username)
    assert other.get(f"/api/browser/{sid}/state").status_code == 404
    assert other.post(f"/api/browser/{sid}/stop", json={}).status_code == 404
    assert not rules.activity.stopped(sid.hex)
    set_config("assistant.tool.browser", "off")
    r = client.get(f"/api/browser/{sid}/state")
    assert r.status_code == 403 and r.json()["message"] == "内置浏览器没开，或你的角色不能用"
    assert fake.calls == []


def test_stop_button_halts_the_assistant_until_the_next_question(panel, run_tool):
    user, sid, client, fake = panel
    from app.modules.chat import service as chat
    from app.core.deps import build_current_user
    from app.tools import router as tools_router

    assert tools_router.wire() is True
    rules.activity.begin(sid.hex, "t1", 0, "读页面")
    assert client.post(f"/api/browser/{sid}/stop", json={}).status_code == 204
    assert rules.activity.stopped(sid.hex) and not rules.activity.live_on(sid.hex, "t1")
    assert client.get(f"/api/browser/{sid}/state").json()["stopped"] is True
    r = run_tool(user, "browser_act", {"action": "back", "tab": "t1"}, session=str(sid))
    assert r.is_error and "用户按了「停下」" in text_of(r)
    assert not any(p.endswith("/act") for _, p, _ in fake.calls)

    # 新的一问：「停下」作废
    with core_db.session_scope() as s:
        me = build_current_user(s, user.id, check_session=False)
    chat.begin_turn(me, sid)
    assert not rules.activity.stopped(sid.hex)


def test_turn_end_puts_out_the_live_marks(panel):
    user, sid, client, fake = panel
    from app.tools import router as tools_router

    rules.activity.begin(sid.hex, "t1", 0, "读页面")

    class Msg:
        session_id = sid

    tools_router._on_answered(None, None, Msg(), None)
    assert not rules.activity.live_on(sid.hex, "t1") and rules.activity.of(sid.hex)["t1"]["done"] is True


def test_user_can_open_navigate_and_see_the_picture(panel, audit_rows):
    user, sid, client, fake = panel
    r = client.post(f"/api/browser/{sid}/open", json={"url": "www.hd-steel.com/select"})
    assert r.status_code == 200 and r.json() == {"tab": "t3", "url": "https://www.hd-steel.com/select", "title": "新开的", "rev": 1}
    assert audit_rows("browser.open")[-1].detail == {"url": "https://www.hd-steel.com/select", "by": "user"}
    blocked = client.post(f"/api/browser/{sid}/open", json={"url": "https://www.alipay.com/"})
    assert blocked.status_code == 422 and blocked.json()["code"] == "BLOCKED"

    assert client.post(f"/api/browser/{sid}/t/t1/nav", json={"action": "reload"}).json()["rev"] == 4
    assert fake.calls[-1] == ("POST", f"/s/{sid.hex}/t/t1/act", {"action": "reload", "n": None, "text": None, "value": None, "submit": False})
    assert client.post(f"/api/browser/{sid}/t/t1/nav", json={"action": "click"}).status_code == 400
    assert client.post(f"/api/browser/{sid}/t/t1/input", json={"kind": "click", "x": 10, "y": 20}).status_code == 200
    assert fake.calls[-1][2] == {"kind": "click", "x": 10.0, "y": 20.0, "text": None, "key": None, "dy": None}

    # 助手正在操作这一页：用户先别动
    rules.activity.begin(sid.hex, "t1", 0, "读页面")
    for path, body in ((f"/api/browser/{sid}/t/t1/nav", {"action": "back"}), (f"/api/browser/{sid}/t/t1/input", {"kind": "key", "key": "Enter"})):
        busy = client.post(path, json=body)
        assert busy.status_code == 409 and busy.json() == {"code": "BUSY", "message": "助手正在操作这一页，先点「停下」再动手"}

    shot = client.get(f"/api/browser/{sid}/t/t1/shot?rev=3")
    assert shot.status_code == 200 and shot.content == b"\xff\xd8jpeg" and shot.headers["x-rev"] == "7"
    assert shot.headers["cache-control"] == "no-store" and shot.headers["content-type"] == "image/jpeg"
    assert client.delete(f"/api/browser/{sid}/t/t2").status_code == 204
    assert fake.calls[-1][:2] == ("DELETE", f"/s/{sid.hex}/t/t2")

    # 标签号不合规矩：不往浏览器那边发
    before = len(fake.calls)
    assert client.post(f"/api/browser/{sid}/t/a.b/nav", json={"action": "back"}).status_code == 404
    assert client.get(f"/api/browser/{sid}/t/t1%3Fx/shot").status_code == 404
    assert len(fake.calls) == before


def test_stream_needs_a_ticket(panel):
    user, sid, client, fake = panel
    t = client.post(f"/api/browser/{sid}/t/t1/ticket", json={})
    assert t.status_code == 200 and t.json()["url"].startswith("/api/browser/stream?ticket=")
    ticket = t.json()["url"].split("=", 1)[1]
    assert rules.activity.redeem(ticket) == (sid.hex, "t1", str(user.id))
    assert client.get("/api/browser/stream?ticket=nope").status_code == 403
    assert client.get("/api/browser/stream").status_code == 403


def test_keeping_a_download_puts_it_into_the_conversation(panel, audit_rows, run_tool):
    pytest.importorskip("app.modules.attachments.service")
    user, sid, client, fake = panel
    r = client.post(f"/api/browser/{sid}/downloads/d1/keep", json={})
    assert r.status_code == 200, r.text
    assert r.json()["fileName"] == "技术要求.txt" and r.json()["qaSessionId"] == str(sid) and fake.dropped == ["d1"]
    assert audit_rows("browser.download.keep")[-1].detail["name"] == "技术要求.txt"
    listed = client.get(f"/api/chat/attachments?sessionId={sid}")
    assert listed.status_code == 200 and [a["fileName"] for a in listed.json()] == ["技术要求.txt"]
    # 助手这就读得到
    read = run_tool(user, "read_attachments", {"query": "设计压力"}, session=str(sid))
    assert "10 MPa" in text_of(read), text_of(read)

    # 放不进对话的格式：不收，下载的文件还留在浏览器那边
    bad = client.post(f"/api/browser/{sid}/downloads/d2/keep", json={})
    assert bad.status_code == 422 and bad.json()["code"] == "ATTACH_FORMAT" and fake.dropped == ["d1"]
    assert client.delete(f"/api/browser/{sid}/downloads/d2").status_code == 204 and fake.dropped == ["d1", "d2"]


# ── PPT 模板清单 ─────────────────────────────────────

def test_ppt_template_list_matches_what_make_ppt_accepts(auth_client, set_config, tmp_path, db):
    from app.tools import ppt

    folder = tmp_path / "tpl"
    (folder / "previews").mkdir(parents=True)
    (folder / "blue.pptx").write_bytes(b"PK")
    (folder / "previews" / "blue.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (folder / "templates.json").write_text(json.dumps({"templates": [
        {"id": "blue", "name": "蓝色图标", "tags": ["商务"], "file": "blue.pptx", "preview": "previews/blue.png", "slides": 39,
         "license": "CC BY 4.0", "credit": "Presentation template by SlidesCarnival", "source": "https://www.slidescarnival.com/"}]}), encoding="utf-8")
    set_config("ppt.template_dir", str(folder))

    client = auth_client(permissions=["qa.internal"])
    assert client.get("/api/ppt-templates").json() == []          # 后台没开 PPT 这种文件：不给选
    set_config("assistant.file.pptx", "on")
    rows = client.get("/api/ppt-templates").json()
    assert [r["name"] for r in rows] == ["自由设计", "RTQEN 靛蓝", "深海蓝", "石墨橙", "蓝色图标"]
    assert [r["id"] for r in rows] == [t.id for t in ppt.templates(db)]      # 就是 make_ppt 认的那些编号
    blue = rows[-1]
    assert blue["tags"] == ["商务"] and blue["slides"] == 39 and blue["previews"] == 1 and blue["license"] == "CC BY 4.0"
    assert ppt.pick_template(ppt.templates(db), None, blue["id"]).name == "蓝色图标"

    cover = client.get(f"/api/ppt-templates/{blue['id']}/preview/1")
    assert cover.status_code == 200 and cover.headers["content-type"] == "image/png"
    assert client.get(f"/api/ppt-templates/{blue['id']}/preview/2").status_code == 404
    assert client.get(f"/api/ppt-templates/{rows[0]['id']}/preview/1").status_code == 404


def test_ppt_template_admin_is_read_only_and_says_so(auth_client):
    assert auth_client(permissions=["qa.internal"]).get("/api/ppt-templates/admin").status_code == 403
    admin = auth_client(permissions=["template.manage"])
    data = admin.get("/api/ppt-templates/admin").json()
    assert data["builtInMissing"] == 0 and data["licenses"][-1] == "公司自有" and data["allTypes"][0] == {"code": "cover", "label": "封面"}
    assert data["items"][0]["name"] == "自由设计" and data["items"][0]["status"] == "ready"
    for method, path in (("post", "/api/ppt-templates/admin/import"), ("post", "/api/ppt-templates/admin/upload"),
                         ("patch", f"/api/ppt-templates/admin/{uuid.uuid4()}"), ("delete", f"/api/ppt-templates/admin/{uuid.uuid4()}"),
                         ("post", f"/api/ppt-templates/admin/{uuid.uuid4()}/reanalyze")):
        r = getattr(admin, method)(path)
        assert r.status_code == 501 and r.json()["code"] == "NOT_IMPLEMENTED" and "没有接上" in r.json()["message"], path
