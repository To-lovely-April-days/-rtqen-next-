"""账号这块接口收的内容。字段名对外是 camelCase，和老接口一致。"""
from __future__ import annotations

import uuid

from pydantic import Field

from app.core.schemas import CamelModel


class LoginBody(CamelModel):
    username: str
    password: str
    terminal_id: str | None = None
    terminal_name: str | None = None


class ChangePasswordBody(CamelModel):
    old_password: str | None = None
    new_password: str | None = None


class RoleEdit(CamelModel):
    code: str | None = None
    name: str | None = None
    classifications: list[str] = Field(default_factory=list)
    permissions: list[str] = Field(default_factory=list)


class CreateUserBody(CamelModel):
    username: str
    display_name: str
    initial_password: str
    role_id: uuid.UUID | None = None
    company_id: uuid.UUID | None = None   # 不给就用操作人的公司
    kind: str = "Employee"
    employee_no: str | None = None
    department: str | None = None
    customer_no: str | None = None


class AssignRoleBody(CamelModel):
    role_id: uuid.UUID


class DeactivateBatchBody(CamelModel):
    user_ids: list[uuid.UUID]


class ResetPasswordBody(CamelModel):
    new_password: str


class BindTerminalBody(CamelModel):
    terminal_id: str
    name: str
