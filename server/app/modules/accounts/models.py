"""账号这块的表。表名、列名沿用老库（app_user、role、company……），以后导老数据不用改名。"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, ForeignKey, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from app.core.db import Base, JSONType, UtcDateTime, new_id, utcnow
from app.modules.accounts.permissions import AuditResult, Classification, UserKind


class ClassificationList(TypeDecorator):
    """角色能看的密级。老库里这一列存的是数字 [0,1,2]（机密/内部/公开），照旧这么存；
    代码里拿到的是 ["Confidential","Internal","Public"]。"""

    impl = JSONType
    cache_ok = True

    def process_bind_param(self, value: Any, dialect):
        out: list[int] = []
        for v in value or []:
            i = v if isinstance(v, int) else Classification.ALL.index(str(v))
            if i not in out:
                out.append(i)
        return out

    def process_result_value(self, value: Any, dialect):
        out: list[str] = []
        for v in value or []:
            if isinstance(v, int) and 0 <= v < len(Classification.ALL):
                out.append(Classification.ALL[v])
            elif isinstance(v, str) and v in Classification.ALL:
                out.append(v)
        return out


class Company(Base):
    """公司。公司信息一律是数据，不写死在代码里。"""

    __tablename__ = "company"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(Text, unique=True, index=True)
    name: Mapped[str] = mapped_column(Text)
    short_name: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class Role(Base):
    """角色：能看哪些密级、有哪些功能权限，都是数据，后台可改。"""

    __tablename__ = "role"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(Text, unique=True, index=True)
    name: Mapped[str] = mapped_column(Text)
    classifications: Mapped[list[str]] = mapped_column(ClassificationList, default=list)
    permissions: Mapped[list[str]] = mapped_column(JSONType, default=list)
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)  # 内置角色不能改代号
    note: Mapped[str | None] = mapped_column(Text)


class AppUser(Base):
    """账号。绑角色和公司；客户账号另外绑客户编号。"""

    __tablename__ = "app_user"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    username: Mapped[str] = mapped_column(Text, unique=True, index=True)
    display_name: Mapped[str] = mapped_column(Text)
    employee_no: Mapped[str | None] = mapped_column(Text)
    department: Mapped[str | None] = mapped_column(Text)            # 部门名（冗余存一份）
    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)   # 空 = 未分配部门，审批交系统管理员
    position_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    ding_user_id: Mapped[str | None] = mapped_column(Text)          # 钉钉里的编号，同步时按它认人
    avatar_url: Mapped[str | None] = mapped_column(Text)            # 钉钉头像原地址；网页走 /api/avatars/编号
    memory_off: Mapped[bool] = mapped_column(Boolean, default=False)  # 本人关掉了长期记忆
    interests: Mapped[str | None] = mapped_column(Text)             # 首页推荐方向（JSON 字符串数组）
    skills_off: Mapped[str | None] = mapped_column(Text)            # 本人卸载的技能（JSON 字符串数组）
    password_hash: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, default=UserKind.EMPLOYEE)  # Employee / Customer
    customer_no: Mapped[str | None] = mapped_column(Text, index=True)
    role_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("role.id", ondelete="RESTRICT"), index=True)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("company.id", ondelete="RESTRICT"), index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    deactivated_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    active_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)  # 只有这个会话有效，新登录顶掉旧的
    active_terminal_id: Mapped[str | None] = mapped_column(Text)
    last_login_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    password_reset_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    password_reset_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)

    role: Mapped[Role | None] = relationship(Role, lazy="joined")
    company: Mapped[Company | None] = relationship(Company, lazy="joined")


class UserTerminal(Base):
    """账号绑定的终端。绑过终端的员工账号只能从绑定的终端登录。"""

    __tablename__ = "user_terminal"
    __table_args__ = (Index("ix_user_terminal_user_id_terminal_id", "user_id", "terminal_id", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("app_user.id", ondelete="CASCADE"))
    terminal_id: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    bound_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_ip: Mapped[str | None] = mapped_column(Text)

    user: Mapped[AppUser | None] = relationship(AppUser)


class Department(Base):
    """部门（组织架构树的一个节点）。部门只决定「谁审、谁管」，功能权限还是按角色给。"""

    __tablename__ = "department"
    __table_args__ = (Index("ix_department_company_id_parent_id", "company_id", "parent_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(Text)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    head_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    ding_dept_id: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class Position(Base):
    """职位：员工注册时从这里选。职位定了部门、是不是管理岗、通过后的角色。"""

    __tablename__ = "position"
    __table_args__ = (Index("ix_position_company_id_department_id", "company_id", "department_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(Text)
    department_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    is_manager: Mapped[bool] = mapped_column(Boolean, default=False)
    role_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class SysConfig(Base):
    """运行参数：存在库里，界面可改，改后马上生效。value 是一个 JSON 字符串。"""

    __tablename__ = "sys_config"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSONType)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class AuditLog(Base):
    """操作记录：只写不改。"""

    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_action_at", "action", "at"),
        Index("ix_audit_log_user_id_at", "user_id", "at"),
    )

    # 老库主键是 (id, at)（按月分区用的）；这里只用 id，导老数据不受影响
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, index=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    username: Mapped[str] = mapped_column(Text)
    company_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(Text)        # auth.login / user.reset_password / authz.denied ……
    target_type: Mapped[str | None] = mapped_column(Text)
    target_id: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[Any | None] = mapped_column(JSONType)
    result: Mapped[str] = mapped_column(Text, default=AuditResult.SUCCESS)  # Success / Denied / Failed
    ip: Mapped[str | None] = mapped_column(Text)
    terminal_id: Mapped[str | None] = mapped_column(Text)
