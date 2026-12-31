"""调内网服务的几件小事：请求体带长度、模型地址从哪来、三维模型转网格、中途给界面发事件。"""
from __future__ import annotations

import json

import httpx
import pytest

from app.core.errors import ApiError
from app.tools import live, mesh, services


def test_json_bodies_always_carry_their_length():
    data, headers = services.json_body({"code": "print('中文')"})
    assert headers["Content-Length"] == str(len(data)) and json.loads(data)["code"] == "print('中文')"


def test_sandbox_run_decodes_files_and_reports_a_dead_sandbox(sandbox):
    sandbox.reply(stdout="ok", files={"a.csv": b"a,b\n"}, images=["data:image/png;base64,AAAA"], skipped=["b.bin（只收 xlsx、docx、pptx、pdf、csv）"])
    r = services.sandbox_run("http://sandbox:8000/", "print('ok')", 20, [services.SandFile("in.txt", b"hello")])
    assert r.stdout == "ok" and r.error is None and r.files[0].name == "a.csv" and r.files[0].data == b"a,b\n"
    assert r.images == ["data:image/png;base64,AAAA"] and r.skipped == ["b.bin（只收 xlsx、docx、pptx、pdf、csv）"]
    assert sandbox.runs[0]["inputs"] == [{"name": "in.txt", "data": "aGVsbG8="}] and sandbox.runs[0]["timeout"] == 20
    sandbox.down = True
    with pytest.raises(services.ServiceDown):
        services.sandbox_run("http://sandbox:8000", "print(1)", 20)


def test_model_endpoint_falls_back_to_the_goose_settings(db, set_config, services_http, monkeypatch):
    from app.goose.settings import goose_settings

    monkeypatch.setattr(goose_settings, "openai_host", "http://10.0.0.5:8000")
    monkeypatch.setattr(goose_settings, "openai_api_key", "sk-company")
    monkeypatch.setattr(goose_settings, "goose_model", "qwen-max")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "好的"}}]})

    services_http(handler)
    assert services.model_chat(db, "系统", "用户") == "好的"
    assert str(seen[0].url) == "http://10.0.0.5:8000/v1/chat/completions" and seen[0].headers["authorization"] == "Bearer sk-company"
    assert json.loads(seen[0].content)["model"] == "qwen-max"
    # 系统设置里单独配了就用配的
    set_config("model.chat.url", "http://model.internal/v1/")
    set_config("model.chat.name", "other")
    db.expire_all()
    services.model_chat(db, "系统", "用户")
    assert str(seen[1].url) == "http://model.internal/v1/chat/completions" and json.loads(seen[1].content)["model"] == "other"
    # 换成「内置演示」：聊天回到环境变量那一组，工具也跟着回去，公司内容不再发到原来填的那家
    set_config("model.chat.provider", "stub")
    db.expire_all()
    services.model_chat(db, "系统", "用户")
    assert str(seen[2].url) == "http://10.0.0.5:8000/v1/chat/completions" and json.loads(seen[2].content)["model"] == "qwen-max"
    assert seen[2].headers["authorization"] == "Bearer sk-company"


def test_model_trouble_raises_model_down(db, set_config, services_http):
    set_config("model.chat.url", "http://model.internal/v1")
    services_http(lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(services.ModelDown):
        services.model_chat(db, "s", "u")

    def refused(request):
        raise httpx.ConnectError("refused")

    services_http(refused)
    with pytest.raises(services.ModelDown):
        services.model_asker(db)("s", "u")


def test_step_is_converted_to_a_mesh_in_the_sandbox(app, sandbox):
    sandbox.reply(stdout="ok 8 12 12 1", files={"mesh.csv": b'{"v":[0,0,0,1,0,0,0,1,0],"t":[0,1,2],"e":[],"parts":[],"box":[0,0,0,1,1,0]}'})
    data = mesh.build(b"ISO-10303-21;\nDATA;", "釜.step")
    assert json.loads(data)["t"] == [0, 1, 2]
    sent = sandbox.runs[0]
    assert sent["inputs"][0]["name"] == "model.step" and sent["timeout"] == 100
    assert "importStep('in/model.step')" in sent["code"] and "out/mesh.csv" in sent["code"]          # 老系统那段转换代码

    sandbox.reply(error="OCP.Standard.Standard_Failure")
    with pytest.raises(ApiError) as failed:
        mesh.build(b"ISO-10303-21;", "坏的.step")
    assert failed.value.status == 422 and failed.value.code == "MESH_FAILED"
    sandbox.down = True
    with pytest.raises(ApiError) as down:
        mesh.build(b"ISO-10303-21;", "釜.step")
    assert down.value.status == 503 and down.value.code == "SANDBOX_UNAVAILABLE" and "照常下载" in down.value.message


def test_mesh_builder_is_registered_with_the_attachments_module():
    router = pytest.importorskip("app.modules.attachments.router")
    assert mesh.wire() is True
    assert router._mesh_builder is mesh.build
    router.register_mesh_builder(None)


def test_live_events_need_a_running_turn(make_user):
    """不在聊天里（没有正在答的那一轮）时发不出去：调用的地方改成攒在工具结果里。"""
    from types import SimpleNamespace

    ctx = SimpleNamespace(session_id="not-a-uuid", me=SimpleNamespace(id=make_user().id))
    assert live.emit(ctx, "ppt_live", {"id": "t1"}) is False
    assert live.emit(ctx, "delta", {"text": "不许工具冒充回答"}) is False
