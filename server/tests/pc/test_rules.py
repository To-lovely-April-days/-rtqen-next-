"""电脑助手的纯逻辑（翻自老系统 PcRulesTests.cs 和 PcHandoffTests.cs 里的两个）：
模型的回话读成一步、哪些要先问、哪些不替用户做、按键的写法、要用的文件。"""
from __future__ import annotations

from dataclasses import replace

import pytest

from app.modules.pc import rules
from app.modules.pc.rules import Step


def test_reads_every_kind_of_action():
    click = rules.parse('{"say":"点「保存」按钮","action":"click","x":512,"y":88}')
    assert (click.kind, click.x, click.y) == ("click", 512, 88)

    typed = rules.parse('```json\n{"say":"填数量","action":"type","text":"12","enter":true}\n```')
    assert (typed.kind, typed.text, typed.enter) == ("type", "12", True)

    key = rules.parse('好的。{"say":"保存文件","action":"key","keys":"Ctrl + S"}')
    assert key.kind == "key" and rules.normalize_keys(key.keys) == ["ctrl", "s"]

    scroll = rules.parse('{"action":"scroll","direction":"up","amount":"4"}')
    assert (scroll.direction, scroll.amount, scroll.x) == ("up", 4, 500)       # 没写在哪里滚，就在屏幕中间

    # 要打的字原样留着：开头的缩进、结尾的换行都不能丢
    assert rules.parse('{"action":"type","text":"    return 1\\n"}').text == "    return 1\n"
    assert rules.parse('{"action":"done","text":"表存好了"}').kind == "done"
    double = rules.parse('{"action":"double_click","x":10.4,"y":"20"}')
    assert (double.kind, double.x, double.y) == ("double", 10, 20)


def test_thinking_is_dropped_and_numbers_are_typed_as_written():
    s = rules.parse('<think>点 {这里} 吧</think>{"action":"type","text":12.50}')
    assert s.text == "12.50" and s.say == "打字：12.50"
    assert rules.parse('{"action":"click","x":true,"y":5}') is None
    assert rules.parse('{"action":"click","x":NaN,"y":5}') is None


@pytest.mark.parametrize("reply", [
    "", None, "我觉得应该点保存",
    '{"action":"click"}',                                  # 点哪里没写
    '{"action":"click","x":1400,"y":88}',                  # 出了 0–1000
    '{"action":"type","text":""}',
    '{"action":"key","keys":"ctrl+alt+shift+win+s"}',
    '{"action":"key","keys":"s+ctrl"}',                    # 修饰键要在前面
    '{"action":"fly"}', '{"action":"ask"}', "{[]}",
])
def test_what_cannot_be_read_is_not_done(reply):
    assert rules.parse(reply) is None


@pytest.mark.parametrize("say,kind,keys,enter,expect", [
    ("点「发送」按钮", "click", "", False, True),
    ("点「删除」", "click", "", False, True),
    ("点「保存」按钮", "click", "", False, False),
    ("按回车发送消息", "key", "enter", False, True),
    ("删掉选中的文件", "key", "delete", False, True),
    ("关掉这个窗口", "key", "alt+f4", False, True),
    ("保存文件", "key", "ctrl+s", False, False),
    ("在聊天框里写要发送的话", "type", "", False, False),       # 只是打字，没按回车
    ("写好并发送", "type", "", True, True),
])
def test_serious_actions_are_asked_first(say, kind, keys, enter, expect):
    assert rules.needs_confirm(Step(kind, say, 500, 500, "你好" if kind == "type" else "", keys, "down", 3, enter)) is expect


def test_passwords_are_not_filled_in():
    assert rules.is_secret_typing(Step("type", "填登录密码", text="abc"))
    assert not rules.is_secret_typing(Step("type", "填客户名称", text="abc"))
    assert not rules.is_secret_typing(Step("click", "点密码框", 10, 10))


def test_nearly_the_same_point_counts_as_the_same_place():
    a = Step("click", "点保存", 512, 88)
    assert rules.signature(a) == rules.signature(replace(a, x=515, y=90, say="再点一次保存"))
    assert rules.signature(a) != rules.signature(replace(a, x=700))


def test_only_recent_steps_go_into_the_prompt():
    prompt = rules.step_prompt("把表存成 PDF", [f"第{i}步" for i in range(1, 31)], keep=16)
    assert "共 30 步，前面 14 步略" in prompt
    assert "14. 第14步" not in prompt and "15. 第15步" in prompt and "30. 第30步" in prompt
    assert "还没有做任何一步" in rules.step_prompt("x", [])


