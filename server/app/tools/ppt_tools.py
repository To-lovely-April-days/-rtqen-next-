"""做 PPT（make_ppt）：模型把每页内容写好交过来，系统逐页设计（或套主题、套模板）、检查、每页转图，过了才出文件卡。

照搬老系统 MakePptAsync 的流程和说明；干活的过程在 ``ppt.py``。
"""
from __future__ import annotations

import copy
from typing import Any

from app.tools import files, live, made, ppt, services
from app.tools.base import ToolContext, ToolOutcome, ToolProblem, arg_str, obj, string, tool

_PAGE = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": list(ppt.TYPES)},
        "title": string("这一页的标题，12 个字以内"),
        "subtitle": string("副标题（封面、过渡页、结尾用）"),
        "bullets": {"type": "array", "items": string("一条要点，30 字以内"), "maxItems": 7},
        "items": {"type": "array", "maxItems": 8,
                  "items": {"type": "object", "properties": {"title": string("小标题，8 字以内"), "text": string("说明，30 字以内")}}},
        "numbers": {"type": "array", "maxItems": 6,
                    "items": {"type": "object", "properties": {"value": string("数字带单位，如 10 MPa"), "label": string("这是什么，如 设计压力")}}},
        "rows": {"type": "array", "items": {"type": "array", "items": string("单元格")}},
        "image": string("图文页放的图：对话附件里图片的文件名（没有图就别用 img，改用 list）"),
    },
    "required": ["type"],
}

_DESCRIPTION = (
    "做一份 PPT 文件（.pptx），检查过才交给用户，文件卡上能看每一页。先把内容查清楚、数字有出处，再一页一页写好交过来。"
    "每一页的版式和图示由系统按你写的内容逐页设计（要几分钟，调一次就行，等它做完），标题、页脚、页码系统统一加。"
    "页面类型：cover 封面（title、subtitle）；toc 目录（items 只写 title）；section 过渡页（title、subtitle）；list 要点（bullets）；"
    "items 几栏（items 2–6 栏，每栏 title + text）；num 大数字（numbers 2–4 个）；table 表格（rows，第一行表头，最多 8 行 5 列）；"
    "img 图文（bullets，可选 image）；end 结尾（title 默认「谢谢」，subtitle 写公司名）。"
    "换配色重做：redo 写上一份的文件名、colors 写新配色，pages 不用再给。"
    "\n做 PPT 文件就用这个工具（不要用 run_python 写 python-pptx）。10 分钟的汇报 8–12 页，一页一个意思；标题 12 字以内，要点每条 30 字以内；"
    "数字、参数、案例都要先查到出处，价格和承诺类内容提醒员工发给客户前核对。"
    "页面上只会出现你写在 pages 里的字，所以每页要写全、写准：不要指望系统替你补内容。"
    "用户没指定模板就不写 template（用「自由设计」）；「RTQEN 靛蓝」「深海蓝」「石墨橙」这三套是固定版式的自带主题（几秒钟做完），用户嫌慢或点名才写进 template。"
)


