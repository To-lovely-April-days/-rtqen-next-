"""首页「为你推荐」的方向目录（老系统 DiscoverController.Catalog）。
「查机理」一栏照设计稿；其余几栏是按同样的粒度补的。每个方向：属于哪一栏、哪一组，名字，去论文库查的英文关键词。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Topic:
    tab: str
    group: str
    name: str
    query: str


CATALOG: tuple[Topic, ...] = tuple(Topic(*t) for t in (
    ("查机理", "反应与催化机理", "动力学", "reaction kinetics chemical reactor"),
    ("查机理", "反应与催化机理", "失活", "catalyst deactivation"),
    ("查机理", "反应与催化机理", "副反应路径", "side reaction pathway selectivity"),
    ("查机理", "反应与催化机理", "催化剂匹配", "catalyst screening selection"),
    ("查机理", "传递与分离原理", "传热/传质限制", "heat and mass transfer limitation reactor"),
    ("查机理", "传递与分离原理", "塔器水力学", "distillation column tray hydraulics"),
    ("查机理", "传递与分离原理", "膜/吸附/萃取机理", "membrane adsorption extraction separation mechanism"),
    ("查机理", "设备失效机理", "腐蚀", "corrosion chemical process equipment"),
    ("查机理", "设备失效机理", "疲劳", "fatigue failure pressure vessel"),
    ("查机理", "设备失效机理", "蠕变", "creep high temperature equipment"),
    ("查机理", "设备失效机理", "冲蚀", "erosion pipeline elbow"),
    ("查机理", "设备失效机理", "密封失效", "mechanical seal failure"),
    ("查机理", "标准与规程条款", "GB/HG/API/ASME", "pressure vessel design code ASME API"),
    ("查机理", "标准与规程条款", "内部操作规程", "standard operating procedure process safety"),
    ("查机理", "标准与规程条款", "安全联锁逻辑", "safety instrumented system interlock"),

    ("算参数", "物性与热力学", "物性估算", "thermophysical property estimation"),
    ("算参数", "物性与热力学", "相平衡", "vapor liquid equilibrium"),
    ("算参数", "物性与热力学", "反应热", "reaction enthalpy calorimetry"),
    ("算参数", "反应器与换热", "反应器设计", "chemical reactor design scale-up"),
    ("算参数", "反应器与换热", "换热计算", "heat exchanger design"),
    ("算参数", "反应器与换热", "搅拌混合", "stirred tank mixing"),
    ("算参数", "流体与管道", "管道压降", "pipe pressure drop two-phase flow"),
    ("算参数", "流体与管道", "泵与压缩机", "centrifugal pump compressor performance"),
    ("算参数", "流体与管道", "安全泄放", "pressure relief valve sizing"),

    ("诊异常", "工艺异常", "飞温失控", "thermal runaway reaction"),
    ("诊异常", "工艺异常", "转化率下降", "conversion decline catalyst reactor"),
    ("诊异常", "工艺异常", "堵塞结焦", "fouling coking"),
    ("诊异常", "设备异常", "泄漏", "leak detection chemical plant"),
    ("诊异常", "设备异常", "振动", "vibration fault diagnosis rotating machinery"),
    ("诊异常", "设备异常", "仪表故障", "sensor fault detection process"),

    ("优运行", "能耗与收率", "节能降耗", "energy saving chemical process"),
    ("优运行", "能耗与收率", "热集成", "heat integration pinch analysis"),
    ("优运行", "能耗与收率", "收率提升", "yield improvement process optimization"),
    ("优运行", "控制与调度", "先进控制", "model predictive control chemical process"),
    ("优运行", "控制与调度", "软测量", "soft sensor chemical process"),
    ("优运行", "控制与调度", "生产排产", "production scheduling chemical plant"),

    ("出文件", "设计文件", "工艺包", "process design basis"),
    ("出文件", "设计文件", "HAZOP分析", "HAZOP analysis"),
    ("出文件", "设计文件", "设备选型", "equipment selection chemical plant"),
    ("出文件", "设计文件", "安全评价", "process safety risk assessment"),
))

TABS: tuple[str, ...] = ("查机理", "算参数", "诊异常", "优运行", "出文件")
NAMES: frozenset[str] = frozenset(t.name for t in CATALOG)


def tree() -> list[dict]:
    """方向目录，按栏、组排好。"""
    out = []
    for tab in TABS:
        groups: dict[str, list[str]] = {}
        for t in CATALOG:
            if t.tab == tab:
                groups.setdefault(t.group, []).append(t.name)
        out.append({"name": tab, "groups": [{"name": g, "tags": tags} for g, tags in groups.items()]})
    return out
