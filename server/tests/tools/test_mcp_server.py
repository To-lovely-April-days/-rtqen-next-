"""用官方库的真客户端连 /mcp：认人、列工具、调工具、进度、卡片数据。"""
from __future__ import annotations

import json

import httpx
import pytest

from tests.tools.conftest import rtqen, text_of


def test_no_token_is_rejected_before_anything_else(live):
    r = httpx.post(f"{live}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
    assert r.json()["code"] == "TOOL_TOKEN_INVALID"


def test_forged_and_expired_tokens_are_rejected(live, make_user, tool_token):
    user = make_user()
    good = tool_token(user)
    head, _, sig = good.partition(".")
    forged = head + "." + sig[::-1]
    expired = tool_token(user, ttl_minutes=-1)
    for token in (forged, expired, "abc", "a.b"):
        r = httpx.post(f"{live}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                       headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})
        assert r.status_code == 401, token


def test_login_jwt_is_not_a_tool_token(live, auth_client):
    c = auth_client(role="presales")
    r = httpx.post(f"{live}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Authorization": f"Bearer {c.token}", "Accept": "application/json, text/event-stream"})
    assert r.status_code == 401


async def test_lists_only_the_tools_this_user_may_use(mcp, make_user, tool_token):
    staff = make_user(permissions=["qa.internal"])
    async with mcp(tool_token(staff)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert {"search_knowledge", "read_document", "calculate", "convert_unit", "web_search", "open_webpage",
            "show_block", "show_table"} <= names

    no_qa = make_user(permissions=[])
    async with mcp(tool_token(no_qa)) as client:
        tools = (await client.list_tools()).tools
    names = {t.name for t in tools}
    assert "search_knowledge" not in names and "read_document" not in names
    assert "calculate" in names
    # 说明是给模型看的中文原话，参数格式是手写的
    calc = next(t for t in tools if t.name == "calculate")
    assert "sqrt" in calc.description
    assert calc.input_schema["required"] == ["expression"]


async def test_customer_gets_display_tools_but_no_outbound_tools(mcp, make_user, tool_token, kb):
    ds = kb.ensure_dataset("tech", "技术资料")
    kb.add_text(ds, "a.txt", "设计压力 2.5 MPa")
    customer = make_user(role="customer", kind="Customer")
    async with mcp(tool_token(customer)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "show_table" in names and "show_block" in names
        assert not names & {"web_search", "open_webpage"}
        denied = await client.call_tool("web_search", {"query": "哈氏合金"})
        assert denied.is_error
        # 默认的查资料范围不给外部客户（资料那块换上按密级算的实现后才可能给公开资料）
        if "search_knowledge" in names:
            r = await client.call_tool("search_knowledge", {"query": "设计压力"})
            assert "2.5 MPa" not in text_of(r)


async def test_call_returns_text_for_the_model_and_cards_for_the_ui(mcp, make_user, tool_token):
    user = make_user()
    async with mcp(tool_token(user)) as client:
        calc = await client.call_tool("calculate", {"expression": "（2+3）×4"})
        assert not calc.is_error
        assert text_of(calc) == "（2+3）×4 = 20"
        assert rtqen(calc)["step"] == {"tool": "calculate", "label": "计算", "detail": "（2+3）×4", "result": "= 20",
                                       "status": "done", "empty": False}
        assert rtqen(calc)["cards"] == [] and rtqen(calc)["sources"] == []
        assert rtqen(calc)["result"] == "= 20" and rtqen(calc)["label"] == "计算" and 20 in rtqen(calc)["computed"]

        table = await client.call_tool("show_table", {
            "kind": "compare", "title": "方案对比", "columns": [{"label": "项目"}, {"label": "A", "type": "money"}],
            "rows": [["价格", "12.5"]], "highlight": 1})
        card = rtqen(table)["cards"][0]
        assert card["kind"] == "table" and card["style"] == "compare" and card["rows"] == [["价格", "12.5"]]
        assert card["highlight"] == 1 and card["replaces"] is None
        # 模型只看到一句话，看不到表格数据
        assert "12.5" not in text_of(table) and "方案对比" in text_of(table)


async def test_progress_reaches_the_client(mcp, make_user, tool_token, kb):
    ds = kb.ensure_dataset("tech", "技术资料")
    kb.add_text(ds, "高压釜操作规程.txt", "密封面每次开釜后检查，发现划痕要研磨。")
    user = make_user(permissions=["qa.internal"])
    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress, total, message):
        seen.append((progress, total, message))

    async with mcp(tool_token(user)) as client:
        r = await client.call_tool("search_knowledge", {"query": "密封面 检查"}, progress_callback=on_progress)
    assert "[1]" in text_of(r) and "密封面" in text_of(r)
    assert seen, "没收到进度"
    assert any("资料库" in (m or "") for _, _, m in seen)
    assert rtqen(r)["sources"][0]["n"] == 1


async def test_bad_arguments_and_unknown_tools_tell_the_model(mcp, make_user, tool_token):
    user = make_user()
    async with mcp(tool_token(user)) as client:
        missing = await client.call_tool("calculate", {})
        assert missing.is_error and "缺 expression" in text_of(missing)
        garbage = await client.call_tool("calculate", {"expression": "2+rm -rf"})
        assert garbage.is_error and "算不了" in text_of(garbage)
        nope = await client.call_tool("run_shell", {"cmd": "ls"})
        assert nope.is_error and "没有开启" in text_of(nope)


async def test_permissions_are_read_fresh_on_every_call(mcp, make_user, tool_token, db, kb, audit_rows):
    from app.modules.accounts.models import AppUser, Role

    ds = kb.ensure_dataset("tech", "技术资料")
    kb.add_text(ds, "a.txt", "设计压力 2.5 MPa")
    user = make_user(permissions=["qa.internal"])
    async with mcp(tool_token(user)) as client:
        ok = await client.call_tool("search_knowledge", {"query": "设计压力"})
        assert not ok.is_error and "2.5 MPa" in text_of(ok)

        # 中途收掉权限：同一张令牌、同一条连接，下一次调用就不行了
        role = db.get(Role, db.get(AppUser, user.id).role_id)
        role.permissions = []
        db.commit()
        denied = await client.call_tool("search_knowledge", {"query": "设计压力 多少"})
        assert denied.is_error and "2.5 MPa" not in text_of(denied)
        assert audit_rows("tool.denied")

        # 中途停用账号：调用直接被拒
        db.get(AppUser, user.id).is_active = False
        db.commit()
        from mcp import MCPError
        with pytest.raises(MCPError):
            await client.call_tool("calculate", {"expression": "1+1"})


async def test_tool_can_be_switched_off_in_settings(mcp, make_user, tool_token, set_config):
    user = make_user()
    set_config("assistant.tool.web_search", "off")
    set_config("assistant.tool.fetch_url.roles", "admin")
    async with mcp(tool_token(user)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "web_search" not in names and "open_webpage" not in names and "show_table" in names
        r = await client.call_tool("web_search", {"query": "哈氏合金"})
        assert r.is_error and "没有开启" in text_of(r)


def test_every_tool_call_leaves_one_audit_row(run_tool, make_user, audit_rows):
    """后台「助手工具」页数的就是这个：每次真的干了活的调用记一条，带工具名、用时；没让用的、参数不对的不算。"""
    user = make_user(permissions=["qa.internal"])
    run_tool(user, "calculate", {"expression": "1+1"})
    run_tool(user, "calculate", {})
    run_tool(user, "没有这个工具", {})
    (row,) = audit_rows("qa.tool")
    assert row.result == "Success" and row.username == user.username and row.target_type == "qa_session"
    assert row.detail["tool"] == "calculate" and row.detail["ms"] >= 0 and '"1+1"' in row.detail["args"]
    run_tool(user, "calculate", {"expression": "1+"})
    assert audit_rows("qa.tool")[-1].result == "Failed"


def test_audit_keeps_only_the_length_of_private_text(run_tool, make_user, audit_rows, set_config):
    """记忆、要问用户的话、代码、写给别人看的内容：操作记录里只记多长，不记写了什么。
    qa.correction 除外：它本来就是留着给改进用的，和老系统一样。"""
    set_config("vision.enabled", "true")
    user = make_user(permissions=["qa.internal", "price.view"])
    secret = "华东理工底价四十二万"
    for name, args in [
        ("remember", {"text": secret, "kind": "customer", "reason": secret}),       # 模型自己多写的参数也不记
        ("forget", {"ref": secret}),
        ("ask_user", {"question": secret, "options": [{"label": secret}, {"label": "乙"}]}),
        ("inquiry_form", {"title": secret, "groups": [{"name": secret, "items": [{"field": secret, "status": "must"}]}]}),
        ("note_correction", {"wrong": secret, "right": secret}),
        ("show_table", {"kind": "plain", "title": secret, "columns": [{"label": secret}], "rows": [[secret]], "note": secret}),
        ("browser_act", {"action": "type", "n": 1, "text": secret}),
        ("run_python", {"code": f"print('{secret}')"}),
        ("make_ppt", {"pages": [{"type": "cover", "title": secret}]}),
        ("view_image", {"file": "a.png", "question": secret}),
        ("cost_estimate", {"title": secret, "subtitle": secret, "groups": [{"name": secret, "lines": []}]}),
    ]:
        run_tool(user, name, args, session=f"s-{name}")
        row = audit_rows("qa.tool")[-1]
        assert row.detail["tool"] == name and row.detail["ms"] >= 0
        assert secret not in str(row.detail) and "字，内容不记" in row.detail["args"], name
    assert audit_rows("qa.assistant.ask") and not [
        r.action for r in audit_rows() if r.action != "qa.correction" and secret in json.dumps(r.detail, ensure_ascii=False)]
    assert '"action": "type"' in next(r for r in audit_rows("qa.tool") if r.detail["tool"] == "browser_act").detail["args"]
