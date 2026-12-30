"""计算、单位换算（老系统的 calculate / convert_unit）。数字一律交给系统算，不让模型心算。"""
from __future__ import annotations

from app.tools import unitcalc
from app.tools.base import ToolContext, ToolOutcome, ToolProblem, arg_float, arg_str, number, obj, string, tool
from app.tools.blocks import numbers


@tool(
    "calculate", label="计算",
    description="计算数学表达式：+ - * / ^ 括号，函数 sqrt abs ln log10 exp round min max，常数 pi。",
    schema=obj({"expression": string("如 (3.14*0.25^2/4)*1.2")}, "expression"),
)
def calculate(ctx: ToolContext, args: dict) -> ToolOutcome:
    expr = arg_str(args, "expression") or ""
    try:
        v = unitcalc.evaluate(expr)
    except unitcalc.CalcError as e:
        raise ToolProblem(f"算不了：{e}", "算不了") from None
    with ctx.conv.lock:
        ctx.conv.turn.computed.append(v)
        ctx.conv.turn.computed.extend(numbers(expr))
    shown = unitcalc.fmt(v)
    text = f"{expr} = {shown}"
    return ToolOutcome(text=text, detail=expr, summary=f"= {shown}", computed=[v, *numbers(expr)])


@tool(
    "convert_unit", label="单位换算",
    description="工程单位换算：压力（Pa kPa MPa bar mbar atm psi mmHg Torr kgf/cm2）、温度（℃ K ℉）、体积（mL L m3 gal）、"
                "流量（L/h L/min m3/h mL/min kg/h）、质量、长度、功率、能量、面积、黏度（cP mPa·s Pa·s）。只换数值，表压/绝压由你说明。",
    schema=obj({"value": number("数值"), "from": string("原单位"), "to": string("目标单位")}, "value", "from", "to"),
)
def convert_unit(ctx: ToolContext, args: dict) -> ToolOutcome:
    value = arg_float(args, "value")
    src, dst = arg_str(args, "from"), arg_str(args, "to")
    if value is None:
        raise ToolProblem("算不了：缺数值", "算不了")
    if src is None:
        raise ToolProblem("算不了：缺原单位", "算不了")
    if dst is None:
        raise ToolProblem("算不了：缺目标单位", "算不了")
    try:
        v = unitcalc.convert(value, src, dst)
    except unitcalc.CalcError as e:
        raise ToolProblem(f"算不了：{e}", "算不了") from None
    with ctx.conv.lock:
        ctx.conv.turn.computed.extend([value, v, round(v, 4), round(v, 2)])
    text = f"{unitcalc.fmt(value)} {src} = {unitcalc.fmt(v)} {dst}"
    return ToolOutcome(text=text, detail=f"{unitcalc.fmt(value)} {src} → {dst}", summary=f"= {unitcalc.fmt(v)} {dst}",
                       computed=[value, v, round(v, 4), round(v, 2)])