@tool(
    "make_ppt", label="做 PPT",
    description=_DESCRIPTION,
    schema=obj({
        "file_name": string("文件名，如「30L加氢釜方案」"),
        "template": string("一般不用写；用户点名要某套模板或自带主题时才写它的名字"),
        "colors": string("配色：深海蓝（默认，工业、技术交流）/ 靛蓝（给客户的方案、报价）/ 石墨橙（内部汇报）"),
        "pages": {"type": "array", "items": _PAGE, "maxItems": ppt.MAX_PAGES},
        "redo": string("换配色重做时：上一份 PPT 的文件名"),
    }),
    config_key="make_ppt", slow=True, private=("pages",),
)
def make_ppt(ctx: ToolContext, args: dict) -> ToolOutcome:
    all_templates = ppt.templates(ctx.db)
    fails = files.file_fails(ctx)
    if "pptx" not in files.file_kinds(ctx.db, ctx.me) or not all_templates:
        return ToolOutcome("现在不能做 PPT 文件（后台没开 PPT，或模板库里没有可用的模板）。在回答里直接给每页内容。",
                           summary="不能做", failed=True)
    if fails.get("pptx", 0) >= 3:
        return ToolOutcome("PPT 已经做了 3 次都没过检查，不要再试了：在回答里说明，并直接给每页内容。", summary="不再试", failed=True)

    pages_in: Any = args.get("pages")
    file_name = arg_str(args, "file_name")
    redo = arg_str(args, "redo")
    if not (isinstance(pages_in, list) and pages_in) and redo:
        redo_name = redo if redo.lower().endswith(".pptx") else redo + ".pptx"
        prev = [f for f in files.made_before(ctx, "pptx") if isinstance(f.info, dict)]
        bare = redo.replace(".pptx", "")
        hit = (next((f for f in prev if f.name == redo_name), None) or next((f for f in prev if bare in f.name), None)
               or (prev[0] if prev else None))
        spec = hit.info.get("spec") if hit is not None else None
        pages_in = copy.deepcopy(spec.get("pages")) if isinstance(spec, dict) else None
        if pages_in is None:
            return ToolOutcome(f"这个对话里找不到上一份 PPT《{redo}》的内容：把每页内容写在 pages 里再做。",
                               summary="找不到", detail=redo, failed=True)
        file_name = file_name or hit.name
    pages, errors = ppt.validate(pages_in)
    if pages is None:
        return ToolOutcome("每页内容有问题，改好再调 make_ppt：\n- " + "\n- ".join(errors), summary="内容有问题",
                           detail=file_name or "", failed=True)
    body = files.turn_body(ctx) or {}
    tpl = ppt.pick_template(all_templates, arg_str(args, "template"), str(body.get("pptTemplate") or "") or None)
    assert tpl is not None
    file_name = ppt.safe_file_name(file_name or str(pages[0].get("title") or ""), "方案")

    # 图文页引用的附件：放进 in/
    images: list[services.SandFile] = []
    attachments = files.list_attachments(ctx) if any(p.get("image") for p in pages) else []
    for p in pages:
        img_name = str(p.get("image") or "")
        if not img_name:
            continue
        att = files.find_attachment(attachments, img_name) if len(images) < 2 else None
        if att is None or not ppt.is_slide_image(att.name, att.mime):
            p.pop("image", None)
            continue
        ext = "." + att.name.rsplit(".", 1)[-1].lower() if "." in att.name else ""
        safe = f"img{len(images) + 1}{ext}"
        images.append(services.SandFile(safe, files.read_bytes(ctx, att.id)))
        p["image"] = "in/" + safe

    url = services.sandbox_url(ctx.db)
    timeout = services.sandbox_timeout(ctx.db)
    # 配色有时被写进了 template（「换成靛蓝」）
    palette = ppt.pick_palette(arg_str(args, "colors") or arg_str(args, "template"))
    data: bytes | None = None
    build_report: Any = None
    design: ppt.DesignResult | None = None
    design_note = ""
    later: list[dict[str, Any]] = []        # 没能马上发出去的事件，工具结束时一起发
    stem = file_name[:-5]
    total = len(pages)

    def show(item: ppt.Live) -> None:
        # 右侧实时看：画好一页送一页（界面按 id 认是哪一次做 PPT）
        payload = {"id": ctx.call_id, "file": file_name, "total": total, "page": item.page, "state": item.state,
                   "svg": item.svg, "titles": item.titles}
        if not live.emit(ctx, "ppt_live", payload):
            later.append({"kind": "ppt_live", "payload": payload})

    def progress(what: str) -> None:
        ctx.progress(0, None, f"{file_name} · 自由设计 · {what}")

    if tpl.kind == "design":
        # 模型逐页画、沙箱里检查、照报错改、导出。做不成就整份退回同一配色的自带主题（内容一样，版式固定）
        designer = ppt.Designer(url, timeout, services.model_asker(ctx.db), progress, show)
        design = designer.build(pages, stem, palette, images)
        data = design.file
        if data is None:
            back = next((t for t in all_templates if t.kind == "theme" and t.theme == palette.theme), None)
            if back is None or design.unavailable:
                if design.unavailable:
                    return ToolOutcome("计算环境连不上，这次没法做 PPT：在回答里直接给每页内容。", summary="计算环境不可用",
                                       detail=file_name, failed=True, events=later)
                return ToolOutcome(f"「自由设计」这次没做成（{design.error}）。template 换成别的模板再调一次 make_ppt（内容不变）。",
                                   summary="没做出来", detail=file_name, failed=True, events=later)
            progress(f"没做成，改用自带主题「{back.name}」")
            show(ppt.Live(0, "theme"))
            design_note = (f"这次「自由设计」没做成（{design.error}），改用了固定版式的自带主题「{back.name}」："
                           "在回答里照实说一句，不要为这个再调一次 make_ppt。\n")
            tpl, design = back, None
    if data is None:
        ctx.progress(0, None, f"{file_name} · 模板「{tpl.name}」")
        r = ppt.build_with_template(url, timeout, tpl, pages, file_name, images)
        if r.file is None:
            if r.unavailable:
                return ToolOutcome("计算环境连不上，这次没法做 PPT：在回答里直接给每页内容。", summary="计算环境不可用",
                                   detail=file_name, failed=True, events=later)
            return ToolOutcome(f"{r.error}\n检查每页内容（太长的拆页），或换一套模板再试。", summary="没做出来",
                               detail=file_name, failed=True, events=later)
        data, build_report = r.file, r.report

    problems = made.basic_problems(data, "pptx")
    info: dict[str, Any] | None = None
    if not problems:
        chk = services.office_check(ctx.db, file_name, data)
        if chk is not None:
            info = chk.info
            problems.extend(chk.problems)
    if design is not None:
        slides = design.slides
    else:
        slides = build_report.get("slides") if isinstance(build_report, dict) and isinstance(build_report.get("slides"), int) else 0
    if problems:
        n = fails["pptx"] = fails.get("pptx", 0) + 1
        return ToolOutcome(made.for_model_after_fail(file_name, problems, n), summary="检查没过", detail=file_name,
                           failed=True, events=later)

    meta = {"slides": slides,
            "template": {"id": tpl.id, "name": tpl.name, "license": tpl.license, "credit": tpl.credit},
            "spec": {"pages": pages}, "colors": palette.name if design is not None else None, "check": info}
    try:
        saved = files.save_made(ctx, file_name, data, "pptx", meta)
    except ToolProblem:
        return ToolOutcome(f"《{file_name}》做好了，但没能交给用户：存文件的地方现在用不了。在回答里如实说明，并直接给每页内容。",
                           summary="没存上", detail=file_name, failed=True, events=later)
    # 每页转图：文件卡上那一排预览（转不出来就只给下载）
    rendered = services.office_render(ctx.db, "deck.pptx", data, 640, 30)
    shots = files.save_page_images(ctx, saved, rendered[0]) if rendered is not None else []
    if design is not None:
        for_model, checks = ppt.design_report(design.slides, design.fallback, design.fixed_pages, palette.name)
    else:
        for_model, checks = ppt.template_report(build_report, tpl.name, tpl.credit is not None)
    for_model = design_note + for_model
    # 同一问里同名的 PPT 又做了一版（放不下拆页重做、自查后补了几页）：新的一版换掉上一版，回答里只留一张文件卡
    seen = files.files_made(ctx)
    replaces, version = made.new_version(seen, saved.name)
    how = f"逐页设计，配色「{palette.name}」" if design is not None else f"模板「{tpl.name}」"
    card = {
        "kind": "file", "title": saved.name, "url": saved.url,
        "detail": f"{slides} 页 · 逐页设计 · 配色「{palette.name}」" if design is not None else f"{slides} 页 · 模板「{tpl.name}」",
        "ok": True, "pages": shots,
        "template": {"id": tpl.id, "name": tpl.name, "license": None if design is not None else tpl.license, "source": tpl.source},
        "checks": checks, "draft": saved.draft, "replaces": replaces,
    }
    if images:
        card["fromFiles"] = True          # 用了对话附件里的图：后台看别人的回答时不给看
    seen[saved.name.lower()] = {"count": version, "draft": saved.draft}
    text = (f"《{saved.name}》已做好并检查通过：{slides} 页，{how}，用户可以在文件卡上看每一页、下载。"
            "回答里一行一页说每页讲什么，说明哪些数字要员工核对；不要把整份内容再贴一遍。\n" + for_model)
    if replaces is not None:
        text += f"（这是《{saved.name}》这次回答里的第 {version} 版，已经换掉上一版：用户现在只看得到这一份，回答里按这一份的页数和内容写。）\n"
    result = f"{slides} 页 · {checks[1]}" if len(checks) > 1 and "放不下" in checks[1] else f"{slides} 页 · 检查通过"
    return ToolOutcome(text, summary=result, detail=f"{saved.name} · {how}", cards=[card], events=later)
