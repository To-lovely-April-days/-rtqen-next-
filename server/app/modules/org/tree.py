"""组织架构树上的「谁审谁」。纯计算，不碰数据库。照搬老系统 OrgTree.cs。

规则：
- 主管（任一部门的主管）自己上传的直接通过；
- 员工的事项交给离他最近的、设了主管的上级部门（从自己部门开始往上找）；
- 主管能处理他所管部门及全部下级部门里的人提交的事项（下级部门另有主管也一样能处理，兜底）；
- 没有部门、或一路往上都没设主管的，只有系统管理员能处理。
"""
from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Node:
    id: uuid.UUID
    parent_id: uuid.UUID | None
    head_user_id: uuid.UUID | None
    name: str


def is_head(nodes: Iterable[Node], user_id: uuid.UUID) -> bool:
    """这个人是不是某个部门的主管。"""
    return any(n.head_user_id == user_id for n in nodes)


def scope_of(nodes: Sequence[Node], approver_id: uuid.UUID) -> set[uuid.UUID]:
    """approver 管得到的部门：他当主管的部门及其全部下级部门。"""
    children: dict[uuid.UUID, list[uuid.UUID]] = {}
    for n in nodes:
        if n.parent_id is not None:
            children.setdefault(n.parent_id, []).append(n.id)
    scope: set[uuid.UUID] = set()
    stack = [n.id for n in nodes if n.head_user_id == approver_id]
    while stack:
        cur = stack.pop()
        if cur in scope:   # 防环
            continue
        scope.add(cur)
        stack.extend(children.get(cur, ()))
    return scope


def approver_dept_for(nodes: Sequence[Node], department_id: uuid.UUID | None, user_id: uuid.UUID) -> Node | None:
    """这个人提交的事项归谁审：返回审批的那个部门（取它的主管）；None 表示没有主管可找（交系统管理员）。
    本人就是主管时往上找——调用方先用 is_head 判断直接通过。"""
    by_id = {n.id: n for n in nodes}
    seen: set[uuid.UUID] = set()
    cur = department_id
    while cur is not None and cur in by_id and cur not in seen:
        n = by_id[cur]
        seen.add(n.id)
        if n.head_user_id is not None and n.head_user_id != user_id:
            return n
        cur = n.parent_id
    return None


def would_cycle(nodes: Sequence[Node], dept: uuid.UUID, new_parent: uuid.UUID | None) -> bool:
    """把 dept 挂到 new_parent 下会不会成环（挂到自己或自己的下级下面）。"""
    if new_parent is None:
        return False
    if new_parent == dept:
        return True
    by_id = {n.id: n for n in nodes}
    seen: set[uuid.UUID] = set()
    cur: uuid.UUID | None = new_parent
    while cur is not None and cur in by_id and cur not in seen:
        n = by_id[cur]
        seen.add(n.id)
        if n.id == dept:
            return True
        cur = n.parent_id
    return False


_SUFFIXES = ("股份有限公司", "有限责任公司", "有限公司", "集团", "股份", "公司", "科技")


def _core(s: str) -> str:
    t = s.replace(" ", "").replace("（", "(").replace("）", ")")
    for suffix in _SUFFIXES:
        t = t.replace(suffix, "")
    return t


def similar_names(name: str, existing: Iterable[str], take: int = 3) -> list[str]:
    """名单里和 name 相似的客户（去掉「有限公司」「股份」这类后缀后互相包含）。用来提醒别重复建。"""
    core = _core(name)
    if len(core) < 2:
        return []
    out: list[str] = []
    for e in existing:
        if e == name:
            continue
        c = _core(e)
        if len(c) >= 2 and (core in c or c in core):
            out.append(e)
            if len(out) >= take:
                break
    return out
