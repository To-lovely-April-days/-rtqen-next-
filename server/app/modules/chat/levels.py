"""思考档位（照老系统 ThinkLevels / LevelConfig）：输入框里选「自动 / 快速 / 标准 / 深度」，模型自带四档思考强度的再多一个「极深」。

老系统里一档是一组参数（思考强度、最多查几轮、回答最长、温度），每次提问带给模型。现在模型由 goose 去调，
能管的只剩一样：goose 会话的「思考强度」（``thinking_effort``，实测 goose 1.64.0 的 session/new 会报这一项，
能选哪些值看模型：不认识的模型只有 off 一个值）。所以：

- 档位怎么定（默认档位、员工能不能自己选、自动按问题定、上下文不够时降档）照老规矩，一字没改；
- 定下来的档位换成 goose 的思考强度（off / low / medium / high / max），这个模型有这个值才设，没有就不设，
  在 ``level`` 事件里如实说没有用上（``applied: false``）；
- 「最多查几轮」「回答最长」「温度」goose 没有按会话调的地方，这三样现在不起作用（接口里照旧报出来，后台页面还能看）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.core import runtime_config
from app.goose.settings import goose_settings

LEVELS = ("fast", "standard", "deep", "max")
LABELS = {"fast": "快速", "standard": "标准", "deep": "深度", "max": "极深"}
EFFORTS = ("off", "low", "medium", "xhigh")
# 深度档要的上下文。不够时深度按标准答
DEEP_MIN_CONTEXT = 32768
# 「回答最长」没填时，一轮最多给多少
ROUND_CAP = 32768

KEY_DEFAULT = "assistant.level.default"
KEY_USER_CHOICE = "assistant.level.user_choice"
KEY_CONTEXT = "model.chat.context_tokens"
KEY_PROVIDER = "model.chat.provider"
KEY_MODEL = "model.chat.name"

# 出厂默认值（后台可改）：思考强度、最多查几轮、回答最长（0 = 不另设上限）、温度
DEFAULTS: dict[str, tuple[str, int, int, float]] = {
    "fast": ("off", 3, 0, 0.7),
    "standard": ("medium", 6, 0, 1.0),
    "deep": ("xhigh", 10, 0, 1.0),
    "max": ("xhigh", 12, 0, 1.0),
}
# Muse Glimmer 每一档用的思考强度：就是它自己的四档。它没有「不思考」，最低是 low
GLIMMER_EFFORT = {"fast": "low", "standard": "medium", "deep": "high", "max": "xhigh"}
# 我们的思考强度 → goose 的 thinking_effort 的值
GOOSE_EFFORT = {"off": "off", "low": "low", "medium": "medium", "high": "high", "xhigh": "max"}
_GOOSE_ORDER = ("off", "low", "medium", "high", "max")

_HEAVY = ("选型", "怎么选", "选哪", "推荐", "计算", "算一下", "核算", "校核", "多大", "对比", "比较", "区别",
          "方案", "设计", "标准", "规范", "为什么", "原因", "分析", "评估", "能不能用", "行不行", "故障", "报价", "技术协议", "偏离",
          "画", "流程图", "PID", "P&ID", "PFD", "图纸")


@dataclass(frozen=True)
class LevelChoice:
    """这次用哪一档、是不是系统自动选的、为什么。"""
    level: str
    auto: bool
    reason: str | None = None


def parse(s: str | None) -> str | None:
    v = (s or "").strip().lower()
    return v if v in LEVELS else None


def is_glimmer(provider: str | None, model: str | None) -> bool:
    return "glimmer" in (provider or "").lower() or "glimmer" in (model or "").lower()


def auto(question: str | None, has_attachments: bool) -> tuple[str, str]:
    """自动：带了文件、问选型计算对比方案标准这类、要画图的、或者问题比较长的，先想一想（标准）；其余直接答（快速）。深度只能手动选。"""
    if has_attachments:
        return "standard", "带了文件"
    q = question or ""
    hit = next((w for w in _HEAVY if w in q), None)
    if hit is not None:
        return "standard", f"问题里有「{hit}」"
    if len(re.sub(r"\s+", "", q)) > 60:
        return "standard", "问题比较长"
    return "fast", "简单问题"


def resolve(requested: str | None, default_level: str | None, user_choice: bool, deep_available: bool,
            question: str | None, has_attachments: bool, max_available: bool = False) -> LevelChoice:
    """定这次用哪一档。requested：输入框里选的。空着 = 没选，按后台的默认档位；写明 auto = 员工自己选了「自动」，
    就按问题自动定，不再套默认档位。员工不能自己选时只看后台的默认档位。"""
    asked_auto = user_choice and (requested or "").strip().lower() == "auto"
    pick = None if asked_auto else ((parse(requested) if user_choice else None) or parse(default_level))
    if pick is None:
        level, reason = auto(question, has_attachments)
        c = LevelChoice(level, True, reason)
    else:
        c = LevelChoice(pick, False, None)
    if c.level in ("deep", "max") and not deep_available:
        c = LevelChoice("standard", c.auto, "深度档要 32K 上下文，这次按标准答")
    elif c.level == "max" and not max_available:
        c = LevelChoice("deep", c.auto, "现在的模型没有「极深」这一档，这次按深度答")
    return c


def describe(c: LevelChoice, think: bool, seconds: float) -> str:
    """「查了几步」里思考那一行的说明，比如「标准（自动：问题里有「选型」） · 想了 9 秒」。"""
    head = LABELS[c.level] + ("" if c.reason is None else (f"（自动：{c.reason}）" if c.auto else f"（{c.reason}）"))
    if not think:
        return head + " · 不思考，直接答"
    return f"{head} · 想了 {round(seconds)} 秒" if seconds >= 0.5 else head


@dataclass(frozen=True)
class LevelSettings:
    effort: str
    max_rounds: int
    max_tokens: int
    temperature: float


@dataclass(frozen=True)
class LevelConfig:
    default: str
    user_choice: bool
    context_tokens: int
    levels: dict[str, LevelSettings]
    model_levels: bool = False              # 档位是不是跟着模型自带的四档走（Muse Glimmer）

    @property
    def deep_available(self) -> bool:
        return self.context_tokens >= DEEP_MIN_CONTEXT

    @property
    def max_available(self) -> bool:
        return self.model_levels and self.deep_available

    @property
    def shown(self) -> tuple[str, ...]:
        return LEVELS if self.model_levels else LEVELS[:3]

    def choose(self, requested: str | None, question: str | None, has_attachments: bool) -> LevelChoice:
        return resolve(requested, self.default, self.user_choice, self.deep_available, question, has_attachments,
                       self.max_available)

    def view(self) -> dict[str, Any]:
        """``GET /api/chat/levels`` 的返回。"""
        return {"default": self.default, "userChoice": self.user_choice, "deepAvailable": self.deep_available,
                "contextTokens": self.context_tokens, "modelLevels": self.model_levels,
                "options": [{"code": lv, "label": LABELS[lv], "effort": self.levels[lv].effort,
                             "rounds": self.levels[lv].max_rounds,
                             "available": lv not in ("deep", "max") or self.deep_available} for lv in self.shown]}


def load(db: Session) -> LevelConfig:
    """后台设的思考档位。上下文长度：后台填了就按填的，没填按接 goose 的配置（GOOSE_CONTEXT_LIMIT）。"""
    filled = max(0, runtime_config.get_int(db, KEY_CONTEXT, 0))
    context = filled if filled > 0 else max(0, int(goose_settings.goose_context_limit or 0)) or 8192
    glimmer = is_glimmer(runtime_config.get_str(db, KEY_PROVIDER, ""),
                         runtime_config.get_str(db, KEY_MODEL, "") or goose_settings.goose_model)
    levels: dict[str, LevelSettings] = {}
    for lv in LEVELS:
        d_effort, d_rounds, d_tokens, d_temp = DEFAULTS[lv]
        if glimmer:
            effort = GLIMMER_EFFORT[lv]
        elif lv == "max":
            effort = d_effort
        else:
            effort = runtime_config.get_str(db, f"assistant.level.{lv}.effort", d_effort).strip().lower()
            if effort not in EFFORTS:
                effort = d_effort
        tokens = runtime_config.get_int(db, f"assistant.level.{lv}.max_tokens", d_tokens)
        levels[lv] = LevelSettings(
            effort,
            max(1, min(16, runtime_config.get_int(db, f"assistant.level.{lv}.rounds", d_rounds))),
            min(context, ROUND_CAP) if tokens <= 0 else max(512, min(context, tokens)),
            max(0.0, min(2.0, runtime_config.get_float(db, f"assistant.level.{lv}.temperature", d_temp))))
    default = runtime_config.get_str(db, KEY_DEFAULT, "max").strip().lower()
    choice = runtime_config.get_str(db, KEY_USER_CHOICE, "true").strip().lower() != "false"
    if default == "max" and not glimmer:        # 默认档位存的是「极深」、换回了没有这一档的模型：按深度
        default = "deep"
    return LevelConfig(default, choice, context, levels, glimmer)


def goose_effort(effort: str, available: list[str]) -> str | None:
    """我们的思考强度在 goose 这个会话里该设成哪个值。这个模型没有思考强度可调（只有 off，或者根本没这一项）返回 None；
    要的那一档没有就取不超过它的最高一档。"""
    usable = [v for v in available if v in _GOOSE_ORDER]
    if len(usable) <= 1:
        return None
    want = GOOSE_EFFORT.get(effort, "medium")
    if want in usable:
        return want
    below = [v for v in usable if _GOOSE_ORDER.index(v) <= _GOOSE_ORDER.index(want)]
    return max(below or usable, key=_GOOSE_ORDER.index) if below else min(usable, key=_GOOSE_ORDER.index)
