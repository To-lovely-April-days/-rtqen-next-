"""系统设置里换对话模型，goose 跟着换：先后次序、什么时候重起、老对话也换、密钥不进容器；回答长度上限不传。"""
from __future__ import annotations

import json
import threading
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import db as core_db
from app.goose import model as goose_model
from app.goose.docker_runner import DockerGooseSettings, model_router, set_model_client
from app.goose.model import ModelConfig, current_model
from app.goose.runner import LocalProcessRunner, get_runner, set_runner
from app.goose.settings import goose_settings
from tests.goose.harness import free_port, kinds, of_kind, parse_sse, read_jsonl, start_script, stop_process
from tests.goose.test_docker_runner import FakeDocker, make

A = ModelConfig("openai", "http://a.test/v1", "model-a", "key-a")
B = ModelConfig("openai", "http://b.test/v1", "model-b", "key-b")


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setattr(goose_settings, "goose_provider", "openai")
    monkeypatch.setattr(goose_settings, "openai_host", "http://env.test:8000")
    monkeypatch.setattr(goose_settings, "openai_api_key", "key-env")
    monkeypatch.setattr(goose_settings, "goose_model", "model-env")
    monkeypatch.setattr(goose_settings, "steward_mcp_url", "http://server:8080/mcp")


# ── 用哪个 ──

def test_environment_is_the_default_and_the_settings_page_wins(app, db, env, set_config):
    def now() -> ModelConfig:
        db.expire_all()
        return current_model(db)

    # 登记的默认值（127.0.0.1:8000、chat-default）不算填过
    assert now() == ModelConfig("openai", "http://env.test:8000/v1", "model-env", "key-env")
    set_config("model.chat.name", "other")
    assert now() == ModelConfig("openai", "http://env.test:8000/v1", "other", "key-env")
    set_config("model.chat.url", "https://api.deepseek.com/v1/")
    set_config("model.chat.api_key", "sk-ds")
    set_config("model.chat.provider", "deepseek")
    m = now()
    assert m == ModelConfig("openai", "https://api.deepseek.com/v1", "other", "sk-ds") and "sk-ds" not in repr(m)
    # 「内置演示」goose 没有：当没在页面上选过
    set_config("model.chat.provider", "stub")
    assert now() == ModelConfig("openai", "http://env.test:8000/v1", "model-env", "key-env")


@pytest.mark.parametrize("base,host,path", [
    ("http://m:8000/v1", "http://m:8000", None), ("https://m/api/v1", "https://m/api", None),
    ("https://m/api/v3", "https://m", "api/v3/chat/completions"), ("http://m:8000", "http://m:8000", "chat/completions"),
])
def test_address_for_goose(base, host, path):
    e = ModelConfig("openai", base, "x").endpoint_env()
    assert e.get("OPENAI_HOST") == host and e.get("OPENAI_BASE_PATH") == path and "OPENAI_API_KEY" not in e


# ── 每人一个容器 ──

@pytest.fixture()
def wanted(monkeypatch):
    """现在设置里的模型：改 ``box["m"]`` 就等于在页面上换了。"""
    box: dict = {"m": A}

    async def read():
        return box["m"]

    monkeypatch.setattr("app.goose.docker_runner.read_model", read)
    monkeypatch.setattr("app.goose.runner.read_model", read)
    return box


async def test_container_is_replaced_only_when_idle_and_never_sees_the_key(env, wanted):
    runner, docker, _ = make()
    a = await runner.ensure("u-1")
    assert await runner.ensure("u-1") is a and len(docker.created) == 1
    with a.using():
        wanted["m"] = B
        assert await runner.ensure("u-1") is a                       # 正在答：不动
    b = await runner.ensure("u-1")
    assert b is not a and docker.created[0].removed and not docker.created[1].removed
    e = docker.created[1].opts["environment"]
    assert e["GOOSE_MODEL"] == "model-b" and "GOOSE_MAX_TOKENS" not in e
    for c in docker.created:
        text = json.dumps(c.opts, default=str)
        assert not any(x in text for x in ("key-a", "key-b", "a.test", "b.test"))
    wanted["m"] = None                                                # 库一时问不到：起着的照用
    assert await runner.ensure("u-1") is b
    await runner.shutdown()


