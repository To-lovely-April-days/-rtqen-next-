"""同步组织架构时，把名单里的人和系统里已有的账号对上号。照搬老系统 OrgMatch.cs。

账号名是姓名拼音，同音的靠后面的数字区分，名单顺序一变数字就可能换人，所以光看账号名不够：
账号名和姓名都一样才算同一个人；账号名对不上但姓名只有一个人叫，也算同一个人（账号名照旧）；
拿不准的一律不建也不改，交给人核对。
"""
from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

SAME = "Same"                  # 账号名和姓名都对得上
SAME_BY_NAME = "SameByName"    # 姓名对得上、账号名不一样（比如当初手动建的）：用已有的账号，账号名不改
NEW = "New"                    # 系统里没有这个人，新建
CONFLICT = "Conflict"          # 拿不准：不建也不改


@dataclass(frozen=True)
class Existing:
    id: uuid.UUID
    username: str
    display_name: str


@dataclass(frozen=True)
class Incoming:
    key: str
    username: str
    display_name: str


@dataclass(frozen=True)
class Result:
    key: str
    kind: str
    user_id: uuid.UUID | None = None
    why: str | None = None


def _norm(s: str | None) -> str:
    return (s or "").strip()


def _same_username(a: str, b: str) -> bool:
    return a.strip().lower() == b.strip().lower()


def match(incoming: Sequence[Incoming], existing: Sequence[Existing], guessed: bool = False) -> list[Result]:
    """``guessed``：名单里的账号名是按姓名现算的（接口同步）而不是定好的（导入文件）。这时：
    重名的人一律不自动认（分不清谁是谁，要人指定）；账号名被别人占了不算问题，新建时另外挑一个。"""
    done: dict[str, Result] = {}
    taken: set[uuid.UUID] = set()
    same_name_incoming: dict[str, int] = {}
    for p in incoming:
        same_name_incoming[_norm(p.display_name)] = same_name_incoming.get(_norm(p.display_name), 0) + 1

    # 第一遍：账号名和姓名都一样
    for p in incoming:
        if guessed and same_name_incoming[_norm(p.display_name)] > 1:
            continue
        hit = next((e for e in existing if _same_username(e.username, p.username)), None)
        if hit is None or _norm(hit.display_name) != _norm(p.display_name) or hit.id in taken:
            continue
        taken.add(hit.id)
        done[p.key] = Result(p.key, SAME, hit.id)

    # 第二遍：剩下的按姓名找；找不到又没占用账号名的才新建
    left = [p for p in incoming if p.key not in done]
    new_names: set[str] = set()
    for p in left:
        name = _norm(p.display_name)
        same_name = [e for e in existing if e.id not in taken and _norm(e.display_name) == name]
        rivals = sum(1 for x in left if _norm(x.display_name) == name)
        by_user = next((e for e in existing if _same_username(e.username, p.username)), None)
        if len(same_name) == 1 and rivals == 1:
            taken.add(same_name[0].id)
            done[p.key] = Result(p.key, SAME_BY_NAME, same_name[0].id)
        elif same_name:
            done[p.key] = Result(
                p.key, CONFLICT, None,
                f"系统里叫「{name}」的账号有 {len(same_name)} 个（{'、'.join(e.username for e in same_name)}）、"
                f"名单里有 {rivals} 个，分不清谁是谁")
        elif guessed:
            done[p.key] = Result(p.key, NEW)
        elif by_user is not None:
            done[p.key] = Result(p.key, CONFLICT, None,
                                 f"账号名 {by_user.username} 已经是「{_norm(by_user.display_name)}」在用，姓名和名单里的不一样")
        elif p.username.strip().lower() in new_names:
            done[p.key] = Result(p.key, CONFLICT, None, f"名单里有两个人的账号名都是 {p.username.strip()}")
        else:
            new_names.add(p.username.strip().lower())
            done[p.key] = Result(p.key, NEW)
    return [done[p.key] for p in incoming]
