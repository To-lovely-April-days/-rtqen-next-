"""电脑助手的桥、主循环、记性（翻自老系统 PcAgentTests.cs）：分清「联系不上」和「做得慢」、卡住了才停、同意以后重新看屏幕再做。"""
from __future__ import annotations

import asyncio
import threading
import uuid

import pytest

from app.modules.pc import rules
from app.modules.pc.bridge import PcBridge, Reply
from app.modules.pc.memory import PcMemory
from app.tools.services import ModelDown, VisionDown
from tests.pc.conftest import DONE, USER, FakePage, ScriptedVision, clicks, make_agent, run_agent, step


# ── 桥 ──

async def test_not_even_seen_means_out_of_touch():
    got = await PcBridge().open(USER, "a").wait(0.05, 30)
    assert got.reply is None and not got.seen


async def test_seen_without_a_result_means_slow():
    b = PcBridge()
    slot = b.open(USER, "a")
    assert b.mark_seen(USER, "a")
    got = await slot.wait(30, 0.05)
    assert got.reply is None and got.seen


async def test_answer_after_seen_from_another_thread():
    b = PcBridge()
    slot = b.open(USER, "a")
    waiting = asyncio.create_task(slot.wait(0.05, 30))
    b.mark_seen(USER, "a")
    await asyncio.sleep(0.12)                          # 过了「收到了」的期限，但已经收到，接着等结果
    said: list[bool] = []
    t = threading.Thread(target=lambda: said.extend(b.answer(USER, "a", Reply(True)) for _ in range(2)))
    t.start()
    assert (await waiting).reply.ok
    t.join()
    assert said == [True, False]                       # 号已经用掉
    assert not b.answer(USER, "a", Reply(True)) and not b._waiting


async def test_result_without_seen_counts_too():
    b = PcBridge()
    slot = b.open(USER, "a")
    b.answer(USER, "a", Reply(True, text="好"))
    assert (await slot.wait(30, 30)).reply.text == "好"


async def test_other_peoples_answers_are_ignored():
    b = PcBridge()
    slot = b.open(USER, "a")
    assert not b.mark_seen(uuid.uuid4(), "a") and not b.answer(uuid.uuid4(), "a", Reply(True))
    assert not (await slot.wait(0.05, 0.05)).seen


async def test_old_pages_get_a_single_wait():
    b = PcBridge()
    slot = b.open(USER, "a")
    asyncio.get_running_loop().call_later(0.1, b.answer, USER, "a", Reply(True))
    assert (await slot.wait(None, 30)).reply.ok


# ── 主循环 ──

def typing(text: str, enter: bool = False) -> str:
    return step("写代码", "type", text=text, enter=enter)


async def test_long_text_is_typed_in_pieces_and_enter_comes_last():
    code = "\n".join(f"    print('第 {i} 行，这一行故意写得长一点，好让整段超过一次能打的字数')" for i in range(1, 41))
    page = FakePage()
    end = await run_agent(page, [typing(code, enter=True), DONE])
    assert end["ok"] and len(page.typed) > 3
    assert all(len(t) <= rules.TYPE_CHUNK for t, _ in page.typed) and "".join(t for t, _ in page.typed) == code
    assert [e for _, e in page.typed] == [False] * (len(page.typed) - 1) + [True]
    assert page.audit["why"] == "done" and page.audit["ok"] is True


async def test_slow_is_called_slow():
    page = FakePage(silent_from=2)                     # 第 2 段起收到了但不回结果
    end = await run_agent(page, [typing("a" * 500), DONE], wait=0.1)
    assert not end["ok"] and "还没做完" in end["text"] and "联系不上" not in end["text"]
    assert page.audit["why"] == "act_slow" and page.states[-1] == (1, "failed")


async def test_silence_is_called_out_of_touch():
    page = FakePage(dead_from=1)
    end = await run_agent(page, [typing("你好"), DONE], wait=0.1)
    assert not end["ok"] and "联系不上" in end["text"] and page.audit["why"] == "gone"


async def test_a_failed_screenshot_is_taken_again():
    page = FakePage(shot_failures=2)
    assert (await run_agent(page, [DONE]))["ok"] and page.shots == 3


async def test_screenshots_that_never_work_stop_with_the_reason():
    page = FakePage(shot_failures=99)
    end = await run_agent(page, [DONE])
    assert not end["ok"] and "截不到这台电脑的屏幕：系统不让截" in end["text"] and page.shots == rules.SHOT_TRIES


