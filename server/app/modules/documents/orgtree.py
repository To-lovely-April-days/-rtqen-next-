"""组织架构树上的「谁审谁」（照搬老系统 OrgTree.cs 里资料这块用到的部分）。纯计算，不碰数据库。

规则：
- 主管（任一部门的主管）自己上传的直接通过；
- 员工的事项交给离他最近的、设了主管的上级部门（从自己部门开始往上找）；
- 主管能处理他所管部门及全部下级部门里的人提交的事项；
- 没有部门、或一路往上都没设主管的，只有资料管理员能处理。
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
    name: str = ""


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
        if cur in scope:      # 防环
            continue
        scope.add(cur)
        stack.extend(children.get(cur, []))
    return scope


def approver_dept_for(nodes: Sequence[Node], department_id: uuid.UUID | None, user_id: uuid.UUID) -> Node | None:
    """这个人提交的事项归哪个部门的主管审；None 表示没有主管可找（交资料管理员）。"""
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


def chain_of(department_id: uuid.UUID | None, nodes: Sequence[Node]) -> list[uuid.UUID]:
    """所在部门和各级上级，从近到远。"""
    by_id = {n.id: n for n in nodes}
    chain: list[uuid.UUID] = []
    cur = department_id
    while cur is not None and cur in by_id and cur not in chain:
        chain.append(cur)
        cur = by_id[cur].parent_id
    return chain
