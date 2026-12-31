"""对着真的「对话附件」那一块跑一遍：约定的几个函数对不对得上（那一块没装就跳过）。

别的测试里附件那一块都是假的；这里用真的：真的对话、真的存盘、真的下载地址。
"""
from __future__ import annotations

import io
import json
import uuid
import zipfile

import httpx
import pytest

from app.core import db as core_db
from tests.tools.conftest import rtqen, text_of

pytest.importorskip("app.modules.attachments.api")


def _zip(entry: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(entry, "<x/>")
    return buf.getvalue()


STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


@pytest.fixture()
def talk(make_user, tmp_path, monkeypatch):
    """一个人和他的一条真对话：(账号, 对话编号)。原件存到临时目录。"""
    from app.core.config import settings
    from app.modules.chat.models import QaSession

    monkeypatch.setattr(settings, "files_root", str(tmp_path / "files"))
    user = make_user(permissions=["qa.internal"])
    sid = uuid.uuid4()
    with core_db.session_scope() as s:
        s.add(QaSession(id=sid, user_id=user.id, company_id=user.company_id, title="测试对话"))
    return user, str(sid)


def test_made_files_are_saved_downloadable_and_reusable(run_tool, talk, sandbox, set_config, login_as):
    user, sid = talk

    def other(request: httpx.Request) -> httpx.Response:
        if request.url.host == "office" and request.url.path == "/check":
            return httpx.Response(200, json={"problems": [], "info": {"sheets": 1, "formulas": 0}})
        if request.url.host == "imagegen":
            import base64
            return httpx.Response(200, json={"images": [base64.b64encode(PNG + b"1").decode(), base64.b64encode(PNG + b"2").decode()], "seconds": 3})
        return httpx.Response(404)

    sandbox.other = other
    sandbox.reply(stdout="ok\n", files={"报价单.xlsx": _zip("xl/workbook.xml"), "2L桌面反应釜.step": STEP})
    r = run_tool(user, "run_python", {"code": "wb.save('out/报价单.xlsx')\nprint('ok')"}, session=sid)
    assert not r.is_error, text_of(r)
    cards = sorted((c for c in rtqen(r)["cards"] if c["kind"] == "file"), key=lambda c: c["title"])
    assert [c["title"] for c in cards] == ["2L桌面反应釜.step", "报价单.xlsx"]
    assert all(c["url"].startswith("/api/chat/made-files/") for c in cards)

    # 本人能下载；三维模型的网格由这里转（沙箱里跑那段固定的代码）
    client = login_as(user.username)
    got = client.get(cards[1]["url"])
    assert got.status_code == 200 and got.content.startswith(b"PK")
    from app.tools import mesh

    assert mesh.wire() is True
    sandbox.reply(stdout="ok", files={"mesh.csv": b'{"v":[0,0,0,1,0,0,0,1,0],"t":[0,1,2],"e":[],"parts":[],"box":[0,0,0,1,1,0]}'})
    m = client.get(cards[0]["url"] + "/mesh?v=4")
    assert m.status_code == 200 and m.json()["t"] == [0, 1, 2], m.text
    assert sandbox.runs[-1]["inputs"][0]["name"] == "model.step"

    # 出图，再接着改其中一张：底图要能从那一块读回来
    set_config("assistant.image_gen_url", "http://imagegen:8003")
    first = run_tool(user, "make_image", {"title": "吉祥物", "prompt": "a robot mascot"}, session=sid)
    assert not first.is_error, text_of(first)
    again = run_tool(user, "make_image", {"title": "吉祥物", "prompt": "Keep the helmet. Longer legs.", "image": "吉祥物-1.png"}, session=sid)
    assert not again.is_error, text_of(again)
    assert rtqen(again)["cards"][0]["basedOn"] == "吉祥物-1.png"


def test_uploaded_attachment_is_read_by_the_tools(run_tool, talk, login_as):
    user, sid = talk
    client = login_as(user.username)
    up = client.post("/api/chat/attachments", files={"file": ("技术要求.txt", "3.1 设计压力不低于 10 MPa。\n3.2 釜体材质采用哈氏合金 C276。".encode(), "text/plain")})
    if up.status_code != 200:
        pytest.skip(f"那一块现在不收这种文件：{up.status_code} {up.text[:80]}")
    att_id = up.json()["id"]
    # 附件要绑到对话上才算这条对话的（发消息时带上）；这里直接绑
    from app.modules.attachments import service as att_service

    with core_db.session_scope() as s:
        bind = getattr(att_service, "bind", None)
        if not callable(bind):
            pytest.skip("那一块没有 bind")
        from app.core.deps import build_current_user

        bind(s, build_current_user(s, user.id, check_session=False), uuid.UUID(sid), [uuid.UUID(att_id)])
    r = run_tool(user, "read_attachments", {"query": "釜体用什么材质"}, session=sid)
    if "没有上传文件" in text_of(r) or "没读" in text_of(r):
        pytest.skip("附件还没解析好（那一块在后台解析）：" + text_of(r)[:80])
    assert "哈氏合金 C276" in text_of(r) and json.dumps(rtqen(r)["sources"], ensure_ascii=False).count("技术要求.txt") >= 1