async def test_a_failed_step_is_told_to_the_model():
    vision = ScriptedVision([typing("你好"), DONE])
    assert (await run_agent(FakePage(fail_when=lambda n: n == 1), vision))["ok"]
    assert "没做成：窗口不让输入" in vision.prompts[1]


async def test_old_pages_without_acks_still_work():
    assert (await run_agent(FakePage(acks=False), [typing("你好"), DONE]))["ok"]


async def test_unreadable_replies_are_retried_once():
    vision = ScriptedVision(["我觉得应该点保存", DONE])
    assert (await run_agent(FakePage(), vision))["ok"] and "回话格式不对" in vision.prompts[1]
    cut = ScriptedVision(['{"action":"type","text":"abc', DONE])
    assert (await run_agent(FakePage(), cut))["ok"] and "截断了" in cut.prompts[1]
    page = FakePage()
    end = await run_agent(page, ["不会", "还是不会", DONE])
    assert not end["ok"] and "读不懂" in end["text"] and page.audit["why"] == "bad_reply"


@pytest.mark.parametrize("error,why,words", [(VisionDown("HTTP 400"), "no_vision", "模型现在看不了图"),
                                             (ModelDown("超时"), "model_down", "模型服务现在连不上")])
async def test_model_trouble_ends_with_a_plain_sentence(error, why, words):
    async def ask(*_):
        raise error

    page = FakePage()
    end = await run_agent(page, ask)
    assert not end["ok"] and words in end["text"] and page.audit["why"] == why


async def test_a_question_to_the_user_goes_into_the_next_prompt():
    vision = ScriptedVision([step("问存到哪", "ask", text="要存到哪个文件夹？"), DONE])
    page = FakePage()
    assert (await run_agent(page, vision)) == {"ok": True, "text": "写好了", "steps": 1}
    assert "问用户：要存到哪个文件夹？ → 用户回答：D 盘" in vision.prompts[1]


async def test_passwords_are_never_typed():
    page = FakePage()
    vision = ScriptedVision([step("填登录密码", "type", text="abc"), DONE])
    assert (await run_agent(page, vision))["ok"]
    assert page.acts == 0 and (1, "skipped") in page.states and "不替用户填" in vision.prompts[1]


# ── 什么时候停：没做完就接着做，卡住了才停，步数只是兜底 ──

async def test_goes_on_past_thirty_steps():
    end = await run_agent(FakePage(), [*clicks(80), DONE])
    assert end["ok"] and end["steps"] == 80 and rules.DEFAULT_MAX_STEPS == 200


async def test_five_failures_in_a_row_stop_it():
    page = FakePage(fail_when=lambda n: True)
    end = await run_agent(page, [*clicks(80), DONE])
    assert not end["ok"] and "连着 5 步都没做成" in end["text"] and page.acts == 5 and page.audit["why"] == "stalled"


async def test_one_success_restarts_the_count():
    end = await run_agent(FakePage(fail_when=lambda n: n % 5 != 0), [*clicks(20), DONE])
    assert end["ok"] and end["steps"] == 4


async def test_the_same_step_three_times_stops_it():
    same = step("点「保存」按钮", "click", x=500, y=500)
    end = await run_agent(FakePage(), [same] * 4 + [DONE])
    assert not end["ok"] and "连着做了 3 次" in end["text"]


async def test_step_limit_is_the_backstop():
    page = FakePage()
    end = await run_agent(page, clicks(80), max_steps=12)
    assert not end["ok"] and "已经连着做了 12 步还没做完" in end["text"] and page.audit["why"] == "max_steps"


async def test_back_and_forth_is_nudged_then_stopped():
    pair = [step("点「确定」打开 HTML 文件", "click", x=400, y=600), step("点「确定」关闭报错", "click", x=520, y=540)]
    page, vision = FakePage(), ScriptedVision(pair * 10)
    end = await run_agent(page, vision)
    assert not end["ok"] and "来回做了 4 遍都没有进展" in end["text"] and "点「确定」打开 HTML 文件" in end["text"]
    assert page.acts == 7 and page.audit["why"] == "back_forth"          # 第 8 步没有再做
    assert "来回重复" not in vision.prompts[3]                            # 来回两遍之前不提醒
    assert "这两步在来回重复" in vision.prompts[4]


# ── 同意以后：重新看一眼屏幕再做，不再问第二遍 ──

SEND = step("点「发送」按钮", "click", x=800, y=900)
DELETE = step("点「删除」", "click", x=300, y=300)


