"""智能体库里的智能体各自背后是哪个技能（照 web/src/pages/front/agentList.ts）。

聊天页从智能体开对话时，发来的就是这个技能的代号（``skill``）；别的客户端只发了智能体的代号（``agent``）时按这张表找。
「电脑助手」（pc）不是技能，是桌面端替用户操作电脑的那条路。
"""
from __future__ import annotations

AGENT_SKILLS: dict[str, str] = {
    "research": "literature-review",
    "property": "physical-properties",
    "sim": "process-sim",
    "thermal": "thermal-risk",
    "hazop": "hazop-risk",
    "pid": "pfd-pid",
    "drawing": "vessel-drawing",
    "agreement": "tech-agreement",
    "selection": "research-to-selection",
}


def skill_of(agent: str | None) -> str | None:
    return AGENT_SKILLS.get((agent or "").strip())
