"""助手的计算工具：四则运算和常用工程单位换算（照搬老系统 UnitCalc.cs）。

模型心算容易错（尤其 mbar 和 MPa 差四个数量级），数字一律交给这里算。只做通用数学和单位，不含任何业务规则。
算不了的一律抛 ``CalcError``（老系统的 FormatException）。
"""
from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal


class CalcError(ValueError):
    """式子看不懂、单位不认识、结果不是有限数。"""


# ── 四则运算 ─────────────────────────────────────────

_NORMALIZE = str.maketrans({"（": "(", "）": ")", "×": "*", "÷": "/", "－": "-", "＋": "+", "，": ","})
_NUMBER = re.compile(r"\d*\.?\d+([eE][-+]?\d+)?")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _round_away(value: float, digits: int = 0) -> float:
    """四舍五入，逢五远离零（C# 的 MidpointRounding.AwayFromZero）。"""
    if math.isnan(value) or math.isinf(value):
        return value
    digits = max(0, min(15, digits))
    q = Decimal(1).scaleb(-digits)
    return float(Decimal(repr(value)).quantize(q, rounding=ROUND_HALF_UP))


class _Parser:
    def __init__(self, s: str) -> None:
        self.s = s
        self.i = 0

    @property
    def end(self) -> bool:
        return self.i >= len(self.s)

    @property
    def rest(self) -> str:
        return self.s[self.i:]

    def skip_ws(self) -> None:
        while self.i < len(self.s) and self.s[self.i].isspace():
            self.i += 1

    def eat(self, c: str) -> bool:
        self.skip_ws()
        if self.i < len(self.s) and self.s[self.i] == c:
            self.i += 1
            return True
        return False

    def expr(self) -> float:
        v = self.term()
        while True:
            if self.eat("+"):
                v += self.term()
            elif self.eat("-"):
                v -= self.term()
            else:
                return v

    def term(self) -> float:
        v = self.power()
        while True:
            if self.eat("*"):
                v *= self.power()
            elif self.eat("/"):
                d = self.power()
                # C# 的浮点除零得无穷大，最后统一报「不是有限数」
                v = v / d if d != 0 else (math.nan if v == 0 else math.copysign(math.inf, v))
            else:
                return v

    def power(self) -> float:
        b = self.unary()
        if self.eat("^"):
            e = self.power()  # 右结合
            try:
                r = math.pow(b, e)
            except (OverflowError, ValueError):
                return math.nan
            return r
        return b

    def unary(self) -> float:
        if self.eat("-"):
            return -self.unary()
        if self.eat("+"):
            return self.unary()
        return self.atom()

    def atom(self) -> float:
        self.skip_ws()
        if self.eat("("):
            v = self.expr()
            if not self.eat(")"):
                raise CalcError("括号没配对")
            return v
        s, i = self.s, self.i
        if i < len(s) and (s[i].isdigit() or s[i] == "."):
            m = _NUMBER.match(s, i)
            if not m:
                raise CalcError(f"看不懂的位置：{self.rest}")
            self.i = m.end()
            return float(m.group(0))
        m = _NAME.match(s, i)
        if m:
            self.i = m.end()
            name = m.group(0).lower()
            if name == "pi":
                return math.pi
            if name == "e":
                return math.e
            if not self.eat("("):
                raise CalcError(f"不认识的名字：{m.group(0)}")
            args = [self.expr()]
            while self.eat(","):
                args.append(self.expr())
            if not self.eat(")"):
                raise CalcError("函数括号没配对")
            return _call(name, m.group(0), args)
        raise CalcError(f"看不懂的位置：{self.rest}")


def _call(name: str, shown: str, args: list[float]) -> float:
    a = args[0]
    try:
        if name == "sqrt":
            return math.sqrt(a) if a >= 0 else math.nan
        if name == "abs":
            return abs(a)
        if name == "ln":
            return math.log(a) if a > 0 else (-math.inf if a == 0 else math.nan)
        if name in ("log10", "log"):
            return math.log10(a) if a > 0 else (-math.inf if a == 0 else math.nan)
        if name == "exp":
            return math.exp(a)
        if name == "round":
            return _round_away(a, int(args[1]) if len(args) > 1 else 0)
        if name == "min":
            return min(args)
        if name == "max":
            return max(args)
    except OverflowError:
        return math.inf
    raise CalcError(f"不支持的函数：{shown}")


def evaluate(expression: str) -> float:
    """算一个表达式：+ - * / ^ 括号、小数、科学计数法、sqrt/abs/ln/log10/exp/round/min/max/pi。"""
    text = (expression or "").translate(_NORMALIZE).replace("**", "^")
    p = _Parser(text)
    try:
        v = p.expr()
    except RecursionError:
        raise CalcError("式子嵌套太深") from None
    p.skip_ws()
    if not p.end:
        raise CalcError(f"看不懂的位置：{p.rest}")
    if math.isnan(v) or math.isinf(v):
        raise CalcError("结果不是有限数（除零或超出范围）")
    return v


# ── 单位换算 ─────────────────────────────────────────

_P, _V, _M, _L, _T, _PW, _E, _A, _FLOW, _MFLOW, _SPEED, _VIS = (
    "pressure", "volume", "mass", "length", "time", "power", "energy", "area", "flow", "massflow", "speed", "viscosity")

# 单位 → (量纲, 换成该量纲基准单位的倍数)。温度另算（有零点偏移）。单位名不分大小写（和老系统一样）。
_UNITS: dict[str, tuple[str, float]] = {}


