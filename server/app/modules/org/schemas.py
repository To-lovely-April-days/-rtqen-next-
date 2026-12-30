"""组织这块接口收的内容。字段名对外是 camelCase，和老接口一致。"""
from __future__ import annotations

import uuid

from pydantic import Field

from app.core.schemas import CamelModel


class SignupBody(CamelModel):
    display_name: str | None = None
    username: str | None = None
    password: str | None = None
    employee_no: str | None = None
    position_id: uuid.UUID | None = None


class DeptCreateBody(CamelModel):
    name: str | None = None
    parent_id: uuid.UUID | None = None


class DeptUpdateBody(CamelModel):
    """改名和/或换上级。moveParent=true 时按 parentId 挪（null 挪到最上层）。"""

    name: str | None = None
    parent_id: uuid.UUID | None = None
    move_parent: bool = False


class HeadBody(CamelModel):
    user_id: uuid.UUID | None = None


class MemberBody(CamelModel):
    department_id: uuid.UUID | None = None


class ImportDeptBody(CamelModel):
    key: str
    name: str
    parent_key: str | None = None
    head_key: str | None = None


class ImportUserBody(CamelModel):
    key: str
    username: str
    display_name: str
    dept_key: str | None = None
    dept_keys: list[str] | None = None
    title: str | None = None
    avatar: str | None = None


class ImportDataBody(CamelModel):
    company: str | None = None
    departments: list[ImportDeptBody] = Field(default_factory=list)
    users: list[ImportUserBody] = Field(default_factory=list)
    # source、binds 写了也不认：只有后端自己走钉钉同步时才能记钉钉编号


class ImportBody(CamelModel):
    data: ImportDataBody
    password: str | None = None


class SyncBody(CamelModel):
    password: str | None = None
    binds: dict[str, str] | None = None


class FilesBody(CamelModel):
    doc_ids: list[uuid.UUID] = Field(default_factory=list)


class RejectFilesBody(CamelModel):
    doc_ids: list[uuid.UUID] = Field(default_factory=list)
    reason: str | None = None


class ApproveCustomerBody(CamelModel):
    name: str | None = None


class RejectBody(CamelModel):
    reason: str | None = None


class AddCustomerBody(CamelModel):
    name: str | None = None


class ApproveSignupBody(CamelModel):
    set_head: bool = False


class PositionEdit(CamelModel):
    name: str | None = None
    department_id: uuid.UUID | None = None
    is_manager: bool = False
    role_id: uuid.UUID | None = None
    is_active: bool = True
    sort_order: int = 0


class ConfigSetBody(CamelModel):
    values: dict[str, str] = Field(default_factory=dict)
