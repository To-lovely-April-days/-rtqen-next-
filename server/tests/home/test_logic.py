"""首页的纯逻辑（老系统 HomeBriefTests、WeekRecapTests、WeatherLogicTests 翻过来的）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.modules.home import brief, weather, week

CN = timezone(timedelta(hours=8))
PRICE = brief.Candidate("P1", "price", "📈", "+6.2%", "up", "C276 板材从 268 到 285", "C276 涨价了", "细节", "看看",
                        "C276 涨价影响？")


def ctx(*c):
    return brief.Context("张工", "售前工程师", None, datetime(2026, 11, 20, 15, 0, tzinfo=CN), ["在跟华东理工"],
                         ["50L 加氢釜材料成本"], list(c), 1)


def test_model_output_is_used_but_numbers_stay_from_the_system():
    raw = """
    <think>想一想</think>
    {"lines":{"afternoon":{"title":"下午三点，撑住 ☕","sub":"有一件正事"}},
     "knowledge":{"title":"「哈氏」不是人名","body":"来自 Haynes 公司。"},
     "work":[{"id":"P1","title":"C276 板材涨了，你那台釜要重算","detail":"多一万二","action":"重算","prompt":"按新价重算 50L 加氢釜材料成本"},
             {"id":"X9","title":"编的","detail":"","action":"","prompt":""}],
     "quiet":["问题一","问题二"]}
    """
    r = brief.parse(raw, ctx(PRICE))
    assert r.generated is True
    assert r.lines["afternoon"].title == "下午三点，撑住 ☕"
    assert r.lines["morning"].title == "早，张工 ☀️"          # 模型没给的段落用兜底
    (w,) = r.work
    assert w.badge == "+6.2%" and w.action == "重算"


@pytest.mark.parametrize("raw", [None, "不是 JSON", "{ 坏掉的"])
def test_bad_output_falls_back_to_system_lines(raw):
    r = brief.parse(raw, ctx(PRICE))
    assert r.generated is False
    assert [w.id for w in r.work] == ["P1"]
    assert r.lines["morning"].title == "早，张工 ☀️"


@pytest.mark.parametrize("y, m, d, h, slot", [
    (2026, 11, 20, 15, "friday"), (2026, 11, 19, 15, "afternoon"), (2026, 11, 19, 9, "morning"),
    (2026, 11, 19, 12, "noon"), (2026, 11, 19, 22, "late"), (2026, 11, 19, 3, "late"),
])
def test_slot_follows_the_clock(y, m, d, h, slot):
    assert brief.slot_of(datetime(y, m, d, h, 0, tzinfo=CN)) == slot


def test_prompt_lists_candidates_and_forbids_made_up_numbers():
    p = brief.prompt(ctx(PRICE))
    assert "P1：C276 板材从 268 到 285" in p
    assert "不要编造" in p
    assert "星期五" in p
    assert "他还有 1 份没填完的文档" in p


def test_prompt_no_longer_asks_for_trivia_or_topic_picks():
    p = brief.prompt(ctx(PRICE))
    assert "knowledge" not in p
    assert "picks" not in p
    assert "在跟华东理工" not in p          # 问候只说生活，用不着他的记忆


@pytest.mark.parametrize("text, bad", [
    ("张工，早安，反应釜没炸吧", True), ("今天周三，稳住心态，报价单在等你。", True), ("又熬夜加班了？", True),
    ("早，张工 ☀️", False), ("降温了，出门多穿一件", False),
])
def test_unfit_greetings_are_recognised(text, bad):
    assert brief.unfit(text) is bad


def test_unfit_model_greeting_is_replaced_by_system_line():
    raw = """
    {"lines":{"morning":{"title":"张工，早安，反应釜没炸吧","sub":"今天周三，稳住心态，报价单在等你。"},
              "noon":{"title":"中午了，吃点热乎的 🍜","sub":"天冷，多喝点汤。"}}}
    """
    r = brief.parse(raw, ctx())
    assert r.lines["morning"].title == "早，张工 ☀️"
    assert not brief.unfit(r.lines["morning"].sub)
    assert r.lines["noon"].title == "中午了，吃点热乎的 🍜"


def test_system_lines_are_all_fit():
    for line in brief.fallback(ctx(PRICE)).lines.values():
        assert not brief.unfit(line.title), line.title
        assert not brief.unfit(line.sub), line.sub


# ── 这周我做成了 ──────────────────────────────────────────

def at(d, h):
    return datetime(2026, 11, d, h, 0, tzinfo=CN)       # 2026-11-23 是周一


@pytest.mark.parametrize("d, h, show", [
    (27, 13, False),      # 周五中午还没到
    (27, 14, True), (28, 9, True), (29, 22, True),
    (30, 9, False),       # 下周一就没了
    (25, 15, False),
])
def test_week_card_shows_friday_afternoon_to_sunday(d, h, show):
    assert week.show_on(at(d, h)) is show


def test_week_starts_monday_midnight():
    assert week.week_start(at(27, 15)) == at(23, 0)
    assert week.week_start(at(29, 23)) == at(23, 0)
    assert week.week_start(at(23, 0)) == at(23, 0)


def test_hardest_is_the_longest_conversation_at_least_three_rounds():
    assert week.hardest_of([("A", 2, 0), ("中科科乐技术协议", 9, 2), ("B", 9, 0)]) == {
        "title": "中科科乐技术协议", "rounds": 9, "files": 2}
    assert week.hardest_of([("A", 2, 1)]) is None


# ── 天气 ────────────────────────────────────────────────

@pytest.mark.parametrize("text, wind, kind", [
    ("晴", 2, "clear"), ("少云", 2, "cloudy"), ("晴间多云", 2, "cloudy"), ("阴", 2, "overcast"), ("小雨", 2, "rain"),
    ("阵雨", 2, "rain"), ("雨夹雪", 2, "rain"), ("雷阵雨", 2, "storm"), ("雷阵雨并伴有冰雹", 2, "storm"),
    ("中雪", 2, "snow"), ("浓雾", 2, "fog"), ("中度霾", 2, "haze"), ("扬沙", 2, "haze"), ("晴", 6, "wind"),
    ("大风", 2, "wind"),
])
def test_weather_text_to_kind(text, wind, kind):
    assert weather.kind_of(text, wind) == kind


@pytest.mark.parametrize("power, level", [("≤3", 3), ("4", 4), ("4-5", 5), ("", 0), (None, 0)])
def test_wind_level_takes_the_largest(power, level):
    assert weather.wind_level_of(power) == level


@pytest.mark.parametrize("kind, lo, hi, outfit", [
    ("rain", 5, 12, "rain"), ("storm", 25, 33, "rain"), ("haze", -3, 4, "mask"), ("clear", 24, 33, "hot"),
    ("snow", -4, 1, "freezing"), ("cloudy", 3, 9, "cold"), ("cloudy", 12, 19, "cool"), ("clear", 19, 27, "normal"),
])
def test_outfit(kind, lo, hi, outfit):
    assert weather.outfit_of(kind, lo, hi) == outfit


def test_big_drop_reminds_to_dress_warm_ordinary_days_keep_greeting():
    assert weather.tip_of("cloudy", 3, 9, 12) == "今天降温 9°，多穿点。"
    assert weather.tip_of("clear", 15, 24, 16) is None
    assert weather.tip_of("clear", 15, 24, None) is None
    assert weather.tip_of("rain", 15, 24, 16) == "下雨了，路上慢点，记得带伞。"


def test_tips_only_talk_about_life():
    for k in ("storm", "rain", "snow", "haze", "fog", "wind", "clear"):
        for lo, hi, y in ((-5.0, 2.0, 5.0), (20.0, 37.0, 21.0), (2.0, 9.0, 14.0)):
            assert not brief.unfit(weather.tip_of(k, lo, hi, y))


def test_build_view_for_home():
    v = weather.build(weather.Now("上海", 8.6, 6.2, 11.4, 9, "小雨", 3, True))
    assert (v["city"], v["temp"], v["min"], v["max"], v["kind"], v["label"], v["outfit"], v["veryHot"]) == (
        "上海", 9, 6, 11, "rain", "小雨", "rain", False)
    assert weather.build(weather.Now("上海", 8, 6, 11, None, "晴", 7, True))["label"] == "大风"