def test_long_text_is_cut_after_line_breaks_and_joins_back():
    code = "\n".join(f"line {i}: " + "x" * (i % 37) for i in range(1, 61))
    parts = rules.type_chunks(code, 200)
    assert len(parts) > 5 and "".join(parts) == code
    assert all(1 <= len(p) <= 200 for p in parts)
    assert all(p.endswith("\n") for p in parts[:-1])            # 每行都不到一百个字，所以每段都断在换行后
    assert rules.type_chunks("短的不切") == ["短的不切"]
    assert rules.type_chunks("") == []
    assert "".join(rules.type_chunks("a\r\nb")) == "a\nb"        # \r\n 统一成 \n
    faces = "😀" * 450
    assert "".join(rules.type_chunks(faces, 201)) == faces       # 没有换行的一长串：按个数切


@pytest.mark.parametrize("reply,cut", [
    ('{"say":"写代码","action":"type","text":"def main():\\n    print(', True),
    ('```json\n{"say":"写代码","action":"type","text":"abc', True),
    ('{"say":"点保存","action":"click","x":1,"y":2}', False),
    ('```json\n{"action":"wait"}\n```', False),
    ("我觉得应该点保存", False),
    ("", False),
])
def test_a_reply_cut_off_halfway_is_recognised(reply, cut):
    assert rules.looks_cut(reply) is cut


@pytest.mark.parametrize("signatures,expect", [
    ("aba", 0),              # 还不到两遍
    ("abab", 4), ("xyababa", 5), ("abababab", 8),
    ("abac", 0),             # 换了办法就不算
    ("aaaa", 0),             # 同一步连着做归另一条管
    ("abcabc", 0),           # 三步一轮的不算
])
def test_two_actions_going_back_and_forth(signatures, expect):
    assert rules.back_and_forth(list(signatures)) == expect


def test_past_keeps_the_last_steps_and_everything_the_user_answered():
    history = ["问用户：存到哪？ → 用户回答：D 盘\n的 MaxChemic 文件夹", *(f"第{i}步" for i in range(1, 21))]
    past = rules.summarize("  写一个 HTML  ", history, "你动了鼠标，我先停下了。")
    assert past.task == "写一个 HTML" and past.total == 21
    assert len(past.steps) == 9                                  # 用户回答的 1 条 + 最后 8 步
    assert past.steps[0] == "问用户：存到哪？ → 用户回答：D 盘 的 MaxChemic 文件夹"
    assert past.steps[1] == "第13步" and past.steps[-1] == "第20步"

    prompt = rules.step_prompt("文件夹少了一层", [], past=[past])
    for s in ("【1】用户说：写一个 HTML", "做了 21 步，其中：", "结果：你动了鼠标，我先停下了。", "用户现在说：文件夹少了一层"):
        assert s in prompt
    assert "用户要做的事：x" in rules.step_prompt("x", [], past=[])   # 前面没有事，说法照旧


def test_unfinished_work_is_reported_as_unfinished():
    steps = [f"第{i}步" for i in range(1, 41)]
    text = rules.handoff_outcome(False, "「点确定」连着做了 3 次都没有变化，我先停下。", steps)
    assert text.startswith("电脑上的操作没有做完：")
    assert "共 40 步，只列最后 30 步" in text and "第10步；" not in text and "第40步" in text and "不要说成做完了" in text
    assert "告诉用户做成了什么" in rules.handoff_outcome(True, "发好了", [])
    assert rules.handoff_task(" 打开记事本 ", []) == "打开记事本"


def test_the_server_workspace_is_not_the_users_computer():
    assert rules.workspace_files_in("请把工作区输出目录里刚生成的文件 out/醍醐在洱海旁边开跑车.html 复制到桌面，再用浏览器打开") == ["醍醐在洱海旁边开跑车.html"]
    assert rules.workspace_files_in("把out/a.html和 out\\报价单.xlsx 发给他，out/a.html 再打开看一眼") == ["a.html", "报价单.xlsx"]
    assert rules.workspace_files_in("把桌面上的 报价单.xlsx 通过微信发给郭鹏飞") == []       # 用户自己电脑上的文件不算
    assert rules.workspace_files_in("打开 layout/index.html") == []                          # 别的文件夹名字里带 out 不算
    assert rules.bare_file_name(" out/醍醐.html ") == "醍醐.html"
    assert rules.bare_file_name("《报价单.xlsx》") == "报价单.xlsx"
    assert rules.bare_file_name("out\\a.html") == "a.html"
    task = rules.handoff_task("把 out/醍醐.html 用浏览器打开", ["醍醐.html"])
    assert "「下载」文件夹里：醍醐.html" in task and "这台电脑上没有 out 这个文件夹" in task
