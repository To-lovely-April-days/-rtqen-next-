"""一轮回答的后台任务：连接断了、确认卡过时、又来新的一问、应用退出。"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.core.deps import build_current_user
from app.goose.settings import goose_settings
from app.modules.chat import service
from app.modules.chat.models import QaMessage
from app.modules.chat.router import _listen
from app.modules.chat.turns import MSG_ASK_EXPIRED, manager


@pytest.fixture()
def me(fake_goose, make_user, db):
    user = make_user(permissions=["qa.internal"])
    return build_current_user(db, user.id, check_session=False)


def rows(db, session_id):
    db.expire_all()
    return list(db.scalars(select(QaMessage).where(QaMessage.session_id == session_id).order_by(QaMessage.at)).all())


async def begin(me, question, session_id=None):
    session = await service.in_thread(service.open_session, me, session_id, question)
    return await manager.begin(me, session, question, {"question": question})


async def until(cond, timeout=5.0):
    for _ in range(int(timeout / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("等太久了")


async def test_client_disconnect_cancels_goose_and_saves_the_half_answer(me, fake_goose, db):
    run = await begin(me, "慢慢说")
    stream = _listen(run, run.segment)
    seen = []
    async for frame in stream:
        seen.append(frame)
        if frame.startswith("event: delta"):
            break
    await stream.aclose()                       # 网页那头断开了（点了停止、网络断了）
    await asyncio.wait_for(run.task, 5)
    assert fake_goose.acp.cancels == ["g-1"]
    (m,) = rows(db, run.session_id)
    assert (m.question, m.answer) == ("慢慢说", "第 1 句。")
    assert m.payload["interrupted"] is True and m.payload["steps"][0]["more"] == "想第 1 点。"
    assert manager.run_of(run.session_id) is None


async def test_second_listener_keeps_the_turn_alive(me, fake_goose):
    run = await begin(me, "慢慢说")
    a, b = _listen(run, run.segment), _listen(run, run.segment)
    assert (await a.__anext__()).startswith("event: meta")
    assert (await b.__anext__()).startswith("event: meta")      # 后来才听的，前面发过的也补上
    await a.aclose()
    await asyncio.sleep(0.05)
    assert fake_goose.acp.cancels == [] and run.active           # 还有人在听，不停
    await run.stop()
    frames = [f async for f in b]
    assert frames[-1].startswith("event: done")                  # 喊停也算正常结束


async def test_new_question_on_busy_session_stops_the_old_turn_first(me, fake_goose, db):
    first = await begin(me, "慢慢说")
    await until(lambda: first.state == "running" and first.translator.answer)
    second = await begin(me, "你好", first.session_id)
    assert not first.active and fake_goose.acp.cancels == ["g-1"]
    await asyncio.wait_for(second.task, 5)
    got = rows(db, first.session_id)
    assert [(m.question, m.payload.get("interrupted", False), m.payload["prompt"]) for m in got] == [
        ("慢慢说", True, 0), ("你好", False, 1)]
    assert len(fake_goose.acp.new_sessions) == 1          # 接着用上一轮建的 goose 会话，不另建


async def test_unanswered_ask_expires(me, fake_goose, db, monkeypatch):
    monkeypatch.setattr(goose_settings, "chat_ask_minutes", 0.002)
    run = await begin(me, "请查资料：高压釜密封")
    await until(lambda: run.state == "asking")
    await asyncio.wait_for(run.task, 5)
    assert fake_goose.acp.permission_answers == [None] and fake_goose.acp.cancels == ["g-1"]
    (m,) = rows(db, run.session_id)
    assert m.payload["answered"] == MSG_ASK_EXPIRED and "ask" in m.payload


async def test_waiting_for_the_user_does_not_hold_a_running_slot(me, fake_goose, make_user, db, monkeypatch):
    monkeypatch.setattr(goose_settings, "chat_max_running", 1)
    manager._sem = None
    asking = await begin(me, "请查资料：高压釜密封")
    await until(lambda: asking.state == "asking")
    other = build_current_user(db, make_user(permissions=["qa.internal"]).id, check_session=False)
    hello = await begin(other, "你好")
    await asyncio.wait_for(hello.task, 5)                        # 没被等确认的那一轮卡住
    seg = await asking.answer("allow_once", "允许这一次")
    await asyncio.wait_for(asking.task, 5)
    assert seg.events[-1].kind == "done"
    manager._sem = None


async def test_shutdown_stops_running_turns_and_goose(me, fake_goose, db):
    run = await begin(me, "慢慢说")
    await until(lambda: run.state == "running" and run.translator.answer)
    await manager.shutdown()
    assert not run.active and fake_goose.shut
    assert rows(db, run.session_id)[0].payload["interrupted"] is True


async def test_stopped_turn_does_not_count_as_a_finished_answer(me, fake_goose, db):
    seen = []
    listener = lambda db_, me_, message, info: seen.append(message.question)  # noqa: E731
    service.register_answer_listener(listener)
    try:
        session = await service.in_thread(service.open_session, me, None, "慢慢说")
        run = await manager.begin(me, session, "慢慢说", {})
        q = run.segment.listen()
        while True:
            out = await asyncio.wait_for(q.get(), 5)
            if getattr(out, "kind", None) == "delta":
                break
        await run.stop()
        db.expire_all()
        row = db.scalars(select(QaMessage).where(QaMessage.session_id == session["id"])).one()
        assert row.payload["interrupted"] is True and row.no_result_hints is None
        assert seen == []
    finally:
        service._answer_listeners.remove(listener)
