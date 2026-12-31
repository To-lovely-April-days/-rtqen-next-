"""工具干活的中途给界面发事件（做 PPT 时画好一页送一页）。

工具结果里的 ``events`` 要等工具干完才到界面；做 PPT 要几分钟，画好一页就得让人看到一页。
工具入口和对话那块在同一个进程里，所以这里直接找到这条对话正在答的那一轮，把事件塞进它正在发的那一段回答里
（回到对话那块的事件循环上去塞，不在工具的线程里碰它的东西）。

找不到（对话那块没装、这条对话没有在答、工具不是从聊天页来的）就返回 False，
调用的地方把事件放进 ``ToolOutcome.events``，工具结束时一起发。

注意：这里用到了对话那块里面的东西（``turns.manager.runs``、``TurnRun.segment.emit``），不是它公开的口子；
那块以后要是给了正式的口子，换成它的。
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from app.tools.base import ToolContext

log = logging.getLogger("rtqen.tools")

# 只许中途发这几种（和 app/goose/translate.py 里 TOOL_EVENT_KINDS 认的一样，取用得上的几种）
LIVE_KINDS = frozenset({"ppt_live", "browser", "notice"})


def emit(ctx: ToolContext, kind: str, payload: dict[str, Any]) -> bool:
    """马上发一个事件给界面。发出去了返回 True。"""
    if kind not in LIVE_KINDS:
        return False
    try:
        from app.modules.chat.turns import manager
    except Exception:  # noqa: BLE001 对话那块没装
        return False
    try:
        sid = uuid.UUID(str(ctx.session_id))
        run = manager.runs.get(sid)
        if run is None or getattr(run, "state", "") != "running" or run.task is None or run.task.done():
            return False
        if getattr(run.me, "id", None) != ctx.me.id:
            return False                       # 不是这个人的对话：不发
        segment = run.segment
        if getattr(segment, "closed", False):
            return False
        run.task.get_loop().call_soon_threadsafe(segment.emit, kind, payload)
        return True
    except Exception:  # noqa: BLE001 发不出去不耽误工具干活
        log.debug("中途的事件没发出去：%s", kind, exc_info=True)
        return False
