"""内置浏览器面板的实时画面：真起后端，代转一个假浏览器容器推过来的连续帧（接口在 app/tools/router.py）。

别的面板接口（标签、截图、停下、下载放进附件）在 tests/tools/test_review_fixes.py 里测过，这里补那边没跑过的那一路。
"""
from __future__ import annotations

import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
import uvicorn

from app.core import db as core_db
from app.modules.chat.models import QaSession
from tests.conftest import DEFAULT_PASSWORD
from tests.goose.harness import free_port, wait_port

pytestmark = pytest.mark.file_db


def frame(n: int) -> bytes:
    """和 deploy/browser 推的一样：每段一张 JPEG，带 Content-Length（LiveView.tsx 靠它切帧）。"""
    jpeg = b"\xff\xd8" + bytes([n]) * 2000
    return b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s\r\n" % (len(jpeg), jpeg)


class Container:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.go = threading.Event()           # 放第二帧
        self.closed = threading.Event()       # 对面断开了
        me = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def do_GET(self) -> None:
                me.paths.append(self.path)
                if not self.path.endswith("/t/t1/stream"):
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                try:
                    self.wfile.write(frame(1))
                    me.go.wait(10)
                    for _ in range(400):
                        self.wfile.write(frame(2))
                        time.sleep(0.01)
                except OSError:
                    me.closed.set()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture()
def panel(app, make_user, set_config):
    """（登录好的客户端, 对话编号, 假浏览器容器）。"""
    box = Container()
    set_config("browser.url", box.url)
    user = make_user(permissions=["qa.internal"])
    sid = uuid.uuid4()
    with core_db.session_scope() as s:
        s.add(QaSession(id=sid, user_id=user.id, company_id=user.company_id, title="测试对话"))
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_port(port)
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10, trust_env=False, headers={"X-Terminal-Id": "t1"}) as c:
        token = c.post("/api/auth/login", json={"username": user.username, "password": DEFAULT_PASSWORD, "terminalId": "t1"}).json()["token"]
        c.headers["Authorization"] = f"Bearer {token}"
        yield c, sid, box
    box.go.set()
    server.should_exit = True
    thread.join(15)
    box.server.shutdown()
    box.server.server_close()


def test_frames_pass_through_as_they_come_and_closing_the_panel_cuts_the_source(panel):
    c, sid, box = panel
    url = c.post(f"/api/browser/{sid}/t/t1/ticket", json={}).json()["url"]
    # 界面取流时不带登录头，只认票
    with httpx.stream("GET", str(c.base_url).rstrip("/") + url, timeout=10, trust_env=False) as r:
        assert r.status_code == 200
        assert r.headers["content-type"] == "multipart/x-mixed-replace; boundary=frame"
        assert r.headers["cache-control"] == "no-store" and r.headers["x-accel-buffering"] == "no"
        chunks = r.iter_raw()
        got = b""
        while len(got) < len(frame(1)):          # 第二帧还没推：第一帧现在就得到，不能攒着
            got += next(chunks)
        assert got == frame(1)
        box.go.set()
        assert next(chunks).startswith(b"--frame")
    assert box.closed.wait(5), "面板关了，还在从浏览器容器那边取画面"
    assert box.paths == [f"/s/{sid.hex}/t/t1/stream"]


def test_a_closed_tab_has_no_picture(panel):
    c, sid, box = panel
    url = c.post(f"/api/browser/{sid}/t/t9/ticket", json={}).json()["url"]
    assert c.get(url).status_code == 404          # 界面退回到一张张截图


def test_every_panel_address_the_web_uses_exists(app):
    from tests.contract.web_routes import compare, routes_of, web_calls

    calls = [x for x in web_calls() if x.path.startswith(("/api/browser", "/api/pc"))]
    assert len(calls) >= 10
    assert [(v.call.method, v.call.path) for v in compare(calls, routes_of(app)) if v.status != "matched"] == []
