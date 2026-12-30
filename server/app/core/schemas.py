"""请求、返回用的模型的公共底子：字段在 Python 里写下划线，对外是 camelCase（和老接口一致）。"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """``display_name`` ↔ ``displayName``。进来的两种写法都认，出去用 camelCase。"""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)
