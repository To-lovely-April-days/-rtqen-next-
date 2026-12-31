"""首页周五的「这周我做成了」（老系统 Logic/WeekRecap.cs）：只数系统里真记下的（问了几个问题、做好几份文件、
查了几次资料、哪个对话来回最多），不估「省了多少小时」这种算不准的数。只给本人看，不排名。
这里是纯逻辑：哪天出、一周从哪天算、最费劲的是哪个对话。「一条回答里查了几次资料」在 admin_home.logic.lookups。
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

# 问题太少（不到 3 个）这周就不出回顾，免得一张卡上全是 0 和 1
MIN_QUESTIONS = 3


def week_start(now: datetime) -> datetime:
    """这一周从周一 0 点算（now 是北京时间）。"""
    d = now - timedelta(days=now.weekday())
    return d.replace(hour=0, minute=0, second=0, microsecond=0)


def show_on(now: datetime) -> bool:
    """周五下午 2 点以后到周日都出；下周一自动没了。"""
    wd = now.weekday()
    if wd == 4:
        return now.hour >= 14
    return wd in (5, 6)


def hardest_of(sessions: Iterable[tuple[str, int, int]]) -> dict | None:
    """这周来回最多的那个对话（至少来回 3 轮才算「费劲」）。每项是（标题, 轮数, 文件数）。"""
    best = None
    for title, rounds, files in sessions:
        if rounds >= 3 and (best is None or (rounds, files) > (best[1], best[2])):
            best = (title, rounds, files)
    return None if best is None else {"title": best[0], "rounds": best[1], "files": best[2]}
