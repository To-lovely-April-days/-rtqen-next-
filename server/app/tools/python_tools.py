"""运行代码（run_python）：在隔离容器里跑 Python 做计算、出图、做文件、建三维模型。照搬老系统的说明和规矩。

- 代码在 deploy/sandbox 的容器里跑（不能上网、碰不到数据库和别的文件），每次都是全新的环境。
- 报错了系统先自己改了再跑（最多 ``assistant.sandbox_auto_fix`` 次，默认 2），改好了才交出去。
- 写到 out/ 的文件检查过了才交给用户（见 ``files.deliver_files``）；三维模型（STEP）、外形图（DXF）也是这条路。
- 不让同一段代码跑了又跑：一模一样的不再运行；同一段改着重跑还是没做成的有兜底的次数。
"""
from __future__ import annotations

from typing import Any

from app.core import runtime_config
from app.tools import files, made, services
from app.tools.base import ToolContext, ToolOutcome, arg_str, obj, string, tool
from app.tools.blocks import clip, numbers

_DESCRIPTION = (
    "在隔离环境里运行 Python 代码做计算：工程计算、物性、数据统计，算出来的曲线用 matplotlib 画（图会显示给用户；中文字体已经配好，不用设 font；"
    "现成数据的图表、流程图这类用 show_block，不用代码画）。可用 numpy、scipy、pandas，以及化工计算库：fluids（管道压降、调节阀 Kv、安全阀 API 520、泵）、"
    "ht（换热、LMTD、夹套传热）、CoolProp 和 thermo / chemicals（物性、7 万多种化学品）、cantera（化学平衡、反应）。不能上网。用 print 输出结果，写明单位。"
    "\n每次运行都是全新的环境：上一次的变量、out/ 里的文件都不在了。所以一段代码里一口气做完（算、出文件都在这一次），出错了把整段改好重跑；"
    "不要另跑一段去读、去检查之前做的文件（会报找不到），做好的文件系统会自动检查。运行前自己过一遍常见错：openpyxl 的 cell(row, column) 两个都是从 1 开始的数字，"
    "按字母定位用 ws[\"A1\"]；路径都用 out/ 开头。"
    "代码和中间输出默认收起来不给用户看，用户只看你在回答里写的结果，所以关键数字要写进回答。"
    "\n三维模型（什么设备、零件都可以建）：先翻看技能「三维模型和外形图」，按这台设备实物的样子，自己用 cadquery 把每个零件画出来、摆到位"
    "（每台设备都不一样，不要每次拿同一套形状去拼；电机、泵、阀门这些外购件也画出它自己的外形），交给 htcad.build(名称, {零件名: 零件}) 检查并导出 STEP"
    "（它会指出悬空、埋住、坏掉的零件，照着改好再交；穿过别的零件的地方它会自动开孔，并列出每个零件的最薄处、孔径、谁挨着谁，对照着看一遍再回答）；"
    "不要什么都套成「筒体加椭圆封头加三条腿」。普通立式容器要 DXF 外形图时用 htcad.vessel。"
    "管道仪表图、工艺流程图不要用代码画（用户要 CAD 图纸也一样）：用 show_block 的 pid / pfd，卡片上能直接下载 DXF。"
    "\n做文件（Excel、Word、PPT、PDF 里后台开了的几种；openpyxl、python-docx、python-pptx、pypdf、reportlab；Word 修订和批注、PDF 水印用 htfiles）："
    "先翻看对应的做文件技能。把文件写到 out/ 目录（如 out/30L加氢釜报价单.xlsx，文件名写清楚是什么），一次最多 3 个。"
    "要用本对话的附件就把文件名写进 inputs，代码里从 in/ 读（只读，改完另存到 out/）。"
    "系统会检查做好的文件（Excel 会重算公式），过了才交给用户；没过会告诉你哪里错，改了再跑。"
)


def _memo(ctx: ToolContext) -> dict[str, Any]:
    m = ctx.conv.turn.memo
    m.setdefault("py_seen", set())          # 跑过的代码（去掉空白后的全文）
    m.setdefault("py_stuck", [])            # 没做成的那几次，各自有内容的行
    m.setdefault("py_done", [])             # 交出了文件的那几次：(有内容的行, 文件名)
    m.setdefault("py_outputs", set())       # 打印过的内容
    return m


