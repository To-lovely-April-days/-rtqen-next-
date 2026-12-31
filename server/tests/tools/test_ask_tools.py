"""请用户确认、询价缺项单、记住 / 删记忆、记下纠正。"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from app.core.errors import ApiError
from app.tools import ask_tools
from tests.tools.conftest import rtqen, text_of


def test_ask_user_hands_the_question_card_over_and_ends_the_turn(run_tool, make_user, audit_rows):
    r = run_tool(make_user(), "ask_user", {
        "question": "你说的 50L 釜是哪个项目的？",
        "options": [{"label": "HT-2024-018 · 50L 加氢釜", "detail": "2024 年，C276"}, "HT-2023-007 · 50L 聚合釜", {"detail": "没有 label 的不要"}],
        "more": [{"question": "要含税价还是未税价？", "options": ["含税", "未税"], "multiple": False},
                 {"question": "只有一个选项的不要", "options": ["A"]}]})
    assert not r.is_error
    ask = rtqen(r)["ask"]
    assert ask == {"question": "你说的 50L 釜是哪个项目的？", "multiple": False,
                   "options": [{"label": "HT-2024-018 · 50L 加氢釜", "detail": "2024 年，C276"}, {"label": "HT-2023-007 · 50L 聚合釜", "detail": None}],
                   "more": [{"question": "要含税价还是未税价？", "options": [{"label": "含税", "detail": None}, {"label": "未税", "detail": None}], "multiple": False}]}
    assert "events" not in rtqen(r)                      # 问题卡只走 rtqen.ask 这一处
    text = text_of(r)
    assert "这一轮到此为止：不要再调用工具，也不要替用户选" in text
    assert "· HT-2024-018 · 50L 加氢釜（2024 年，C276）" in text and "要含税价还是未税价？\n· 含税\n· 未税" in text
    assert rtqen(r)["step"]["label"] == "请你确认" and rtqen(r)["step"]["result"] == "2 个问题，等你选"
    assert audit_rows("qa.assistant.ask")[-1].detail["questions"] == 2


def test_ask_user_needs_two_options_and_is_open_to_customers(run_tool, make_user):
    few = run_tool(make_user(), "ask_user", {"question": "选哪个", "options": ["只有一个"]})
    assert "至少要给 2 个选项" in text_of(few) and "ask" not in rtqen(few)
    customer = make_user(role="customer", kind="Customer")
    ok = run_tool(customer, "ask_user", {"question": "要哪种材质？", "options": ["316L", "C276"]})
    assert not ok.is_error and rtqen(ok)["step"]["result"] == "2 个选项，等你选"


def test_inquiry_form_counts_known_and_missing(run_tool, make_user):
    r = run_tool(make_user(), "inquiry_form", {"title": "询价缺项单 · 50L 加氢釜", "groups": [
        {"name": "工艺条件", "items": [{"field": "设计压力", "value": "10 MPa", "status": "known"},
                                     {"field": "介质", "status": "must", "why": "决定材质"},
                                     {"field": "", "status": "must"},
                                     {"field": "搅拌形式", "status": "随便写的"}]},
        {"name": "空的组", "items": []}]})
    card = rtqen(r)["cards"][0]
    assert card == {"kind": "form", "title": "询价缺项单 · 50L 加氢釜", "known": 1, "missing": 2, "groups": [{"name": "工艺条件", "items": [
        {"field": "设计压力", "value": "10 MPa", "status": "known", "why": ""},
        {"field": "介质", "value": "", "status": "must", "why": "决定材质"},
        {"field": "搅拌形式", "value": "", "status": "should", "why": ""}]}]}
    assert "缺项单已显示给用户（已知 1 项，待确认 2 项）" in text_of(r) and rtqen(r)["step"]["result"] == "已知 1 · 待确认 2"
    assert "缺项单是空的" in text_of(run_tool(make_user(), "inquiry_form", {"title": "x", "groups": []}))


def test_note_correction_is_kept_in_the_audit_log(run_tool, make_user, audit_rows):
    r = run_tool(make_user(), "note_correction", {"wrong": "以为问的是聚合釜", "right": "问的是加氢釜", "said": "氢釜", "means": "加氢反应釜"})
    assert text_of(r) == "已记下。现在按用户的意思重新回答。"
    d = audit_rows("qa.correction")[-1].detail
    assert d["wrong"] == "以为问的是聚合釜" and d["right"] == "问的是加氢釜" and d["said"] == "氢釜" and d["means"] == "加氢反应釜"


# ── 记忆 ─────────────────────────────────────────────

@pytest.mark.parametrize("text,why", [
    ("价格按含税价写", None), ("x", "内容太短"), ("长" * 201, "不超过 200 字"), ("电话 13812345678", "手机号"),
    ("邮箱 li@example.com", "邮箱"), ("身份证 31010119900101123X", "身份证号"), ("卡号 6222021234567890123", "银行卡号"),
    ("ERP 密码是 Abc123", "口令"), ("座机 021-12345678", "电话号码")])
def test_memory_guard_refuses_sensitive_text(text, why):
    got = ask_tools.memory_reject(text)
    assert (got is None) if why is None else (why in got)


def test_memory_kind_defaults_to_preference():
    assert ask_tools.normalize_kind("客户") == "客户" and ask_tools.normalize_kind("别的") == "偏好" and ask_tools.normalize_kind(None) == "偏好"


@dataclass
class Mem:
    id: str
    text: str


class FakeMemory:
    """照约定的三个函数：add / forget / list。"""

    def __init__(self) -> None:
        self.rows: list[Mem] = []
        self.kinds: list[str] = []
        self.full = False

    def add(self, db, user, text, kind):
        if self.full:
            raise ApiError.rule("MEMORY_FULL", "记忆已经满了，先删掉几条不用的")
        self.rows.append(Mem(f"m{len(self.rows) + 1}", text))
        self.kinds.append(kind)
        return self.rows[-1].id

    def forget(self, db, user, id_or_text):
        before = len(self.rows)
        self.rows = [m for m in self.rows if m.id != id_or_text]
        return len(self.rows) < before

    def list(self, db, user):
        return list(self.rows)


def test_remember_and_forget_show_memory_cards(run_tool, make_user):
    memory = FakeMemory()
    ask_tools.install_memory(memory)
    user = make_user()
    r = run_tool(user, "remember", {"text": " 价格按含税价写 ", "kind": "随便"})
    assert text_of(r) == "已记住：价格按含税价写" and rtqen(r)["cards"] == [{"kind": "memory", "saved": ["价格按含税价写"], "removed": []}]
    assert memory.kinds == ["偏好"]
    run_tool(user, "remember", {"text": "在跟华东某研究院的 50L 加氢釜项目", "kind": "客户"})

    refused = run_tool(user, "remember", {"text": "他的手机是 13812345678"})
    assert text_of(refused) == "没记：含有手机号，这类敏感信息不记" and len(memory.rows) == 2          # 敏感内容不进记忆

    gone = run_tool(user, "forget", {"ref": "M1"})
    assert text_of(gone) == "已删掉：价格按含税价写" and rtqen(gone)["cards"] == [{"kind": "memory", "saved": [], "removed": ["价格按含税价写"]}]
    assert [m.text for m in memory.rows] == ["在跟华东某研究院的 50L 加氢釜项目"]
    assert text_of(run_tool(user, "forget", {"ref": "M9"})) == "没有这个记忆编号。"

    memory.full = True
    assert text_of(run_tool(user, "remember", {"text": "偏好简短回答"})) == "没记：记忆已经满了，先删掉几条不用的"


def test_memory_tools_follow_the_real_memory_module(run_tool, make_user):
    """记忆那一块现在给的是 service.remember / forget / numbered：包一层就能用。"""
    pytest.importorskip("app.modules.memory.service")
    user = make_user()
    r = run_tool(user, "remember", {"text": "报价单默认写含税价", "kind": "偏好"})
    assert text_of(r) == "已记住：报价单默认写含税价", text_of(r)
    gone = run_tool(user, "forget", {"ref": "M1"})
    assert text_of(gone) == "已删掉：报价单默认写含税价"
    assert text_of(run_tool(user, "forget", {"ref": "M1"})) == "没有这个记忆编号。"
