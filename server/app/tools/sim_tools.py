"""流程模拟（process_sim）：用 DWSIM 做稳态流程模拟，出流程图（我们的组件）和结果卡。照搬老系统 ProcessSimAsync。

描述有问题、没收敛：原话交给模型改；改了 3 次还不行就让它停下来问人。
"""
from __future__ import annotations

from typing import Any

from app.core import runtime_config
from app.core.audit import write_audit
from app.tools import blocks, files, services, sim
from app.tools.base import ToolContext, ToolOutcome, ToolProblem, obj, string, tool
from app.tools.blocks import clip

_DESCRIPTION = """
用 DWSIM 做稳态流程模拟（物料和热量衡算、闪蒸、反应器出口、换热负荷、泵和压缩机功率）。先翻看技能「流程模拟（DWSIM）」。
每次都整个流程重算（改条件就改描述再调一次）。单位：温度 ℃、压力 MPa（表压）、质量流量 kg/h、摩尔流量 kmol/h、热负荷 kW、压降 MPa。
compounds 用 DWSIM 的英文名（Water、Methanol、Ethanol、Hydrogen、Nitrogen、Oxygen、Carbon dioxide、Benzene、Toluene、Cyclohexane、Methane、Acetone……）。
feeds：[{id:"1", label:"苯进料", T:25, P:3.0, mass:10（或 mole:0.448）, comp:{"Benzene":1}（质量分率）}]
units：[{id:"R-101", type, label, in:["物流号"], out:["物流号"], 设定}]，type 和设定：
  Mixer（in 2–6 股）· Splitter（out 2–3 股，ratio:[0.3,0.7]）· Heater / Cooler（T_out 或 duty 或 vf_out，可加 dP）
  Pump / Compressor（P_out 或 dP，可加 efficiency %）· Valve（P_out 或 dP）· Vessel 闪蒸罐（out 第 1 股气相、第 2 股液相）
  ConversionReactor 转化反应器（T_out，或 mode:"adiabatic"/"isothermal"；out 第 1 股气相、第 2 股液相）
reactions（有转化反应器时）：[{name, stoich:{"Benzene":-1,"Hydrogen":-3,"Cyclohexane":1}, base:"Benzene", conversion:99, phase:"Mixture"}]
不支持循环（回流、循环气）和精馏塔。
"""

_BAD_NAME = set('\\/:*?"<>|')


@tool(
    "process_sim", label="流程模拟",
    description=_DESCRIPTION,
    schema=obj({
        "title": string("流程名，如「苯加氢中试」"),
        "compounds": {"type": "array", "items": {"type": "string"}},
        "package": string("物性方法：Peng-Robinson (PR)、Soave-Redlich-Kwong (SRK)、NRTL、UNIQUAC、Raoult's Law、Steam Tables (IAPWS-IF97)"),
        "feeds": {"type": "array", "items": {"type": "object"}},
        "units": {"type": "array", "items": {"type": "object"}},
        "reactions": {"type": "array", "items": {"type": "object"}},
    }, "compounds", "package", "feeds", "units"),
    config_key="process_sim", slow=True,
)
def process_sim(ctx: ToolContext, args: dict) -> ToolOutcome:
    spec, errors = sim.parse(args)
    title = spec.title if spec is not None else (str(args.get("title") or "").strip() or "流程模拟")
    memo = ctx.conv.turn.memo

    def again() -> str:
        memo["sim_fails"] = int(memo.get("sim_fails") or 0) + 1
        if memo["sim_fails"] >= 3:
            return "已经改了 3 次还没算出来，不要再试了：告诉用户卡在哪、缺什么数据或需要怎么简化。"
        return "按上面的问题改好流程描述，再调一次 process_sim。"

    if spec is None:
        return ToolOutcome("流程描述有问题：\n- " + "\n- ".join(errors) + "\n" + again(), summary="描述有问题", detail=title, failed=True)
    files_dir = runtime_config.get_str(ctx.db, services.CONFIG_DWSIM_FILES_DIR, services.DEFAULT_DWSIM_FILES_DIR)
    r = sim.run(spec, services.dwsim_url(ctx.db), files_dir, progress=lambda what: ctx.progress(0, None, what))
    if not r.ok:
        if r.unavailable:
            return ToolOutcome(f"{r.problem}。这次没法做流程模拟，用估算回答并说明没能模拟。", summary="服务连不上", detail=title, failed=True)
        return ToolOutcome(f"DWSIM 没算出来：{r.problem}\n{again()}", summary="没算出来", detail=title, failed=True)

    card: dict[str, Any] = dict(r.card or {})
    name = "".join("_" if (ch in _BAD_NAME or ord(ch) < 32) else ch for ch in title)[:60]

    def keep(data: bytes | None, ext: str, record: bool) -> str | None:
        if not data:
            return None
        try:
            return files.save_made(ctx, f"{name}.{ext}", data, ext, record=record).url
        except ToolProblem:
            return None

    card["fileUrl"] = keep(r.file, "dwxmz", True)
    card["imageUrl"] = keep(r.image, "png", False)      # DWSIM 的原图不算「之前出的图」（画图改图按文件名找图时不该找到它）

    # 我们自己的流程图（标准图例、物料衡算照旧核对），和 DWSIM 的原图一起给
    pfd = r.pfd or {}
    checks: list[str] = []
    blocks.chem_checks("pfd", pfd, checks)
    block = {"kind": "block", "block": "pfd", "title": clip(title, 60), "note": f"DWSIM 计算 · 物性方法 {spec.package}", "data": pfd,
             "draft": ctx.call_id, "replaces": None}
    with ctx.conv.lock:
        ctx.conv.turn.computed.extend(r.numbers)
    memo["sim_fails"] = 0
    ctx.db.commit()
    write_audit("qa.process_sim", user=ctx.me, target_type="qa_session", target_id=str(ctx.session_id),
                detail={"title": title, "units": len(spec.units), "streams": len(card.get("streams") or [])})
    return ToolOutcome(r.text, summary=f"收敛 · {card.get('seconds')} 秒", detail=f"{title} · {len(spec.units)} 台设备",
                       cards=[block, card], computed=r.numbers)