async def test_after_yes_it_looks_again_and_does_not_ask_twice():
    page, vision = FakePage(), ScriptedVision([SEND, SEND, DONE])
    assert (await run_agent(page, vision))["ok"]
    assert page.confirms == ["点「发送」按钮"] and page.acts == 1 and page.shots == 3
    assert "用户同意了，但还没有做" in vision.prompts[1] and "先点一下要操作的地方" in vision.prompts[1]


async def test_yes_covers_the_same_thing_in_other_words():
    page = FakePage()
    end = await run_agent(page, [step("按回车发送消息", "key", keys="enter"),             # 问 → 同意 → 不做，重新看屏幕
                                 step("点一下聊天输入框", "click", x=500, y=800),          # 先把焦点点回去
                                 step("点「发送」按钮", "click", x=900, y=850), DONE])     # 还是发送：不再问
    assert end["ok"] and len(page.confirms) == 1 and page.acts == 2


async def test_yes_to_sending_is_not_yes_to_deleting():
    page = FakePage()
    assert (await run_agent(page, [SEND, DELETE, DELETE, DONE]))["ok"]
    assert page.confirms == ["点「发送」按钮", "点「删除」"]


async def test_yes_expires_after_a_few_steps():
    page = FakePage()
    assert (await run_agent(page, [SEND, *clicks(rules.APPROVAL_STEPS), SEND, SEND, DONE]))["ok"]
    assert len(page.confirms) == 2


async def test_no_means_no():
    page = FakePage(agree=False)
    assert (await run_agent(page, [SEND, DONE]))["ok"] and page.acts == 0


# ── 记性 ──

async def test_the_next_sentence_knows_what_happened_before():
    memory = PcMemory()
    first = ScriptedVision([*clicks(3), '{"action":"done","text":"写好了，存在 D:\\\\MaxChemic\\\\a.html"}'])
    assert (await run_agent(FakePage(), first, memory=memory, task="在 VS Code 里写一个 HTML"))["ok"]
    assert "用户现在说：" not in first.prompts[0] and "用户要做的事：在 VS Code 里写一个 HTML" in first.prompts[0]

    second = ScriptedVision([DONE])
    await run_agent(FakePage(), second, memory=memory, task="继续")
    for s in ("之前做过的事（同一个用户刚才让你做的", "用户说：在 VS Code 里写一个 HTML", "点第 3 处",
              "结果：写好了，存在 D:\\MaxChemic\\a.html", "用户现在说：继续"):
        assert s in second.prompts[0]

    third = ScriptedVision([DONE])
    await run_agent(FakePage(), third, memory=memory, task="就行")
    assert third.prompts[0].index("【1】用户说：在 VS Code 里写一个 HTML") < third.prompts[0].index("【2】用户说：继续")


async def test_what_the_user_interrupted_is_remembered():
    memory = PcMemory()
    await run_agent(FakePage(move_at=3), clicks(10), memory=memory, task="把文件发给郭鹏飞")
    nxt = ScriptedVision([DONE])
    await run_agent(FakePage(), nxt, memory=memory, task="文件夹少了一层")
    for s in ("用户说：把文件发给郭鹏飞", "结果：你动了鼠标，我先停下了", "点第 2 处"):
        assert s in nxt.prompts[0]


async def test_a_cancelled_run_is_remembered_and_audited():
    memory, page = PcMemory(), FakePage(silent_from=2)
    job = asyncio.create_task(make_agent(page, ScriptedVision(clicks(5)), memory=memory, wait=30).run("发个文件", True, page.emit))
    while page.acts < 2:
        await asyncio.sleep(0.005)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert page.end is None and page.audit["why"] == "cut" and page.audit["ok"] is False and page.audit["done"] == 1
    assert memory.recall(USER)[0].outcome == "没做完就停了（用户点了停下，或者连接断了）"
    assert not page.bridge._waiting


def test_memory_is_personal_short_and_expires():
    now = 1000.0
    memory = PcMemory(now=lambda: now)
    for i in range(1, 7):
        memory.remember(USER, rules.Past(f"第 {i} 件", (), "做完了", 0))
    assert [p.task for p in memory.recall(USER)] == ["第 3 件", "第 4 件", "第 5 件", "第 6 件"]
    assert memory.recall(uuid.uuid4()) == []
    now += 1.5 * 3600
    memory.remember(USER, rules.Past("后来的一件", (), "做完了", 0))
    now += 3600
    assert [p.task for p in memory.recall(USER)] == ["后来的一件"]
    now += 3 * 3600
    assert memory.recall(USER) == [] and not memory._runs