async def test_adopted_container_with_another_model_is_replaced(env, wanted):
    docker = FakeDocker()
    old, _, _ = make(docker)
    await old.ensure("u-1")
    same, _, _ = make(docker)                                         # 后端重启，设置没变：认回来接着用
    await same.ensure("u-1")
    assert len(docker.created) == 1
    wanted["m"] = B
    new, _, _ = make(docker)
    await new.ensure("u-1")
    assert len(docker.created) == 2 and docker.created[0].removed
    await new.shutdown()


async def test_adopted_container_that_still_has_an_answer_cap_is_replaced(env, wanted):
    """上一版会把「回答长度上限」给容器：后端换了新版，认回来的这种容器要换掉。"""
    docker = FakeDocker()
    old, _, _ = make(docker)
    await old.ensure("u-1")
    docker.created[0].attrs["Config"]["Env"].append("GOOSE_MAX_TOKENS=1024")
    new, _, _ = make(docker)
    await new.ensure("u-1")
    assert len(docker.created) == 2 and docker.created[0].removed
    await new.shutdown()


def test_proxy_keeps_a_running_answer_on_its_own_model(env, wanted):
    import asyncio

    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    runner, docker, _ = make(conf=DockerGooseSettings(_env_file=None))
    asyncio.run(runner.ensure("u-1"))
    token = docker.created[0].opts["environment"]["OPENAI_API_KEY"]
    set_runner(runner)
    set_model_client(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    app = FastAPI()
    app.include_router(model_router)

    def post() -> tuple[str, str]:
        r = TestClient(app).post("/internal/model/v1/chat/completions", json={}, headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        return str(seen[-1].url), seen[-1].headers["authorization"]

    try:
        assert post() == ("http://a.test/v1/chat/completions", "Bearer key-a")
        wanted["m"] = B
        assert post() == ("http://a.test/v1/chat/completions", "Bearer key-a")    # 容器里报的还是 model-a，不能转去 B
        runner.get("u-1").model = None                                             # 认回来的容器：用现在的
        assert post() == ("http://b.test/v1/chat/completions", "Bearer key-b")
    finally:
        set_model_client(None)
        set_runner(None)


# ── 真 goose、两个假模型 ──

@pytest.fixture()
def second_model(fake_services, tmp_path):
    log_dir = tmp_path / "logs2"
    log_dir.mkdir()
    port = free_port()
    proc = start_script("fake_model.py", port, log_dir)
    yield port, log_dir / "requests.jsonl"
    stop_process(proc)


def _answered(events) -> bool:
    return kinds(events)[-1] == "done" and "error" not in kinds(events)


@pytest.mark.goose
def test_changing_the_model_on_the_settings_page_reaches_goose(live, make_user, fake_services, second_model, db, monkeypatch):
    from tests.conftest import ADMIN_PASSWORD, ADMIN_USERNAME

    port, log2 = second_model
    log1 = fake_services.log_dir / "requests.jsonl"
    user = make_user(permissions=["qa.internal"])
    c, admin = live.login(user.username), live.login(ADMIN_USERNAME, ADMIN_PASSWORD)
    first = live.ask(c, "你好")
    sid = first[0][1]["sessionId"]
    assert _answered(first)
    r1 = read_jsonl(log1)[-1]
    assert r1["body"]["model"] == "fake-model" and r1["authorization"] == "Bearer test-key" and "max_tokens" not in r1["body"]

    # 正在答的时候换：这一问照旧答，不断
    got: dict = {}

    def slow() -> None:
        with c.stream("POST", "/api/chat/completions", json={"question": "慢慢说"}) as r:
            buf = ""
            for chunk in r.iter_text():
                buf += chunk
                got["events"] = parse_sse(buf)

    t = threading.Thread(target=slow)
    t.start()
    deadline = time.monotonic() + 15
    while not of_kind(got.get("events") or [], "delta") and time.monotonic() < deadline:
        time.sleep(0.05)
    inst = get_runner().get(user.id)
    assert admin.put("/api/config", json={"values": {
        "model.chat.provider": "qwen-local", "model.chat.url": f"http://127.0.0.1:{port}/v1",
        "model.chat.name": "model-two", "model.chat.api_key": "key-two", "model.chat.max_tokens": "321"}}).status_code == 204
    n = len(of_kind(got["events"], "delta"))
    assert _answered(live.ask(c, "你好"))                              # 这时候另问一句：还用原来那一份
    assert get_runner().get(user.id) is inst and read_jsonl(log2) == []
    time.sleep(0.5)
    assert len(of_kind(got["events"], "delta")) > n                    # 前一问还在一点点往外说
    c.post("/api/chat/stop", json={"sessionId": got["events"][0][1]["sessionId"]})
    t.join(20)
    assert not t.is_alive() and _answered(got["events"])

    # 答完了：老对话、新对话都换到新的模型、密钥。填了的「回答长度上限」不拿来限助手的回答（老系统也不限）
    for session in (sid, None):
        before = len(read_jsonl(log1))
        assert _answered(live.ask(c, "你好", session))
        last = read_jsonl(log2)[-1]
        assert (last["body"]["model"], last["authorization"]) == ("model-two", "Bearer key-two")
        assert not {"max_tokens", "max_completion_tokens"} & set(last["body"])
        assert len(read_jsonl(log1)) == before
    assert get_runner().get(user.id) is not inst and inst.process.returncode is not None

    # 只改回答长度：和 goose 没关系，不重起
    now = get_runner().get(user.id)
    assert admin.put("/api/config", json={"values": {"model.chat.max_tokens": "654"}}).status_code == 204
    assert _answered(live.ask(c, "你好", sid)) and get_runner().get(user.id) is now
    assert "你好" in json.dumps(read_jsonl(log2)[-1]["body"]["messages"][:-1], ensure_ascii=False)      # 前面聊的还在


@pytest.mark.goose
def test_tool_time_limit_holds_after_the_session_is_reopened(live, make_user, fake_services, monkeypatch):
    """用很短的上限看它管不管用：新开的会话、goose 重起后重开的会话，都按我们给的秒数，不是 goose 自己的 300 秒。"""
    monkeypatch.setattr(goose_settings, "goose_mode", "auto")
    monkeypatch.setattr(goose_settings, "goose_tool_timeout", 1)
    (fake_services.log_dir / "slow.txt").write_text("3")
    user = make_user(permissions=["qa.internal"])
    c = live.login(user.username)

    def tool_step(session: str | None = None) -> tuple[str, dict]:
        events = live.ask(c, "请查资料：高压釜密封", session)
        return events[0][1]["sessionId"], [p for p in of_kind(events, "step") if p["tool"] == "kb_search"][-1]

    sid, step = tool_step()
    assert step["status"] != "done"
    get_runner().get(user.id).opened.clear()                          # 像是 goose 重起过：下一问走 session/load
    assert tool_step(sid)[1]["status"] != "done"
    monkeypatch.setattr(goose_settings, "goose_tool_timeout", 60)
    get_runner().get(user.id).opened.clear()
    assert tool_step(sid)[1]["status"] == "done"


async def test_local_goose_is_started_with_the_settings(env, wanted, tmp_path):
    e = LocalProcessRunner(root=tmp_path).build_env(tmp_path, "s", B)
    assert (e["OPENAI_HOST"], e["OPENAI_API_KEY"], e["GOOSE_MODEL"]) == ("http://b.test", "key-b", "model-b")
    assert "GOOSE_MAX_TOKENS" not in e


async def test_unreadable_settings_do_not_stop_goose(monkeypatch):
    def boom():
        raise RuntimeError("库连不上")

    monkeypatch.setattr(core_db, "session_scope", boom)
    assert await goose_model.read_model() is None
