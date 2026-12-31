"""每人一份 goose 的管理。标了 goose 的要本机有 goose 才跑。"""
from __future__ import annotations

import asyncio
import os
import signal

import httpx
import pytest

from app.goose.acp import AcpClient, AcpClosed, AcpError, MessageChunk, PromptDone, ThoughtChunk
from app.goose.runner import DockerRunner, GooseUnavailable, LocalProcessRunner, block_model_catalog, get_runner, set_runner
from app.goose.settings import goose_settings, resolve_goose_bin


def test_env_for_goose_has_the_model_but_none_of_our_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("JWT_SIGNING_KEY", "x" * 40)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/x")
    monkeypatch.setattr(goose_settings, "openai_host", "http://model.internal:8000")
    monkeypatch.setattr(goose_settings, "openai_api_key", "sk-company")
    monkeypatch.setattr(goose_settings, "goose_model", "company-model")
    monkeypatch.setattr(goose_settings, "goose_context_limit", 1_000_000)
    monkeypatch.setattr(goose_settings, "goose_mode", "auto")
    monkeypatch.setenv("TZ", "UTC")                                        # 容器里常是 UTC：goose 那份照样是北京时间
    env = LocalProcessRunner(root=tmp_path).build_env(tmp_path / "u" / "root", "s3cret")
    assert env["GOOSE_PROVIDER"] == "openai" and env["OPENAI_HOST"] == "http://model.internal:8000"
    assert env["OPENAI_API_KEY"] == "sk-company" and env["GOOSE_MODEL"] == "company-model"
    assert env["GOOSE_CONTEXT_LIMIT"] == "1000000" and env["GOOSE_MODE"] == "auto"
    assert env["GOOSE_DISABLE_KEYRING"] == "1" and env["GOOSE_PATH_ROOT"] == str(tmp_path / "u" / "root")
    assert env["GOOSE_SERVER__SECRET_KEY"] == "s3cret" and env["TZ"] == "CST-8"
    assert "JWT_SIGNING_KEY" not in env and "DATABASE_URL" not in env      # 后端自己的密钥不能让模型跑命令时读到


async def test_clear_errors_when_goose_cannot_start(tmp_path, monkeypatch):
    monkeypatch.setattr(goose_settings, "openai_host", "http://127.0.0.1:1")
    with pytest.raises(GooseUnavailable, match="没有装 goose"):
        await LocalProcessRunner(root=tmp_path, goose_bin=str(tmp_path / "no-such-goose")).ensure("u1")
    monkeypatch.setattr(goose_settings, "openai_host", "")
    fake_bin = tmp_path / "goose"
    fake_bin.write_text("#!/bin/sh\nexit 3\n")
    fake_bin.chmod(0o755)
    with pytest.raises(GooseUnavailable, match="OPENAI_HOST"):
        await LocalProcessRunner(root=tmp_path, goose_bin=str(fake_bin)).ensure("u1")
    monkeypatch.setattr(goose_settings, "openai_host", "http://127.0.0.1:1")
    with pytest.raises(GooseUnavailable, match="没能起来"):
        await LocalProcessRunner(root=tmp_path, goose_bin=str(fake_bin), start_timeout=3).ensure("u1")


def test_model_catalog_cannot_be_stored(tmp_path):
    """goose 换模型清单时会把自己锁死，所以清单要存不下。以前下过的也清掉，别的数据不动。"""
    at = tmp_path / "data" / "model_catalog"
    block_model_catalog(tmp_path)
    assert at.is_file()
    at.unlink()
    at.mkdir()
    (at / "models_dev_api.json").write_text("{}")
    (tmp_path / "data" / "sessions").mkdir()
    block_model_catalog(tmp_path)
    block_model_catalog(tmp_path)
    assert at.is_file() and (tmp_path / "data" / "sessions").is_dir()


def test_runner_choice_follows_settings(monkeypatch):
    set_runner(None)
    monkeypatch.setattr(goose_settings, "goose_runner", "docker")
    assert isinstance(get_runner(), DockerRunner)
    set_runner(None)
    monkeypatch.setattr(goose_settings, "goose_runner", "local")
    assert isinstance(get_runner(), LocalProcessRunner)
    set_runner(None)


def test_npm_wrapper_resolves_to_the_native_binary():
    found = resolve_goose_bin("")
    if found is None:
        pytest.skip("本机没有 goose")
    assert not found.endswith(".mjs") and os.access(found, os.X_OK)


