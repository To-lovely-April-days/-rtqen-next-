"""思考档位：怎么定（照老系统 ThinkLevelTests 里不依赖模型客户端的那些）、接口、设到 goose 上。"""
from __future__ import annotations

import pytest

from app.modules.chat import levels
from app.modules.chat.levels import resolve
from tests.chat.conftest import ask
from tests.goose.harness import of_kind


@pytest.mark.parametrize(("q", "expected"), [
    ("30L 加氢釜怎么选型？", "standard"),
    ("帮我算一下夹套换热面积", "standard"),
    ("316L 和 C276 有什么区别", "standard"),
    ("售后电话多少", "fast"),
    ("把这句翻成英文：反应釜", "fast"),
])
def test_auto_picks_by_question(q, expected):
    c = resolve(None, "auto", True, True, q, False)
    assert c.auto and c.level == expected


def test_auto_thinks_when_files_attached():
    c = resolve("auto", "auto", True, True, "看看", True)
    assert c.level == "standard" and c.reason == "带了文件"


def test_auto_thinks_on_long_questions():
    assert resolve("auto", "auto", True, True, "嗯" * 61, False).reason == "问题比较长"


def test_default_level_applies_when_nothing_picked():
    # 默认档位是深度：输入框里没选，简单问题也按深度
    c = resolve(None, "deep", True, True, "售后电话多少", False)
    assert c.level == "deep" and not c.auto


def test_picking_auto_overrides_a_deep_default():
    c = resolve("auto", "deep", True, True, "售后电话多少", False)
    assert c.level == "fast" and c.auto
    # 员工不能自己选时，写 auto 也不管用，还是后台的默认档位
    assert resolve("auto", "deep", False, True, "售后电话多少", False).level == "deep"


def test_picked_level_is_used_as_is():
    c = resolve("fast", "auto", True, True, "30L 加氢釜怎么选型？", False)
    assert c.level == "fast" and not c.auto and c.reason is None


def test_deep_falls_back_to_standard_without_32k_context():
    c = resolve("deep", "auto", True, False, "选型", False)
    assert c.level == "standard" and "32K" in c.reason


def test_max_needs_a_model_with_four_levels():
    c = resolve("max", "auto", True, True, "选型", False, max_available=True)
    assert c.level == "max" and c.reason is None
    c = resolve("max", "auto", True, True, "选型", False)
    assert c.level == "deep" and "极深" in c.reason
    c = resolve("max", "auto", True, False, "选型", False, max_available=False)
    assert c.level == "standard" and "32K" in c.reason
    assert levels.LABELS["max"] == "极深" and levels.parse(" MAX ") == "max"


def test_staff_choice_ignored_when_turned_off():
    assert resolve("fast", "standard", False, True, "选型", False).level == "standard"


def test_describe_reads_naturally():
    c = resolve(None, "auto", True, True, "30L 加氢釜怎么选型？", False)
    assert levels.describe(c, True, 9.2) == "标准（自动：问题里有「选型」） · 想了 9 秒"
    assert levels.describe(levels.LevelChoice("fast", False), False, 0) == "快速 · 不思考，直接答"
    assert levels.describe(levels.LevelChoice("standard", False, "深度档要 32K 上下文，这次按标准答"), True, 0.1) == \
        "标准（深度档要 32K 上下文，这次按标准答）"


def test_levels_follow_the_model(db, set_config):
    # 别的模型：三档，每档的思考强度后台定；默认档位存的「极深」按深度
    c = levels.load(db)
    assert c.shown == ("fast", "standard", "deep") and not c.model_levels and c.default == "deep" and c.user_choice
    assert [c.levels[lv].effort for lv in c.shown] == ["off", "medium", "xhigh"]
    assert c.context_tokens == 1_000_000 and c.deep_available and not c.max_available
    assert c.levels["deep"].max_tokens == levels.ROUND_CAP and c.levels["fast"].max_rounds == 3
    set_config("assistant.level.standard.effort", "low")
    set_config("assistant.level.fast.effort", "乱填")
    set_config("assistant.level.deep.rounds", "99")
    set_config("assistant.level.deep.max_tokens", "100")
    set_config("model.chat.context_tokens", "16384")
    set_config("assistant.level.user_choice", "false")
    db.expire_all()
    c = levels.load(db)
    assert (c.levels["standard"].effort, c.levels["fast"].effort) == ("low", "off")
    assert c.levels["deep"].max_rounds == 16 and c.levels["deep"].max_tokens == 512
    assert c.context_tokens == 16384 and not c.deep_available and not c.user_choice
    assert c.choose("deep", "选型", False).level == "standard"            # 不能自己选：默认深度，上下文不够按标准

    # Muse Glimmer：四档，一一对它自带的四档强度，后台填的不用
    set_config("model.chat.name", "muse-glimmer-32b")
    set_config("model.chat.context_tokens", "65536")
    set_config("assistant.level.default", "max")
    db.expire_all()
    c = levels.load(db)
    assert c.model_levels and c.shown == ("fast", "standard", "deep", "max") and c.default == "max" and c.max_available
    assert [c.levels[lv].effort for lv in c.shown] == ["low", "medium", "high", "xhigh"]


