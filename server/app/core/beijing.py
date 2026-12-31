"""给人看的时间一律是北京时间。

库里存的、接口给的都是 UTC（见 db.py 的 UtcDateTime），网页自己换算；后台自己拼成文字的（导出的表格、
案例正文、编号里的年份、备份文件名）用这里的函数换。中国没有夏令时，固定加 8 小时。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))


def to_beijing(t: datetime) -> datetime:
    """没写时区的按 UTC 算。"""
    return (t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)).astimezone(BEIJING)


def beijing_now() -> datetime:
    return datetime.now(BEIJING)
