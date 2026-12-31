"""use_computer 自己的规矩：谁能用、要用的文件怎么找、一次只做一件。电脑助手那一段换成假的，不走 goose。"""
from __future__ import annotations

import asyncio
import threading
import uuid
from types import SimpleNamespace

import pytest

from app.core import db as core_db
from app.core.deps import build_current_user
from app.core.identity import issue_tool_token
from app.modules.chat.turns import manager
from app.modules.pc.handoff import LocalFile, Result
from app.tools import base, files, pc_files, pc_tools, server, services
from app.tools.base import ToolContext
from app.tools.models import ToolMadeFile
from app.tools.registry import registry


class FakeHandoff:
    """假的「交给电脑助手」：记下交过来的东西，``hold`` 设了就一直做到放手。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[LocalFile], bool]] = []
        self.hold: threading.Event | None = None
        self.result = Result(True, True, "电脑上的操作做完了：好了", "做完了")
        self.cancelled = False

    async def run(self, task, files, allowed, emit):
        self.calls.append((task, list(files), allowed))
        await emit("pc_step", {"n": 3, "say": "点「发送」", "state": "doing"})
        try:
            while self.hold is not None and not self.hold.is_set():
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return self.result


@pytest.fixture()
def desk(app, make_user, monkeypatch):
    """一个人在桌面端里问着一句话：desk.call(**参数) → (给模型的话, rtqen)。"""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    user = make_user(permissions=["qa.internal"])
    sid = uuid.uuid4()
    sent: list[str] = []
    fake = FakeHandoff()

    def new_run(**body):
        run = SimpleNamespace(me=SimpleNamespace(id=user.id), body={"pc": True, **body}, active=True, stopping=False, asked=False, state="running",
                              segment=SimpleNamespace(closed=False, emit=lambda kind, p: sent.append(kind)),
                              task=SimpleNamespace(get_loop=lambda: loop, done=lambda: False))
        manager.runs[sid] = run
        return run

    def call(**args):
        r = server._call_sync("use_computer", args, f"Bearer {issue_tool_token(user, str(sid))}", "t1", None)
        return r.content[0].text, r.structured_content["rtqen"]

    monkeypatch.setattr(pc_tools, "make_handoff", lambda me: fake)
    monkeypatch.setattr(pc_tools, "WATCH_SECONDS", 0.02)
    registry.clear()
    d = SimpleNamespace(user=user, sid=sid, sent=sent, fake=fake, new_run=new_run, call=call, run=new_run(), sessions=[])
    d.conv = registry.get(user.id, str(sid))
    yield d
    for db in d.sessions:
        db.close()
    if fake.hold:
        fake.hold.set()
    pc_tools._on_turn_end(sid)
    manager.runs.clear()
    registry.clear()
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


def _ctx(d) -> ToolContext:
    db = core_db.new_session()
    d.sessions.append(db)
    return ToolContext(me=build_current_user(db, d.user.id, check_session=False), db=db, conv=d.conv, kb=None, call_id="t", session_id=str(d.sid))


def _made(d, name: str, url: str) -> None:
    with core_db.session_scope() as s:
        s.add(ToolMadeFile(user_id=d.user.id, session_id=str(d.sid), file_id=url, name=name, kind="xlsx", url=url))


def test_who_gets_the_tool(make_user, set_config):
    def has(user) -> bool:
        with core_db.session_scope() as s:
            return "use_computer" in {t.name for t in base.tools_for(build_current_user(s, user.id, check_session=False), s)}

    staff = make_user(permissions=["qa.internal"])
    assert has(staff)
    assert not has(make_user(permissions=["qa.public"])) and not has(make_user(role="customer", kind="Customer"))
    set_config("pc.enabled", "off")
    assert not has(staff)


def test_only_when_asked_from_the_desktop_client(desk):
    for body in ({"pc": None}, {"skillTest": {"code": "x", "on": True}}):
        desk.new_run(**body)
        text, rt = desk.call(task="打开记事本")
        assert "不是在 Windows 电脑的 RTQEN 桌面端里说的" in text and rt["step"]["status"] == "error"
    manager.runs.clear()
    assert "桌面端" in desk.call(task="打开记事本")[0]
    assert desk.fake.calls == []


def test_yes_lasts_for_this_answer_only(desk):
    assert desk.call(task="打开记事本")[1]["result"] == "做完了"
    desk.call(task="写一行字")
    desk.new_run()
    desk.call(task="再写一行")
    assert [c[2] for c in desk.fake.calls] == [False, True, False]


def test_files_are_found_by_name(desk):
    _made(desk, "报价单.xlsx", "/api/chat/made-files/1")
    _made(desk, "报价单.xlsx", "/api/chat/made-files/2")
    _made(desk, "旧表.xlsx", "/api/chat/made-files/3")
    desk.conv.turn.memo["files_made"] = {"报价单.xlsx": {"count": 2, "draft": "f"}}
    assert "留着了" in pc_files.keep_text(_ctx(desk), "页面.html", "\ufeff<html>".encode())
    # 点名的、task 里提到的这一轮做的、save 里现写的；以前做的只有点名才带
    desk.call(task="把 out/页面.html 和报价单.xlsx、旧表.xlsx 发给他", files=["《报价单.xlsx》"], save=[{"name": "a/说明.txt", "text": "你好"}, {"name": "空.txt", "text": ""}])
    assert desk.fake.calls[0][1] == [LocalFile("报价单.xlsx", url="/api/chat/made-files/2"), LocalFile("页面.html", text="<html>"),
                                     LocalFile("说明.txt", text="你好")]


def test_missing_and_oversized_files_do_not_start(desk):
    text, rt = desk.call(task="把 out/没有.html 用浏览器打开", files=["也没有.xlsx"])
    assert "用户的电脑上没有「也没有.xlsx」「没有.html」" in text and rt["result"] == "找不到文件"
    assert "太长了" in desk.call(task="打开", save=[{"name": "a.txt", "text": "字" * 400_001}])[0]
    assert desk.fake.calls == []
    # 别的对话、别人做的文件拿不到
    with core_db.session_scope() as s:
        s.add(ToolMadeFile(user_id=uuid.uuid4(), session_id=str(desk.sid), file_id="9", name="别人的.xlsx", kind="xlsx", url="/x"))
    assert "没有「别人的.xlsx」" in desk.call(task="打开", files=["别人的.xlsx"])[0]


def test_text_files_are_kept_only_for_the_desktop(desk):
    desk.new_run(pc=False)
    assert pc_files.keep_text(_ctx(desk), "页面.html", b"x") is None
    desk.new_run()
    assert pc_files.keep_text(_ctx(desk), "大.html", b"x" * (pc_files.MAX_TEXT_BYTES + 1)) is None


def test_text_files_are_not_kept_when_the_tool_cannot_be_used(desk, set_config):
    desk.new_run(skillTest={"code": "x", "on": True})
    assert pc_files.keep_text(_ctx(desk), "页面.html", b"x") is None
    desk.new_run()
    set_config("pc.enabled", "off")
    assert pc_files.keep_text(_ctx(desk), "页面.html", b"x") is None


@pytest.mark.xfail(reason="app/tools/files.py 的 deliver_files 还没调 pc_files.keep_text；接上以后把这个标记去掉")
def test_text_files_written_by_code_reach_the_computer(desk):
    """代码写到 out/ 的网页，从 deliver_files 一路到 use_computer：内容原样送过去，不用助手重抄一遍。"""
    ran = services.RunResult("", None, [], 0.1, files=[services.SandFile("页面.html", "<h1>你好</h1>".encode())])
    text, done, failed, cards = files.deliver_files(_ctx(desk), ran)
    assert "《页面.html》留着了" in text and "没收下" not in text and (done, failed, cards) == ([], [], [])
    desk.call(task="把网页发给他", files=["页面.html"])
    assert desk.fake.calls[0][1] == [LocalFile("页面.html", text="<h1>你好</h1>")]


def test_long_jobs_are_waited_for_in_slices(desk, monkeypatch):
    monkeypatch.setattr(pc_tools, "WAIT_SLICE", 0.15)
    desk.fake.hold = threading.Event()
    text, rt = desk.call(task="整理文件夹")
    assert "电脑上还在做，没有停（正在操作，做到第 3 步：点「发送」）" in text and rt["result"] == "还在做" and rt["step"]["status"] == "done"
    # 这时候叫别的事：不开始
    text, rt = desk.call(task="打开计算器")
    assert "正在做另一件事（整理文件夹）" in text and rt["step"]["status"] == "error"
    desk.fake.hold.set()
    assert "做完了" in desk.call(task="随便写的", wait=True)[0]
    assert len(desk.fake.calls) == 1
    # 做完了、结果也拿走了：再等就说没有
    assert "没有正在做的事" in desk.call(task="整理文件夹", wait=True)[0]


@pytest.mark.parametrize("how", ["stopping", "asked", "closed", "end"])
def test_when_the_answer_stops_the_mouse_stops(desk, monkeypatch, how):
    monkeypatch.setattr(pc_tools, "WAIT_SLICE", 5)
    desk.fake.hold = threading.Event()

    def stop() -> None:
        if how == "closed":
            desk.run.segment.closed = True
        elif how == "end":
            pc_tools._on_turn_end(desk.sid)
        else:
            setattr(desk.run, how, True)

    threading.Timer(0.1, stop).start()
    text, rt = desk.call(task="整理文件夹")
    assert "电脑上的操作也跟着停了" in text and rt["step"]["status"] == "error"
    for _ in range(100):
        if desk.fake.cancelled:
            break
        threading.Event().wait(0.02)
    assert desk.fake.cancelled