def test_levels_know_a_model_named_only_in_the_environment(db, monkeypatch):
    """系统设置里没填过模型名：看环境变量里的，不是登记的默认值 chat-default。"""
    monkeypatch.setattr(levels.goose_settings, "goose_model", "meta-models/Muse-Glimmer-1.5")
    c = levels.load(db)
    assert c.model_levels and [c.levels[lv].effort for lv in c.shown] == ["low", "medium", "high", "xhigh"]


def test_levels_endpoint_is_what_the_picker_reads(chat, set_config):
    r = chat.get("/api/chat/levels").json()
    assert r["default"] == "deep" and r["userChoice"] is True and r["deepAvailable"] is True
    assert r["contextTokens"] == 1_000_000 and r["modelLevels"] is False
    assert r["options"] == [
        {"code": "fast", "label": "快速", "effort": "off", "rounds": 3, "available": True},
        {"code": "standard", "label": "标准", "effort": "medium", "rounds": 6, "available": True},
        {"code": "deep", "label": "深度", "effort": "xhigh", "rounds": 10, "available": True}]
    set_config("model.chat.context_tokens", "8192")
    r = chat.get("/api/chat/levels").json()
    assert r["deepAvailable"] is False and [o["available"] for o in r["options"]] == [True, True, False]


@pytest.mark.parametrize(("effort", "available", "want"), [
    ("medium", ["off", "low", "medium", "high", "max"], "medium"),
    ("xhigh", ["off", "low", "medium", "high", "max"], "max"),
    ("xhigh", ["off", "low", "medium", "high"], "high"),         # 没有最高档：取不超过它的最高一档
    ("off", ["low", "medium", "high"], "low"),                   # 这个模型关不掉思考：取最低一档
    ("medium", ["off"], None),                                   # 只有一个值：没得调
    ("medium", [], None),
])
def test_effort_maps_onto_what_goose_offers(effort, available, want):
    assert levels.goose_effort(effort, available) == want


def test_the_turn_sets_goose_thinking_effort_when_the_model_has_one(chat, fake_goose):
    fake_goose.acp.thinking_values = ["off", "low", "medium", "high", "max"]
    events = ask(chat, "30L 加氢釜怎么选型？", level="auto")
    assert of_kind(events, "level") == [{"level": "standard", "auto": True, "reason": "问题里有「选型」",
                                         "effort": "medium", "applied": True}]
    assert fake_goose.acp.effort_sets == [("g-1", "medium")]
    sid = events[0][1]["sessionId"]
    again = ask(chat, "再说详细点", sid, level="standard")
    assert of_kind(again, "level")[0]["applied"] is True and len(fake_goose.acp.effort_sets) == 1     # 已经是这个值就不再设
    deep = ask(chat, "再想深一点", sid, level="deep")
    assert of_kind(deep, "level")[0] == {"level": "deep", "auto": False, "reason": None, "effort": "max", "applied": True}
    assert fake_goose.acp.effort_sets[-1] == ("g-1", "max")
    think = of_kind(deep, "step")[-1]
    assert think["tool"] == "think" and think["detail"].startswith("深度 · ")


def test_the_turn_says_so_when_goose_has_no_effort_to_set(chat, fake_goose, db):
    from app.modules.chat.models import QaMessage

    fake_goose.acp.thinking_values = ["off"]                     # 真 goose 对不认识的模型就是这样
    events = ask(chat, "售后电话多少", level="auto")
    assert of_kind(events, "level") == [{"level": "fast", "auto": True, "reason": "简单问题", "effort": None,
                                         "applied": False}]
    assert fake_goose.acp.effort_sets == []
    db.expire_all()
    assert db.query(QaMessage).one().payload["level"] == "fast"          # 存的是定下来的档位，不是「自动」