def _add(dim: str, factor: float, *names: str) -> None:
    for n in names:
        _UNITS[n.lower()] = (dim, factor)


# 压力（基准 Pa）。表压/绝压不在这里区分：换算只管数值，口径由调用方说明
_add(_P, 1, "Pa", "帕")
_add(_P, 1e3, "kPa", "千帕")
_add(_P, 1e6, "MPa", "兆帕")
_add(_P, 1e5, "bar", "巴")
_add(_P, 100, "mbar", "毫巴", "hPa")
_add(_P, 101325, "atm", "标准大气压")
_add(_P, 6894.757293168, "psi")
_add(_P, 133.322387415, "mmHg", "Torr", "托")
_add(_P, 98066.5, "kgf/cm2", "kgf/cm²", "at")
_add(_P, 9.80665, "mmH2O", "mmWC")
# 体积（基准 L）
_add(_V, 1, "L", "l", "升")
_add(_V, 1e-3, "mL", "ml", "毫升")
_add(_V, 1e3, "m3", "m³", "立方米", "方")
_add(_V, 1e-3, "cm3", "cm³", "cc")
_add(_V, 3.785411784, "gal", "USgal")
# 质量（基准 kg）
_add(_M, 1, "kg", "公斤", "千克")
_add(_M, 1e-3, "g", "克")
_add(_M, 1e3, "t", "吨")
_add(_M, 0.45359237, "lb")
# 长度（基准 m）
_add(_L, 1, "m", "米")
_add(_L, 1e-3, "mm", "毫米")
_add(_L, 1e-2, "cm", "厘米")
_add(_L, 0.0254, "in", "inch", "英寸")
_add(_L, 0.3048, "ft")
# 时间（基准 s）
_add(_T, 1, "s", "sec", "秒")
_add(_T, 60, "min", "分钟")
_add(_T, 3600, "h", "hr", "小时")
_add(_T, 86400, "d", "day", "天")
# 功率（基准 W）、能量（基准 J）、面积（基准 m²）
_add(_PW, 1, "W", "瓦")
_add(_PW, 1e3, "kW", "千瓦")
_add(_PW, 745.69987158, "hp")
_add(_E, 1, "J")
_add(_E, 1e3, "kJ")
_add(_E, 3.6e6, "kWh", "度")
_add(_E, 4.184e3, "kcal")
_add(_A, 1, "m2", "m²", "平方米")
_add(_A, 1e-4, "cm2", "cm²")
_add(_A, 1e-6, "mm2", "mm²")
# 黏度（基准 Pa·s）
_add(_VIS, 1, "Pa·s", "Pa.s", "Pas")
_add(_VIS, 1e-3, "mPa·s", "mPa.s", "cP", "cp")

_TEMP_NAMES = {n.lower() for n in ("C", "°C", "℃", "摄氏度", "K", "开", "F", "°F", "℉")}
_KELVIN = {"K", "开"}
_FAHRENHEIT = {"F", "°F", "℉"}


def _is_temp(unit: str) -> bool:
    return unit.replace(" ", "").lower() in _TEMP_NAMES


def _to_kelvin(v: float, unit: str) -> float:
    u = unit.replace(" ", "").upper()
    if u in _KELVIN:
        return v
    if u in _FAHRENHEIT:
        return (v - 32) * 5 / 9 + 273.15
    return v + 273.15


def _from_kelvin(k: float, unit: str) -> float:
    u = unit.replace(" ", "").upper()
    if u in _KELVIN:
        return k
    if u in _FAHRENHEIT:
        return (k - 273.15) * 9 / 5 + 32
    return k - 273.15


def _resolve(unit: str) -> tuple[str, float]:
    u = unit.replace(" ", "").lower()
    hit = _UNITS.get(u)
    if hit:
        return hit
    # 复合：A/B，A 是体积/质量/长度，B 是时间
    slash = u.find("/")
    if slash > 0:
        top, bottom = _UNITS.get(u[:slash]), _UNITS.get(u[slash + 1:])
        if top and bottom and bottom[0] == _T:
            dim = {_V: _FLOW, _M: _MFLOW, _L: _SPEED}.get(top[0])
            if dim is None:
                raise CalcError(f"不认识的单位：{unit}")
            return dim, top[1] / bottom[1]
    raise CalcError(f"不认识的单位：{unit}")


def convert(value: float, from_unit: str, to_unit: str) -> float:
    """换算：value 从 from_unit 换到 to_unit。支持复合流量单位（L/h、m3/h、mL/min、kg/h、m/s）。"""
    f, t = (from_unit or "").strip(), (to_unit or "").strip()
    if _is_temp(f) or _is_temp(t):
        if not (_is_temp(f) and _is_temp(t)):
            raise CalcError(f"「{f}」和「{t}」不是同一类量")
        return _from_kelvin(_to_kelvin(value, f), t)
    df, ff = _resolve(f)
    dt, ft = _resolve(t)
    if df != dt:
        raise CalcError(f"「{f}」和「{t}」不是同一类量")
    return value * ff / ft


def fmt(v: float) -> str:
    """给人看的数字：去掉浮点尾巴，太大太小用科学计数法（老系统 UnitCalc.Format）。"""
    if v == 0:
        return "0"
    a = abs(v)
    if a >= 1e9 or a < 1e-6:
        mantissa, exp = f"{v:.6E}".split("E")
        mantissa = mantissa.rstrip("0").rstrip(".") if "." in mantissa else mantissa
        e = int(exp)
        return f"{mantissa}E{'+' if e >= 0 else '-'}{abs(e)}"
    text = f"{_round_away(v, 8):.8f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text