@tool(
    "run_python", label="运行计算",
    description=_DESCRIPTION,
    schema=obj({
        "code": string("完整的 Python 代码"),
        "inputs": {"type": "array", "maxItems": 3, "items": {"type": "string"},
                   "description": "要放进 in/ 的附件文件名（做文件、改客户文件时用；不用就不填）"},
    }, "code"),
    config_key="run_python", slow=True, private=("code", "inputs"),
)
def run_python(ctx: ToolContext, args: dict) -> ToolOutcome:
    code = arg_str(args, "code") or ""
    if not code:
        return ToolOutcome("没有代码。", summary="没有代码")
    back = made.hand_drawn_diagram(code)
    if back is not None:
        return ToolOutcome(back, summary="改用管道仪表图卡片出图")

    memo = _memo(ctx)
    code_key = made.squash(code)
    if code_key in memo["py_seen"]:
        return ToolOutcome("这段代码和这次回答里已经运行过的一模一样，结果不会变，没有再运行。用上一次的结果直接写回答。",
                           summary="和刚才的一样，没有再运行", empty=True)
    lines = made.code_lines(code)
    stuck = sum(1 for x in memo["py_stuck"] if made.same_job(x, lines))
    if stuck >= made.MAX_RUNS:
        return ToolOutcome(f"这段代码已经改着运行了 {stuck} 次都没做成，没有再运行。不要再改了重跑：用已经得到的结果写回答，"
                           "没做成的在回答里如实告诉用户原因，请用户下一句再提。", summary="重跑太多次，没有再运行", empty=True)
    seen_files = files.files_made(ctx)
    done_file = next((f for done_lines, names in memo["py_done"] if made.same_job(done_lines, lines) for f in names
                      if int((seen_files.get(f.lower()) or {}).get("count") or 0) >= made.MAX_VERSIONS), None)
    if done_file is not None:
        return ToolOutcome(f"这段代码做的《{done_file}》这次回答里已经做了 {made.MAX_VERSIONS} 版，没有再运行（用户看到的是最后那一版）。"
                           "改了这么多版还不对，再重做也一样：还没解决的在回答里如实写出来。现在直接写回答。",
                           summary="已经改过好几版，没有再运行", empty=True)

    url = services.sandbox_url(ctx.db)
    timeout = services.sandbox_timeout(ctx.db)
    # 要用的附件：只读副本放进 in/（做文件、改客户文件时用）
    inputs: list[services.SandFile] = []
    wanted = args.get("inputs") if isinstance(args.get("inputs"), list) else []
    names = list(dict.fromkeys(str(x).strip() for x in wanted if x is not None and str(x).strip()))[:3]
    if names:
        attachments = files.list_attachments(ctx)
        for n in names:
            att = files.find_attachment(attachments, n)
            if att is None:
                return ToolOutcome(f"本对话里没有叫「{n}」的附件。", summary="找不到附件", detail=n)
            inputs.append(services.SandFile(att.name, files.read_bytes(ctx, att.id)))

    tries: list[dict[str, Any]] = []        # 自动改之前出错的那几次（卡片里点开能看）
    fixes: list[str] = []
    max_fix = services.clamp(runtime_config.get_int(ctx.db, services.CONFIG_SANDBOX_AUTO_FIX, 2), 0, 5)
    ctx.progress(0, None, "正在运行代码")
    try:
        r = services.sandbox_run(url, code, timeout, inputs)
        # 报错了：系统先自己改了再跑，不回到助手那一轮；改好了才交出去，改不了就照常把报错交给助手
        for _ in range(max_fix):
            if not made.worth_fixing(r.error):
                break
            try:
                reply = services.model_chat(ctx.db, made.CODE_FIX_PROMPT, made.fix_input(code, r.error or "", r.stdout),
                                            max_tokens=4000, seconds=120)
            except services.ModelDown:
                break
            nxt = made.apply_fix(code, reply)
            if nxt is None:
                break
            tries.append({"code": code, "error": clip(r.error or "", 3000), "seconds": r.seconds})
            fixes.append(made.fix_diff(code, nxt))
            code = nxt
            ctx.progress(len(fixes), None, f"出错了，系统改了重跑（第 {len(fixes)} 次）")
            r = services.sandbox_run(url, code, timeout, inputs)
    except services.ServiceDown:
        return ToolOutcome("计算环境现在连不上，这次没法运行代码。可以改用 calculate / convert_unit 做简单计算。",
                           summary="计算环境不可用", failed=True)

    computed = numbers(r.stdout)[:200]
    with ctx.conv.lock:
        ctx.conv.turn.computed.extend(computed)
    memo["py_seen"].add(code_key)
    memo["py_seen"].add(made.squash(code))          # 系统自动改过的那一版也记上
    # 没出文件、没出图、打印的内容和之前某次一模一样：这一遍白跑了，不再多显示一张卡
    same_output = False
    if r.error is None and not r.images and not r.files and r.stdout.strip():
        out_key = made.squash(r.stdout)
        same_output = out_key in memo["py_outputs"]
        memo["py_outputs"].add(out_key)
    cards: list[dict[str, Any]] = []
    if not same_output:
        cards.append({"kind": "calc", "code": code, "stdout": clip(r.stdout, 8000),
                      "error": clip(r.error, 3000) if r.error is not None else None,
                      "images": r.images, "seconds": r.seconds, "attempts": tries or None})

    text: list[str] = []
    if fixes:
        text.append(f"（这段代码跑出错后，系统自动改了 {len(fixes)} 次重跑，下面是改过之后的结果；以后再写这段代码用改过的写法。改动：）")
        text.append(clip("\n".join(fixes), 800))
    if r.stdout:
        text += ["输出：", clip(r.stdout, 6000)]
    if r.error is not None:
        text += ["出错：", clip(r.error, 2000), "（改好后把整段代码重新跑一遍：每次都是全新环境，上次的变量和文件都不在了。）"]
    if r.images:
        text.append(f"（生成了 {len(r.images)} 张图，已显示给用户）")
    # 做好的文件：检查过了才交给用户
    file_text, done, failed, file_cards = files.deliver_files(ctx, r)
    cards.extend(file_cards)
    body = "".join(t + "\n" for t in text) + file_text
    if same_output:
        body += "（这次的输出和之前那次运行一模一样，没有新结果。不要再运行了，直接写回答。）\n"
    # 记一笔：交出文件了的记它交了哪几个；没做成的（报错、文件检查没过、该出文件没出、输出和上次一样）记进重跑次数，快到次数时提前说
    if done:
        memo["py_done"].append((lines, done))
    elif r.error is not None or failed or same_output or made.writes_file(code):
        memo["py_stuck"].append(lines)
        if stuck + 1 >= made.MAX_RUNS:
            body += f"（这段代码已经改着运行了 {stuck + 1} 次都没做成，不能再运行了。用已经得到的结果写回答，没做成的在回答里如实告诉用户原因。）\n"
        elif stuck + 2 == made.MAX_RUNS:
            body += (f"（这段代码已经改着运行了 {stuck + 1} 次都没做成，最多还能再运行 1 次：最后一次要把结果交出来（做三维模型的加 force=True 导出文件），"
                     "然后直接写回答，没解决的问题在回答里告诉用户。）\n")
    if not body:
        body = "运行完了，但没有输出。要用 print 把结果打印出来。"

    if names:                               # 拿附件算的、做的：后台看别人的回答时按这个记号不给看
        for c in cards:
            c["fromFiles"] = True
    if done or failed:
        both = done + failed
        result = (f"{len(done)} 个文件 · 检查通过" if not failed else "检查没过" if not done
                  else f"{len(done)} 个通过，{len(failed)} 个没过")
        return ToolOutcome(body, summary=result, detail="生成 " + "、".join(both), cards=cards, computed=computed,
                           failed=not done, label="做文件")
    first_line = next((ln for ln in code.split("\n") if ln.strip() and not ln.lstrip().startswith(("import", "from "))), "Python")
    took = f"{round(r.seconds, 1):g} 秒"
    result = "出错了" if r.error is not None else (f"{took} · 自动改好" if fixes else took)
    return ToolOutcome(body, summary=result, detail=clip(first_line, 80), cards=cards, computed=computed)
