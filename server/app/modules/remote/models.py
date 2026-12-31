"""桌面客户端的钥匙。表名、列名沿用老库（remote_key），老数据可以直接导进来。"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UtcDateTime, new_id, utcnow


class RemoteKey(Base):
    """一把钥匙（云服务器上提前生成好、导进来的）。

    门铃钥匙（is_door）编在客户端里、人人相同，只够得着「登录换钥匙」这一个入口。
    其余的是备用钥匙：谁在客户端里第一次登录成功，就发一把给他那台电脑（user_id、device_id 记下来）。
    收回（revoked_at）以后这把钥匙的通道地址再过来的请求一律拒绝，钥匙不再发给别人。
    收回有两种：管理员在后台点的；一个账号登记的电脑满了、又在新电脑上登录，最早登记的那台自动被挤掉。
    """

    __tablename__ = "remote_key"
    __table_args__ = (Index("ix_remote_key_user_id_device_id", "user_id", "device_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(Text, unique=True)            # 云服务器上起的名字，如 rtqen-pool-001
    address: Mapped[str] = mapped_column(Text, unique=True)         # 这把钥匙在通道里的地址，如 10.8.0.11
    is_door: Mapped[bool] = mapped_column(Boolean, default=False)
    conf: Mapped[str | None] = mapped_column(Text)                  # 发给客户端的配置原文（门铃钥匙不存）
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    device_id: Mapped[str | None] = mapped_column(Text)             # 客户端给自己那台电脑编的号
    device_name: Mapped[str | None] = mapped_column(Text)
    issued_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
