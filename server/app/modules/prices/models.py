"""价格库的三张表。表名列名沿用老库（price_table / price_version / price_item）。
column_map、issues、diff 在老库里就是存成文字的 JSON，这里照旧。"""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, Date, Index, Integer, Numeric, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UtcDateTime, new_id, utcnow

_Price = Numeric(14, 4)


class PriceTable(Base):
    """价格库里的一张价格表（如「原材料单价表」）。同一张表可以反复上传新版本，
    当前生效的是 current_version_id；列的对应关系记在 column_map，下次上传新版本时沿用。"""

    __tablename__ = "price_table"
    __table_args__ = (Index("ix_price_table_company_id_name", "company_id", "name", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    company_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    sheet_name: Mapped[str | None] = mapped_column(Text)            # 导入哪个工作表（空 = 第一个）
    column_map: Mapped[str] = mapped_column(Text, default="[]")     # JSON：[{col, header, field, supplier}]
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)


class PriceVersion(Base):
    """价格表的一个版本：一次上传。旧版本保留，用来看价格历史。"""

    __tablename__ = "price_version"
    __table_args__ = (Index("ix_price_version_table_id", "table_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    table_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    file_name: Mapped[str] = mapped_column(Text)
    file_key: Mapped[str] = mapped_column(Text)
    version_date: Mapped[date] = mapped_column(Date)                # 这版价格的日期（上传时可改）
    uploaded_by_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    uploaded_by_name: Mapped[str] = mapped_column(Text)
    uploaded_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    issues: Mapped[str] = mapped_column(Text, default="[]")         # 导入时发现的问题（JSON）
    diff: Mapped[str] = mapped_column(Text, default="{}")           # 和上一版比的结果（JSON）


class PriceItem(Base):
    """价格库里的一条价格：一个物料在一家供应商的一个价。"""

    __tablename__ = "price_item"
    __table_args__ = (
        Index("ix_price_item_version_id", "version_id"),
        Index("ix_price_item_table_id_key", "table_id", "key"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    table_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    version_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    row_no: Mapped[int] = mapped_column(Integer)                    # 原表里的行号（Excel 的行号，从 1 起）
    key: Mapped[str] = mapped_column(Text)                          # 同一物料在不同版本里的识别键
    group: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    spec: Mapped[str | None] = mapped_column(Text)
    material: Mapped[str | None] = mapped_column(Text)
    supplier: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    code: Mapped[str | None] = mapped_column(Text)
    unit: Mapped[str | None] = mapped_column(Text)                  # 数量单位（米、个…）
    price_unit: Mapped[str | None] = mapped_column(Text)            # 计价单位（元/kg、元/米…）
    tax_low: Mapped[Decimal | None] = mapped_column(_Price)
    tax_high: Mapped[Decimal | None] = mapped_column(_Price)
    net_low: Mapped[Decimal | None] = mapped_column(_Price)
    net_high: Mapped[Decimal | None] = mapped_column(_Price)
    tax_derived: Mapped[bool] = mapped_column(Boolean, default=False)   # 含税价是按未税价推算出来的
    lead_time: Mapped[str | None] = mapped_column(Text)
    frequency: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    price_date: Mapped[date | None] = mapped_column(Date)           # 采购记录里每行的采购日期；价格表没有日期列的为空
    search_text: Mapped[str] = mapped_column(Text, default="")      # 搜索用：各字段小写拼起来
