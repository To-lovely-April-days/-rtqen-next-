"""文献任务给 goose 的工具：「建议开文献任务」（老系统的 propose_lit_task）。
只出一张「要不要开文献任务」的卡（范围写在卡上），用户点「开始」才在后台跑；这里不检索。
"""
from __future__ import annotations

import re
from typing import Any

from app.core import runtime_config
from app.modules.lit_tasks import plan, sources
from app.tools.base import ToolContext, ToolOutcome, ToolProblem, arg_int, arg_str, integer, obj, string, tool

_SPLIT = re.compile(r"[、,，;；]")


def _list(args: dict[str, Any], key: str) -> list[str]:
    v = args.get(key)
    if isinstance(v, list):
        return [str(x) for x in v if x is not None and not isinstance(x, (dict, list)) and str(x).strip()]
    one = arg_str(args, key)
    return [x.strip() for x in _SPLIT.split(one) if x.strip()] if one else []


@tool("propose_lit_task", label="建议开文献任务",
      description=(
          "要汇总很多篇论文、专利才说得准的问题（「一般在什么条件下做」「有哪些工艺路线」「选型参考」「调研一下」），在对话里一次查不完："
          "用这个给用户一张「要不要开文献任务」的卡，用户点了才在后台单独跑（检索几十篇 → 筛选 → 读全文 → 出对比表和报告，二三十分钟）。"
          "只问一两篇、查个定义的，直接检索，不用开任务。调用后这一轮只用一两句话说明为什么建议开任务，不要再检索。"),
      schema=obj({
          "topic": string("查什么，一句话，如「尼龙 66 连续缩聚的温度、压力、停留时间，预缩聚段和后缩聚段分开看」"),
          "keywords": {"type": "array", "items": {"type": "string"},
                       "description": "检索关键词 2–5 个，英文为主、再加一个中文，如 nylon 66 continuous polycondensation"},
          "fields": {"type": "array", "items": {"type": "string"},
                     "description": "对比表的几列（每篇摘这几项），3–5 个，如 工段、温度、压力、停留时间"},
          "purpose": string("交什么、给谁用，如「5 m³ 预缩聚釜选型参考」"),
          "sources": {"type": "array", "items": {"type": "string", "enum": ["paper", "patent"]},
                      "description": "去哪查：论文、专利（默认都查）"},
          "max_papers": integer("最多检索多少篇（10–60，默认 40）"),
          "max_full": integer("最多读多少篇全文（0–20，默认 15）"),
          "minutes": integer("时间上限（分钟，10–60，默认 30）"),
          "why": string("为什么建议开任务，一句话，如「问的是一般条件，要看很多篇才能说范围；选型要读全文里的具体数」"),
      }, "topic", "keywords", "fields"),
      config_key="search_literature")
def propose_lit_task(ctx: ToolContext, args: dict[str, Any]) -> ToolOutcome:
    topic = (arg_str(args, "topic") or "").strip()
    if not topic:
        raise ToolProblem("topic 要写查什么。", "缺参数")
    where = _list(args, "sources")
    spec = plan.Spec(topic=topic, keywords=_list(args, "keywords"), fields=_list(args, "fields"),
                     purpose=arg_str(args, "purpose") or "",
                     papers=not where or "paper" in where, patents=not where or "patent" in where,
                     max_papers=arg_int(args, "max_papers") or 40,
                     max_full=15 if arg_int(args, "max_full") is None else arg_int(args, "max_full"),
                     minutes=arg_int(args, "minutes") or 30).clamp()
    patents_ready = bool(runtime_config.get_str(ctx.db, sources.CONFIG_EPO_KEY, "").strip()
                         and runtime_config.get_str(ctx.db, sources.CONFIG_EPO_SECRET, "").strip())
    card = {"kind": "lit_offer", "spec": spec.to_dict(), "why": plan.clip(arg_str(args, "why") or "", 200),
            "patentsReady": patents_ready, "taskId": None,
            # 卡片编号：开了任务以后我们存的那份记着 taskId，重新打开对话时靠这个编号用我们存的，不用 goose 重发的原样
            "draft": ctx.call_id}
    return ToolOutcome(
        text=("已经给用户看了「要不要开文献任务」的卡（查什么、关键词、去哪查、查多少、交什么），用户点「开始」后在后台单独跑。"
              "这一轮用一两句话说明为什么建议开任务（为什么在对话里一次查不完）就结束；不要再调用检索工具，也不要自己编文献里的结论。"),
        summary="等你确认", detail=topic, cards=[card])