@pytest.mark.goose
async def test_one_goose_per_user_isolated_and_cleaned_up(fake_services):
    runner = LocalProcessRunner(root=fake_services.root)
    try:
        a = await runner.ensure("user-a")
        b = await runner.ensure("user-b")
        assert await runner.ensure("user-a") is a                            # 同一个人只起一份
        assert a.ws_url != b.ws_url and a.root_dir != b.root_dir and a.work_dir != b.work_dir
        assert a.root_dir.is_dir() and a.work_dir.is_dir() and a.root_dir.parent.name == "user-a"
        async with httpx.AsyncClient(trust_env=False) as http:
            assert (await http.get(a.http_url + "/status")).status_code == 200
        # 密钥各是各的：拿 a 的密钥连 b 会被拒
        wrong = b.ws_url.split("?")[0] + "?" + a.ws_url.split("?")[1]
        with pytest.raises(AcpClosed, match="拒绝"):
            await AcpClient(wrong).connect()

        # 各自的会话互相看不到
        acp_a, acp_b = await a.acp(), await b.acp()
        assert acp_a.agent_info["name"] == "goose"
        sess = await acp_a.new_session(str(a.session_dir("s1")), enabled_extensions=[])
        with pytest.raises(AcpError) as e:
            await acp_b.load_session(sess.session_id, str(b.session_dir("s1")))
        assert e.value.not_found

        # 正在用的不算闲置；没人用、过了时间才关
        runner.idle_seconds = 0
        with a.using():
            assert await runner.reap_idle() == ["user-b"]
        assert b.process.returncode is not None and runner.get("user-b") is None and a.alive
        assert await runner.reap_idle() == ["user-a"]
        assert a.process.returncode is not None

        # 自己退了的（崩了、被人关了）：下次用时重新起一份
        runner.idle_seconds = 3600
        c = await runner.ensure("user-a")
        os.kill(c.process.pid, signal.SIGKILL)
        await c.process.wait()
        d = await runner.ensure("user-a")
        assert d is not c and d.alive and d.root_dir == c.root_dir         # 数据目录还是他那一个
        pid = d.process.pid
    finally:
        await runner.shutdown()
    assert d.process.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)                                                      # 应用退出：都关干净了


@pytest.mark.goose
async def test_acp_prompt_cancel_and_reload_against_real_goose(fake_services):
    runner = LocalProcessRunner(root=fake_services.root)
    try:
        inst = await runner.ensure("u1")
        acp = await inst.acp()
        cwd = str(inst.session_dir("s"))
        sess = await acp.new_session(cwd, enabled_extensions=[])
        assert sess.session_id

        events = [ev async for ev in acp.prompt(sess.session_id, "你好")]
        assert isinstance(events[-1], PromptDone) and events[-1].stop_reason == "end_turn"
        assert events[-1].usage.get("outputTokens") == 30
        assert "".join(e.text for e in events if isinstance(e, MessageChunk)) == "你好，我是假模型。"
        assert any(isinstance(e, ThoughtChunk) for e in events)
        assert not acp.busy(sess.session_id)

        # 中途喊停：马上以 cancelled 结束
        seen, told = [], False
        async for ev in acp.prompt(sess.session_id, "慢慢说"):
            seen.append(ev)
            if isinstance(ev, ThoughtChunk) and not told:
                told = True
                await acp.cancel(sess.session_id)
        assert isinstance(seen[-1], PromptDone) and seen[-1].stop_reason == "cancelled"
        assert len([e for e in seen if isinstance(e, MessageChunk)]) < 50      # 没有把 199 句都说完

        # 同一个会话不能同时问两句
        first = acp.prompt(sess.session_id, "慢慢说")
        await first.__anext__()
        with pytest.raises(AcpError, match="正在忙"):
            await acp.prompt(sess.session_id, "你好").__anext__()
        await acp.cancel(sess.session_id)
        async for _ in first:
            pass

        # 重开：历史从头发一遍
        replay = await acp.load_session(sess.session_id, cwd)
        texts = [e.text for e in replay if isinstance(e, MessageChunk)]
        assert texts[0] == "你好，我是假模型。"
        with pytest.raises(AcpError) as e:
            await acp.load_session("20000101_999", cwd)
        assert e.value.not_found

        # goose 没了：正在等的请求报「连接断了」，不是干等
        stream = acp.prompt(sess.session_id, "慢慢说")
        await stream.__anext__()
        inst.process.kill()

        async def drain() -> None:
            async for _ in stream:
                pass

        with pytest.raises(AcpClosed):
            await asyncio.wait_for(drain(), 10)
        assert not acp.connected
    finally:
        await runner.shutdown()


@pytest.mark.goose
async def test_hidden_session_is_marked_hidden_inside_goose_and_still_answers(fake_services):
    """后台问模型用的临时会话：``_meta.hidden`` 真 goose 认（记成 hidden，不进它的会话清单），问答照常。"""
    import sqlite3

    runner = LocalProcessRunner(root=fake_services.root)
    try:
        inst = await runner.ensure("u1")
        acp = await inst.acp()
        cwd = str(inst.session_dir("_background"))
        shown = await acp.new_session(cwd, enabled_extensions=[])
        hidden = await acp.new_session(cwd, enabled_extensions=[], hidden=True)
        for s in (shown, hidden):
            events = [ev async for ev in acp.prompt(s.session_id, "你好")]
            assert "".join(e.text for e in events if isinstance(e, MessageChunk)) == "你好，我是假模型。"
        listed = {s["sessionId"] for s in (await acp.request("session/list", {}))["sessions"]}
        assert shown.session_id in listed and hidden.session_id not in listed
        (db_file,) = inst.root_dir.glob("**/sessions.db")
        with sqlite3.connect(db_file) as conn:
            kinds = dict(conn.execute("select id, session_type from sessions").fetchall())
        assert kinds[hidden.session_id] == "hidden" and kinds[shown.session_id] != "hidden"
    finally:
        await runner.shutdown()
