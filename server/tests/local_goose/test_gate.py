"""「每次都问」的把关：只看工具名和参数。"""
from __future__ import annotations

import json

import pytest

from app.goose.acp import PermissionOption, PermissionRequest, SessionInfo, ToolCall, ToolCallUpdate
from app.modules.local_goose.files import LinkWorkdir
from app.modules.local_goose.gate import ASK, AUTO, REFUSE, Book, outside
from app.goose.workdir import WorkdirError

OPTIONS = [PermissionOption(k, k, k) for k in ("allow_always", "allow_once", "reject_once", "reject_always")]


def call(name="shell", ext="developer", raw=None, cid="c1"):
    return ToolCall("g", cid, "", name, ext, raw if raw is not None else {"command": "ls"})


def req(raw=None, cid="c1", rid="r1"):
    return PermissionRequest(session_id="g", request_id=rid, tool_call_id=cid, options=OPTIONS,
                             raw_input=raw if raw is not None else {"command": "ls"})


def judge(*calls, r=None):
    book = Book()
    for c in calls:
        book.note(c)
    r = r or req()
    book.note(r)
    return book.judge(r)


def asked(book, r):
    book.note(r)
    return book.judge(r)


def test_only_company_tools_and_load_skill_pass_without_asking():
    raw = {"query": "x"}
    assert judge(call("steward__kb_search", "steward", raw), r=req(raw)) == AUTO
    assert judge(call("load_skill", "skills", raw), r=req(raw)) == AUTO
    assert judge(call()) == ASK
    assert judge(call("read_image", "developer", raw), r=req(raw)) == ASK
    # 找不到、参数对不上、编号重了、名字像公司工具但不是公司的
    assert judge() == ASK
    assert judge(call("steward__kb_search", "steward", raw), r=req({"query": "y"})) == ASK
    assert judge(call("steward__kb_search", "steward", raw), call("shell", "developer", raw), r=req(raw)) == ASK
    assert judge(call("steward__kb_search", "evil", raw), r=req(raw)) == ASK


def test_reused_number_in_a_later_turn_is_fine():
    raw = {"query": "x"}
    book = Book()
    for _ in range(2):
        book.note(call("steward__kb_search", "steward", raw))
        assert asked(book, req(raw)) == AUTO
        book.note(ToolCallUpdate("g", "c1", "completed"))
    book.note(call())                                      # 没做完就结束了的一轮
    book.note(SessionInfo("g", running=False))
    book.note(call("steward__kb_search", "steward", raw))
    assert asked(book, req(raw)) == AUTO


@pytest.mark.parametrize(("size", "want"), [(20_000, ASK), (20_001, REFUSE)])
def test_too_long_to_read_is_refused(size, want):
    raw = {"command": "x" * size}
    assert judge(call(raw=raw), r=req(raw)) == want


def test_unasked_is_noticed():
    book = Book()
    c = call()
    book.note(c)
    assert book.note(ToolCallUpdate("g", "c1", "completed")) is c
    book.note(c)
    book.answered(req(), True)
    assert book.note(ToolCallUpdate("g", "c1", "in_progress")) is None
    assert book.note(ToolCallUpdate("g", "c1", "completed")) is None
    book.note(c)                                           # 上一次的同意管不到下一次
    assert book.note(ToolCallUpdate("g", "c1", "in_progress")) is c
    book = Book()
    book.note(c)
    book.answered(req(), False)
    assert book.note(ToolCallUpdate("g", "c1", "failed")) is None
    book.loading.add("g")                                  # 重放的历史不算
    book.note(c)
    assert book.note(ToolCallUpdate("g", "c1", "completed")) is None


def card(c, r, **kw):
    book = Book()
    if c:
        book.note(c)
    book.note(r)
    return book.card(r, **{"ask_id": "a", "device_name": "d", "folder": "/w", "platform": "darwin-arm64", **kw})["action"]


def test_card_shows_everything_that_matters():
    raw = {"path": "x.txt", "content": "字" * 200_001}
    a = card(call("write", raw=raw), req(raw))
    assert (a["kind"], len(a["content"]), a["truncated"], a["outside"]) == ("write", 200_000, True, False)
    # 多一个参数就不按「命令」显示，原样给出来；不认识的也是
    odd = {"command": "ls", "cwd": "/etc"}
    a = card(call(raw=odd), req(odd))
    assert a["kind"] == "other" and json.loads(a["command"]) == odd
    assert card(None, req())["kind"] == "other"


@pytest.mark.parametrize(("folder", "path", "platform", "want"), [
    ("/w/a", "b.txt", "darwin-arm64", False), ("/w/a", "../b.txt", "darwin-arm64", True),
    ("/w/a", "/w/ab/c", "darwin-arm64", True), ("/w/a", "/w/a/../a/c", "darwin-arm64", False),
    ("/w/a", "~/x", "darwin-arm64", True),
    ("D:\\资料", "a\\b.txt", "win32-x64", False), ("D:\\资料", "d:/资料/B.txt", "win32-x64", False),
    ("D:\\资料", "C:\\x", "win32-x64", True), ("D:\\资料", "..\\x", "win32-x64", True),
    ("D:\\资料", "\\\\server\\x", "win32-x64", True), ("D:\\资料", "\\x", "win32-x64", True),
])
def test_outside(folder, path, platform, want):
    assert outside(folder, path, platform) is want


def test_files_only_rules_and_skills():
    wd = LinkWorkdir()
    wd.write_files({".goosehints": "规矩", ".agents/skills/a/SKILL.md": "x", ".agents/skills/a/.rtqen": ""})
    assert wd.files == {"rules.md": "规矩", "skills/a/SKILL.md": "x"}
    assert wd.marked_dirs(".agents/skills", ".rtqen") == []
    with pytest.raises(WorkdirError):
        wd.write_files({"别的.txt": ""})
    with pytest.raises(WorkdirError):
        wd.write_files({".goosehints": "x" * (256 * 1024 + 1)})
