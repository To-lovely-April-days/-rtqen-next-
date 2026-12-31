"""核对客户名称的规则。从老系统 CustomerNameMatchTests.cs 原样翻过来的。"""
from __future__ import annotations

import pytest

from app.modules.vocab.match import MAX_SIMILAR, customer_name_match, split_aliases, stem

KNOWN = [("东海大学", "东大"), ("青山化工有限公司", None), ("青山新材料有限公司", None), ("青山精细化工有限公司", None),
         ("青山科技有限公司", None), ("蓝河生物科技有限公司", None)]


def test_exact_name_matches_and_gives_no_similar():
    """名单里有就算对上，不再给相近的。"""
    assert customer_name_match(" 东海大学 ", KNOWN) == (True, [])


def test_alias_and_shortened_name_suggest_the_full_name():
    """别名和少写几个字能提示全称。"""
    assert customer_name_match("东大", KNOWN)[1] == ["东海大学"]
    assert customer_name_match("蓝河生物", KNOWN)[1] == ["蓝河生物科技有限公司"]


def test_at_most_three_suggestions():
    assert len(customer_name_match("青山", KNOWN)[1]) == MAX_SIMILAR


@pytest.mark.parametrize("typed", ["有限公司", "科技有限公司", "大学", "化工", "青", "", None])
def test_words_everyone_shares_suggest_nothing(typed):
    """谁都沾边的字不提示：不能拿它来翻名单。"""
    assert customer_name_match(typed, KNOWN) == (False, [])


def test_longer_typed_name_finds_the_registered_short_one():
    assert customer_name_match("蓝河生物科技有限公司上海分公司", KNOWN)[1] == ["蓝河生物科技有限公司"]


def test_closest_length_comes_first():
    assert customer_name_match("青山化工", KNOWN)[1][0] == "青山化工有限公司"


def test_split_aliases_and_stem():
    assert split_aliases("东大、 东海 ,东大;DHU/东海大|\n") == ["东大", "东海", "DHU", "东海大"]
    assert split_aliases(None) == []
    assert stem("青山科技股份有限公司") == "青山"
    assert stem("东海大学") == "东海"
