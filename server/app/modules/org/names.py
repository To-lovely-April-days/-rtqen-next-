"""钉钉里的名字 → 系统里的显示名和账号名。照搬老系统 OrgNames.cs（和当初批量开账号的脚本算出来的一样）：

账号名 = 姓名拼音（小写、连写），姓是多音字的按姓氏读音；名字后面带的手机号、前面带的公司前缀去掉；
括号里的说明留在显示名里、不进账号名；同音的后面加 2、3（见 ``free``）。
拼音表是 data/pinyin.txt（每行「拼音 这些字」），不换成别的拼音库：读音不一样会把同一个人算成两个账号名。
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

SURNAME: dict[str, str] = {
    "单": "shan", "查": "zha", "朴": "piao", "翟": "zhai", "曾": "zeng", "解": "xie", "区": "ou", "仇": "qiu",
    "乐": "yue", "盖": "ge", "缪": "miao", "覃": "qin", "尉": "yu", "秘": "bi", "种": "chong", "繁": "po",
    "卜": "bu", "员": "yun", "沈": "shen",
}

_PHONE_TAIL = re.compile(r"\s*[0-9*]{6,}$")
_COMPANY_PREFIX = re.compile(r"^(?:.*?-)?(?:广州分公司销售|霍桐仪器|安徽霍桐|广州霍桐|北京霍桐|上海霍桐|安庆霍桐|山西霍桐)-?")
_BRACKETS = re.compile(r"（.*?）|\(.*?\)")
_CHINESE_NAME = re.compile(r"[\u4e00-\u9fff]{2,4}")
_ASCII_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")


@lru_cache(maxsize=1)
def pinyin_table() -> dict[str, str]:
    table: dict[str, str] = {}
    path = Path(__file__).parent / "data" / "pinyin.txt"
    if not path.exists():
        return table
    for line in path.read_text(encoding="utf-8").splitlines():
        sp = line.find(" ")
        if sp <= 0:
            continue
        py = line[:sp]
        for c in line[sp + 1:]:
            table.setdefault(c, py)
    return table


def is_test(raw: str) -> bool:
    """名字里带「测试」的是测试账号，不同步。"""
    return "测试" in raw


def display(raw: str) -> str:
    """显示名：去掉结尾的手机号（含打码的）和开头的公司前缀，括号里的说明留着。"""
    n = _PHONE_TAIL.sub("", raw.strip()).strip()
    n = _COMPANY_PREFIX.sub("", n, count=1).strip()
    return n if n else raw.strip()


def username(display_name: str) -> str:
    """账号名（还没加区分同音的数字）：显示名去掉括号后逐字转拼音，字母数字照留，其余丢掉。最长 30 位。"""
    b = _BRACKETS.sub("", display_name).strip()
    surname_first = _CHINESE_NAME.fullmatch(b) is not None
    table = pinyin_table()
    out: list[str] = []
    for i, c in enumerate(b):
        if i == 0 and surname_first and c in SURNAME:
            out.append(SURNAME[c])
        elif c in table:
            out.append(table[c])
        elif c in _ASCII_ALNUM:
            out.append(c.lower())
    s = "".join(out)
    if not s:
        return "user"
    return s[:30]


class NameSet:
    """已经被占的账号名（不分大小写）。"""

    def __init__(self, names=()) -> None:  # noqa: ANN001
        self._names = {str(n).lower() for n in names}

    def __contains__(self, name: str) -> bool:
        return name.lower() in self._names

    def add(self, name: str) -> None:
        self._names.add(name.lower())

    def __len__(self) -> int:
        return len(self._names)


def free(base_name: str, taken: NameSet) -> str:
    """在已经被占的账号名之外挑一个：本名没人用就用本名，否则后面加 2、3……挑中的顺手记进 taken。"""
    name = base_name
    n = 2
    while name in taken:
        name = f"{base_name}{n}"
        n += 1
    taken.add(name)
    return name
