"""国家目录的三张表。表名列名沿用老库。"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UtcDateTime, new_id, utcnow


class HazardProcess(Base):
    """重点监管危险化工工艺（18 类，2013 年完整版）。系统自带，后台可以改；改过的不会被系统更新覆盖。"""

    __tablename__ = "hazard_process"
    __table_args__ = (Index("ix_hazard_process_no", "no", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    no: Mapped[int] = mapped_column(Integer)                       # 目录里的序号 1–18
    name: Mapped[str] = mapped_column(String(40))
    reaction_type: Mapped[str] = mapped_column(Text, default="")
    monitor_units: Mapped[str] = mapped_column(Text, default="")
    intro: Mapped[str] = mapped_column(Text, default="")
    hazards: Mapped[str] = mapped_column(Text, default="")
    typical: Mapped[str] = mapped_column(Text, default="")        # 典型工艺（原文分行）
    params: Mapped[str] = mapped_column(Text, default="")         # 重点监控工艺参数
    requirements: Mapped[str] = mapped_column(Text, default="")   # 安全控制的基本要求
    controls: Mapped[str] = mapped_column(Text, default="")       # 宜采用的控制方式
    source: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)   # 后台改过的人；空 = 系统自带原样


class HazardChemical(Base):
    """《危险化学品目录（2015 版）》的一条，带分类信息表里的危险性类别。一个序号下可能有几条（不同浓度、溶液）。"""

    __tablename__ = "hazard_chemical"
    __table_args__ = (Index("ix_hazard_chemical_seq", "seq"), Index("ix_hazard_chemical_cas", "cas"))

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    seq: Mapped[int] = mapped_column(Integer)                      # 目录序号 1–2828
    sub: Mapped[bool] = mapped_column(Boolean, default=False)      # 同一序号下的细分条目（如某某溶液）
    name: Mapped[str] = mapped_column(String(400))
    aliases: Mapped[str] = mapped_column(Text, default="")         # 别名，用「；」隔开
    english: Mapped[str | None] = mapped_column(Text)
    cas: Mapped[str | None] = mapped_column(String(100))           # 有的条目登记几个 CAS 号，分号隔开
    classes: Mapped[str] = mapped_column(Text, default="")         # 危险性类别，一行一个
    toxic: Mapped[bool] = mapped_column(Boolean, default=False)    # 剧毒化学品
    note: Mapped[str | None] = mapped_column(Text)                 # 调整说明（如 2022 年柴油条目调整）
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class ControlledChemical(Base):
    """易制爆（公安部 2017 年版名录）、易制毒（条例附表及增补）化学品。"""

    __tablename__ = "controlled_chemical"
    __table_args__ = (Index("ix_controlled_chemical_list_no", "list", "no", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    list: Mapped[str] = mapped_column(String(8))                   # yzb 易制爆 / yzd 易制毒
    no: Mapped[str] = mapped_column(String(20))                    # 名录里的编号（如 1.1、第二类-3）
    name: Mapped[str] = mapped_column(String(200))
    cas: Mapped[str | None] = mapped_column(String(20))
    category: Mapped[str | None] = mapped_column(Text)             # 易制毒的类别（第一类 / 第二类 / 第三类）
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
