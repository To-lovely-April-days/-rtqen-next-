"""员工自己注册：谁来审、填的对不对。照搬老系统 SignupRules.cs。

管理岗交系统管理员；其余交职位所在部门的主管（本部门没设主管就往上找，到顶都没有交系统管理员）。
主管能审他所管部门及下级部门里非管理岗的注册（和审资料一样）。
口令规则、只开资料夹的规则在账号那块（``app.modules.accounts.rules``），这里顺手带出来。
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Sequence

from app.modules.accounts.rules import drive_only_applies, drive_only_filter, password_problem  # noqa: F401
from app.modules.org import tree

USERNAME_RE = re.compile(r"[A-Za-z0-9_.\-]{3,32}")
_ZERO = uuid.UUID(int=0)


def username_ok(username: str | None) -> bool:
    return USERNAME_RE.fullmatch(username or "") is not None


def approver_for(nodes: Sequence[tree.Node], is_manager: bool, department_id: uuid.UUID) -> tree.Node | None:
    """这份注册交给谁：返回审批的那个部门（取它的主管）；None = 交系统管理员。"""
    return None if is_manager else tree.approver_dept_for(nodes, department_id, _ZERO)


def head_can_review(nodes: Sequence[tree.Node], head_id: uuid.UUID, is_manager: bool, department_id: uuid.UUID) -> bool:
    """这个主管能不能审这份注册。"""
    return not is_manager and department_id in tree.scope_of(nodes, head_id)


def signup_problem(display_name: str | None, username: str | None, password: str | None,
                   employee_no: str | None) -> str | None:
    """填的有问题就返回一句话（给注册的人看），没问题返回 None。"""
    name = (display_name or "").strip()
    if not name:
        return "姓名要填"
    if len(name) > 20:
        return "姓名最多 20 个字"
    if not username_ok(username):
        return "账号用 3–32 位字母、数字或 _ . -"
    if len(password or "") < 8:
        return "口令至少 8 位"
    if len(password or "") > 128:
        return "口令太长了"
    if len((employee_no or "").strip()) > 32:
        return "工号最多 32 位"
    return None
