"""事件转接：用真 goose 录下来的线上样子（fixtures/*.jsonl），核对转出来的 SSE 事件是聊天页认的形状。"""
from __future__ import annotations

from app.goose.acp import (MessageChunk, PermissionRequest, PromptDone, ThoughtChunk, ToolCall, ToolCallUpdate,
                           UserChunk, events_from_frames)
from app.goose.translate import (THINK_ID, Out, Translator, ask_from_permission, match_option, normalize_source,
                                 replay_turns, short_tool_name, strip_context, tool_label)
from tests.goose.harness import load_frames


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        self.t += 0.5
        return self.t


def run(name: str, *, allow: bool = True) -> tuple[Translator, list[Out], list]:
    events = events_from_frames(load_frames(name))
    tr = Translator(clock=Clock())
    outs = tr.start()
    asks = []
    for ev in events:
        if isinstance(ev, PermissionRequest):
            asks.append(ev)
        elif isinstance(ev, PromptDone):
            outs += tr.finish(ev.stop_reason, ev.usage)
        else:
            outs += tr.feed(ev)
    return tr, outs, asks


def kinds(outs: list[Out]) -> list[str]:
    return [o.kind for o in outs]


def test_frames_become_typed_events():
    events = events_from_frames(load_frames("kb_approve"))
    types = [type(e) for e in events]
    assert ThoughtChunk in types and MessageChunk in types and ToolCall in types and PermissionRequest in types
    call = next(e for e in events if isinstance(e, ToolCall))
    assert (call.tool_name, call.extension, call.raw_input) == ("steward__kb_search", "steward", {"query": "高压釜 密封"})
    req = next(e for e in events if isinstance(e, PermissionRequest))
    assert req.tool_call_id == call.tool_call_id and req.request_id
    assert [o.kind for o in req.options] == ["allow_always", "allow_once", "reject_once", "reject_always"]
    progress = [e.progress_message for e in events if isinstance(e, ToolCallUpdate) and e.progress_message]
    assert progress == ["正在查第 1 个资料库", "正在查第 2 个资料库", "正在查第 3 个资料库"]
    done = next(e for e in events if isinstance(e, ToolCallUpdate) and e.status == "completed")
    assert done.text.startswith("[1] 高压釜操作规程.pdf") and "rtqen" in done.raw_output
    assert isinstance(events[-1], PromptDone) and events[-1].stop_reason == "end_turn"


def test_hello_turn():
    tr, outs, _ = run("hello")
    assert kinds(outs) == ["step", "delta", "delta", "delta", "step", "evidence", "verify", "usage"]
    first = outs[0].payload
    assert first == {"id": THINK_ID, "tool": "think", "label": "思考", "detail": "正在想", "status": "running"}
    assert "".join(o.payload["text"] for o in outs if o.kind == "delta") == "你好，我是假模型。" == tr.answer
    think = outs[4].payload
    assert think["id"] == THINK_ID and think["status"] == "done" and think["more"] == "我先想一下，看看用户要什么。"
    assert think["seconds"] > 0 and think["detail"].startswith("想了")
    assert outs[5].payload == {"used": [], "other": []}
    assert outs[6].payload == {"cited": 0, "checked": 0, "verified": 0, "issues": [], "missingRefs": []}
    assert outs[7].payload["output"] == 30 and outs[7].payload["size"] == 1000000


def test_tool_turn_steps_cards_evidence_and_verify():
    tr, outs, asks = run("kb_approve")
    assert len(asks) == 1
    assert kinds(outs) == ["step", "delta", "delta", "step", "step", "step", "step", "step", "artifact",
                           "replace", *["delta"] * 8, "step", "evidence", "verify", "usage"]
    steps = [o.payload for o in outs if o.kind == "step" and o.payload["id"] == "call_fake_1"]
    assert steps[0] == {"id": "call_fake_1", "tool": "kb_search", "label": "搜资料", "detail": "高压釜 密封",
                        "status": "running"}
    # 工具中途报的进度放进这一步的说明里，同一个 id 更新
    assert steps[1]["detail"] == "高压釜 密封（正在查第 1 个资料库）" and steps[1]["status"] == "running"
    assert steps[-1]["status"] == "done" and steps[-1]["result"] == "1 条" and steps[-1]["detail"] == "高压釜 密封"
    assert steps[-1]["seconds"] > 0
    # 卡片：原样，加上是哪一步带出来的
    card = next(o.payload for o in outs if o.kind == "artifact")
    assert card["kind"] == "table" and card["step"] == "call_fake_1" and card["rows"] == [["高压釜操作规程.pdf", "12"]]
    # 调工具之前说的那句不算答案
    assert next(o.payload for o in outs if o.kind == "replace") == {"text": ""}
    assert tr.answer == "密封面每次开釜后都要检查，压力不超过 10 MPa [1]。"
    assert "好的，我来查一下。" in tr.thought
    # 依据：回答里引用了 [1]，所以在「用到的」里，带高亮
    ev = next(o.payload for o in outs if o.kind == "evidence")
    assert ev["other"] == [] and len(ev["used"]) == 1
    used = ev["used"][0]
    assert {"n": 1, "kind": "doc", "title": "高压釜操作规程.pdf", "pageNo": 12, "chunkId": 7,
            "docId": "11111111-1111-1111-1111-111111111111", "classification": "Internal"}.items() <= used.items()
    assert set(used) >= {"n", "kind", "title", "docId", "chunkId", "section", "pageNo", "docCategory", "fileName",
                         "projectNo", "classification", "text", "highlights"}
    assert used["highlights"] and all(set(h) == {"start", "length"} for h in used["highlights"])
    # 核对：10 MPa 在引用的原文里找得到
    assert next(o.payload for o in outs if o.kind == "verify") == {
        "cited": 1, "checked": 1, "verified": 1, "issues": [], "missingRefs": []}


def test_payload_is_what_the_page_restores():
    tr, outs, _ = run("kb_approve")
    p = tr.payload(level="deep", extra={"prompt": 3})
    assert p["kind"] == "assistant" and p["level"] == "deep" and p["prompt"] == 3 and p["tokens"] == 30
    assert [s["id"] for s in p["steps"]] == [THINK_ID, "call_fake_1"]
    assert all(s["status"] == "done" for s in p["steps"])
    assert p["steps"][0]["more"] and p["artifacts"][0]["step"] == "call_fake_1"
    assert p["evidence"]["used"][0]["n"] == 1 and p["verify"]["verified"] == 1
    assert "interrupted" not in p and isinstance(p["seconds"], float)


def test_shell_turn_live_output_shows_the_latest_line_while_running():
    tr, outs, _ = run("shell")
    steps = [o.payload for o in outs if o.kind == "step" and o.payload["id"] == "call_fake_1"]
    assert [s["status"] for s in steps][0] == "running" and steps[-1]["status"] == "done"
    assert steps[0]["tool"] == "shell" and steps[0]["label"] == "跑命令"
    assert steps[0]["detail"] == "echo hello-from-goose && pwd" and steps[-1]["result"] == "完成"
    # 边跑边出的输出：最新的一行跟在说明后面；做完说明回到原样，整段输出留在 output 里
    live = [s for s in steps[1:-1]]
    assert live and all(s["status"] == "running" for s in live)
    assert live[0]["detail"] == "echo hello-from-goose && pwd（输出：hello-from-goose）"
    assert steps[-1]["detail"] == "echo hello-from-goose && pwd" and "hello-from-goose" in steps[-1]["output"]
    assert "hello-from-goose" in tr.payload()["steps"][-1]["output"] or any(
        "hello-from-goose" in (s.get("output") or "") for s in tr.payload()["steps"])
    assert not [o for o in outs if o.kind == "artifact"]
    assert tr.answer == "命令跑完了，结果在上面。"


def test_cancelled_turn_keeps_what_was_done():
    tr, outs, _ = run("cancel")
    assert tr.stop_reason == "cancelled"
    assert "verify" not in kinds(outs)            # 没答完不核对
    think = [o.payload for o in outs if o.kind == "step"][-1]
    assert think["status"] == "done" and think["more"].startswith("想第 1 点。")
    p = tr.payload(interrupted=True)
    assert p["interrupted"] is True and "verify" not in p


def test_rejected_tool_is_an_error_step():
    tr, outs, asks = run("reject")
    last = [o.payload for o in outs if o.kind == "step" and o.payload["id"] == "call_fake_1"][-1]
    assert last["status"] == "error" and last["result"] == "没有同意"
    assert not [o for o in outs if o.kind == "artifact"]
    # 回答里写了 [1] 但没有这条依据：核对里报出来
    assert next(o.payload for o in outs if o.kind == "verify")["missingRefs"] == [1]


def test_unfinished_tool_stops_spinning_when_turn_ends():
    tr = Translator(clock=Clock())
    tr.start()
    tr.feed(ToolCall("s", "c1", "steward: kb search · x", "steward__kb_search", "steward", {"query": "x"}))
    outs = tr.finish("cancelled")
    step = next(o.payload for o in outs if o.kind == "step" and o.payload["id"] == "c1")
    assert step["status"] == "error" and step["result"] == "没做完"


def test_permission_becomes_ask_card_and_answers_map_back():
    events = events_from_frames(load_frames("kb_approve"))
    req = next(e for e in events if isinstance(e, PermissionRequest))
    ask = ask_from_permission(req, "steward__kb_search", "steward")
    assert ask["question"] == "助手要用「搜资料」：高压釜 密封。允许吗？"
    assert ask["multiple"] is False and ask["more"] is None
    assert [o["label"] for o in ask["options"]] == ["一直允许", "允许这一次", "这次不允许", "一直不允许"]
    assert all(set(o) == {"label", "detail"} for o in ask["options"])
    assert match_option("允许这一次", req) == "allow_once"
    assert match_option(" 这次不允许 ", req) == "reject_once"
    assert match_option("allow_always", req) == "allow_always"
    assert match_option("换个话题吧", req) is None and match_option("", req) is None


def test_resume_after_ask_starts_a_new_segment_but_keeps_the_pending_step():
    events = events_from_frames(load_frames("kb_approve"))
    tr = Translator(clock=Clock())
    tr.start()
    rest = []
    for i, ev in enumerate(events):
        if isinstance(ev, PermissionRequest):
            rest = events[i + 1:]
            break
        tr.feed(ev)
    assert tr.payload(ask={"question": "q", "options": [], "multiple": False})["ask"]["question"] == "q"
    outs = tr.resume_after_ask()
    assert [o.payload["id"] for o in outs] == [THINK_ID, "call_fake_1"]
    assert outs[1].payload["status"] == "running" and tr.answer == ""
    for ev in rest:
        outs += tr.finish(ev.stop_reason, ev.usage) if isinstance(ev, PromptDone) else tr.feed(ev)
    assert tr.answer.endswith("[1]。") and [o for o in outs if o.kind == "artifact"]
    assert [s["id"] for s in tr.payload()["steps"]] == [THINK_ID, "call_fake_1"]


def test_replay_turns_from_session_load():
    events = events_from_frames(load_frames("load"))
    assert isinstance(events[0], UserChunk)
    turns = replay_turns(events)
    assert [t.question for t in turns] == ["你好", "请查资料：高压釜密封", "慢慢说", "请查资料：再来", "你好"]
    assert turns[0].answer == "你好，我是假模型。"
    hello = turns[0].payload
    assert hello["kind"] == "assistant" and hello["steps"][0]["more"] == "我先想一下，看看用户要什么。"
    kb = turns[1]
    assert kb.answer == "密封面每次开釜后都要检查，压力不超过 10 MPa [1]。"
    assert [s["status"] for s in kb.payload["steps"]] == ["done", "done"]
    assert kb.payload["artifacts"][0]["kind"] == "table" and kb.payload["evidence"]["used"][0]["n"] == 1
    assert kb.payload["verify"]["verified"] == 1 and kb.payload["seconds"] is None
    # 喊停的那一问：goose 留下了停之前想的和说的
    assert turns[2].answer == "第 1 句。" and turns[2].payload["steps"][0]["more"].startswith("想第 1 点。")
    assert turns[3].payload["steps"][1]["status"] == "error"                                         # 没同意的那一问


def test_replay_strips_our_context_block_and_joins_blocks_of_one_message():
    events = [UserChunk("s", "<rtqen-context>\n用技能 x\n</rtqen-context>\n", "m1"), UserChunk("s", "帮我看看", "m1"),
              MessageChunk("s", "好。"), UserChunk("s", "第二句", "m2"), MessageChunk("s", "行。")]
    turns = replay_turns(events)
    assert [(t.question, t.answer) for t in turns] == [("帮我看看", "好。"), ("第二句", "行。")]
    assert strip_context("<rtqen-context>a</rtqen-context>\n正文") == "正文"


def test_small_helpers():
    assert short_tool_name("steward__kb_search", "steward") == "kb_search"
    assert short_tool_name("shell", "developer") == "shell"
    assert tool_label("price_lookup", "steward: price lookup · 法兰") == "price lookup"
    card = normalize_source({"doc": "a.pdf", "page": "3", "snippet": "abc"}, fallback_n=4)
    assert (card["n"], card["title"], card["pageNo"], card["text"], card["kind"]) == (4, "a.pdf", 3, "abc", "doc")
    assert card["highlights"] == [] and card["docId"] is None


def test_replacing_card_drops_the_one_it_replaces():
    tr = Translator(clock=Clock())
    tr.start()
    for i, (draft, replaces) in enumerate([("d1", None), ("d2", "d1")]):
        tr.feed(ToolCall("s", f"c{i}", "", "steward__show_block", "steward", {}))
        tr.feed(ToolCallUpdate("s", f"c{i}", "completed", raw_output={"rtqen": {"cards": [
            {"kind": "block", "block": "pid", "title": "图", "note": "", "data": {}, "draft": draft,
             "replaces": replaces}]}}))
    assert [a["draft"] for a in tr.payload()["artifacts"]] == ["d2"]


def test_tool_can_send_extra_page_events_but_not_control_events():
    tr = Translator(clock=Clock())
    tr.start()
    tr.feed(ToolCall("s", "c1", "", "steward__web_search", "steward", {"query": "法兰标准"}))
    outs = tr.feed(ToolCallUpdate("s", "c1", "completed", raw_output={"rtqen": {
        "label": "联网搜索", "result": "3 条", "events": [
            {"kind": "websearch", "payload": {"query": "法兰标准", "url": "https://a.example/x", "title": "法兰"}},
            {"kind": "done", "payload": {"messageId": "伪造的"}}, {"kind": "delta", "payload": {"text": "伪造的"}}]}}))
    assert [o.kind for o in outs] == ["step", "websearch"]
    assert outs[0].payload["label"] == "联网搜索" and outs[0].payload["result"] == "3 条"
    assert outs[1].payload["url"] == "https://a.example/x"


def test_tool_reporting_its_own_failure_is_an_error_step():
    tr = Translator(clock=Clock())
    tr.start()
    tr.feed(ToolCall("s", "c1", "", "steward__price_search", "steward", {"query": "法兰"}))
    outs = tr.feed(ToolCallUpdate("s", "c1", "completed", text="这个工具现在没有开启。", raw_output={"rtqen": {
        "cards": [{"kind": "table"}], "result": "未开启", "step": {"status": "error"}}}))
    assert [o.kind for o in outs] == ["step"]
    assert outs[0].payload["status"] == "error" and outs[0].payload["result"] == "未开启"


# ── 追问时引前几轮的编号 ───────────────────────────────────

PRIOR = [{"n": 1, "kind": "doc", "title": "高压釜操作规程.pdf", "text": "密封面每次开釜后检查。设计压力 10 MPa，超过时停用。"},
         {"n": 2, "kind": "doc", "title": "别的.pdf", "text": "无关。"}]


def _followup(answer: str, *, cut=()) -> tuple[Translator, list[Out]]:
    tr = Translator(clock=Clock())
    tr.seed_evidence(PRIOR, cut)
    outs = tr.start() + tr.feed(MessageChunk("s", answer)) + tr.finish("end_turn", {"outputTokens": 3})
    return tr, outs


def test_followup_citing_an_earlier_number_is_a_real_citation():
    tr, outs = _followup("按规程，压力不超过 10 MPa [1]。")
    ev = next(o.payload for o in outs if o.kind == "evidence")
    assert [c["n"] for c in ev["used"]] == [1] and ev["used"][0]["title"] == "高压釜操作规程.pdf"
    assert ev["used"][0]["highlights"]                    # 点开能看到高亮的那一句
    assert ev["other"] == []                              # 前几轮没被引到的不再列一遍
    verify = next(o.payload for o in outs if o.kind == "verify")
    assert verify["missingRefs"] == [] and verify["cited"] == 1
    assert (verify["checked"], verify["verified"], verify["issues"]) == (1, 1, [])
    assert tr.payload()["evidence"]["used"][0]["n"] == 1
    assert tr.evidence == {}                              # 这一轮自己没查


def test_followup_number_is_checked_against_the_earlier_source():
    _, outs = _followup("按规程，压力不超过 12 MPa [1]。")
    verify = next(o.payload for o in outs if o.kind == "verify")
    assert verify["missingRefs"] == [] and [i["value"] for i in verify["issues"]] == ["12 MPa"]
    # 手上只有那条依据开头一段原文：没法核，不报成问题
    _, outs = _followup("按规程，压力不超过 12 MPa [1]。", cut=[1])
    verify = next(o.payload for o in outs if o.kind == "verify")
    assert verify["issues"] == [] and verify["checked"] == 0 and verify["cited"] == 1
    # 真没有的号照样报
    _, outs = _followup("见 [9]。")
    assert next(o.payload for o in outs if o.kind == "verify")["missingRefs"] == [9]


def test_this_turns_source_wins_over_an_earlier_one_with_the_same_number():
    tr = Translator(clock=Clock())
    tr.seed_evidence(PRIOR, cut=[1])
    tr.start()
    tr.feed(ToolCall("s", "c1", "", "steward__kb_search", "steward", {"query": "设计 压力"}))
    tr.feed(ToolCallUpdate("s", "c1", "completed", raw_output={"rtqen": {"sources": [
        {"n": 1, "title": "新查到的.pdf", "text": "设计压力 12 MPa。"}, {"n": 3, "title": "三.pdf", "text": "x"}]}}))
    tr.feed(MessageChunk("s", "压力 12 MPa [1]。"))
    outs = tr.finish("end_turn")
    ev = next(o.payload for o in outs if o.kind == "evidence")
    assert ev["used"][0]["title"] == "新查到的.pdf" and [c["n"] for c in ev["other"]] == [3]
    assert next(o.payload for o in outs if o.kind == "verify")["verified"] == 1
    assert tr.searches == ["设计 压力"] and tr.searched


def test_searches_only_from_search_tools_or_when_the_tool_says_so():
    tr = Translator(clock=Clock())
    tr.start()
    tr.feed(ToolCall("s", "c1", "", "steward__kb_read", "steward", {"query": "D1"}))
    tr.feed(ToolCallUpdate("s", "c1", "completed", raw_output={"rtqen": {"sources": []}}))
    tr.feed(ToolCall("s", "c2", "", "steward__price_lookup", "steward", {"name": "阀"}))
    tr.feed(ToolCallUpdate("s", "c2", "completed", raw_output={"rtqen": {"searches": ["阀 报价", " "]}}))
    tr.feed(ToolCall("s", "c3", "", "steward__web_search", "steward", {"query": "失败的"}))
    tr.feed(ToolCallUpdate("s", "c3", "failed", text="网络不通"))
    assert tr.searches == ["阀 报价"]


def test_replay_carries_sources_over_to_later_turns():
    events = [
        UserChunk("s", "请查资料", "u1"),
        ToolCall("s", "c1", "", "steward__kb_search", "steward", {"query": "高压釜"}),
        ToolCallUpdate("s", "c1", "completed", raw_output={"rtqen": {"sources": PRIOR}}),
        MessageChunk("s", "压力不超过 10 MPa [1]。"),
        UserChunk("s", "第一条再详细说说", "u2"),
        MessageChunk("s", "超过 10 MPa 时停用 [1]。"),
    ]
    first, second = replay_turns(events)
    assert [c["n"] for c in first.payload["evidence"]["other"]] == [2]
    assert [c["n"] for c in second.payload["evidence"]["used"]] == [1] and second.payload["evidence"]["other"] == []
    assert second.payload["verify"]["missingRefs"] == [] and second.payload["verify"]["verified"] == 1


# ── 工具引出来的界面事件 ─────────────────────────────────────

def _tool_done(tr: Translator, call_id: str, rtqen: dict) -> list[Out]:
    tr.feed(ToolCall("s", call_id, "steward: x", "steward__x", "steward", {}))
    return tr.feed(ToolCallUpdate("s", call_id, "completed", text="好了", raw_output={"rtqen": rtqen}))


def test_tool_events_are_shaped_for_the_page_and_bad_ones_dropped():
    from app.goose.translate import tool_event

    assert tool_event("websearch", {"url": "https://a.cn/x", "title": "标题"}) == {"url": "https://a.cn/x", "title": "标题"}
    assert tool_event("websearch", {"url": "javascript:alert(1)"}) is None and tool_event("websearch", {}) is None
    assert tool_event("browser", {"url": "https://a.cn", "tab": "t1"}) == {"url": "https://a.cn", "tab": "t1", "title": "https://a.cn"}
    assert tool_event("ppt_live", {"state": "start", "title": "汇报"})["state"] == "start" and tool_event("ppt_live", {}) is None
    plan = tool_event("plan", {"items": [{"title": "查资料", "status": "now"}, {"title": "写回答", "status": "乱写"}, "坏的"]})
    assert plan == {"items": [{"title": "查资料", "status": "now", "steps": []}, {"title": "写回答", "status": "todo", "steps": []}],
                    "revisions": 0, "reasons": [], "finished": False}
    assert tool_event("plan", {"items": "不是列表"}) is None
    assert tool_event("agents", {"id": "a1", "items": []}) == {"id": "a1", "items": [], "kind": "agents"}
    assert tool_event("agents", {"items": []}) is None
    assert tool_event("unfinished", {"left": ["出图", 2]}) == {"left": ["出图", "2"]}
    assert tool_event("notice", {"message": " "}) is None and tool_event("notice", {"message": "注意"}) == {"message": "注意"}
    assert tool_event("artifact_settle", {"draft": "d1"}) == {"draft": "d1"} and tool_event("artifact_draft", {}) is None
    assert tool_event("wrap", {"check": "都做完了"}) == {"check": "都做完了"}
    for control in ("meta", "delta", "done", "error", "step", "level"):
        assert tool_event(control, {"text": "x"}) is None


def test_plan_agents_wrap_from_tools_are_emitted_and_saved():
    tr = Translator(clock=Clock())
    tr.start()
    outs = _tool_done(tr, "c1", {"events": [
        {"kind": "plan", "payload": {"items": [{"title": "查资料", "status": "now"}]}},
        {"kind": "agents", "payload": {"id": "a1", "items": [{"n": 1, "title": "读论文", "status": "running"}]}},
        {"kind": "done", "payload": {"messageId": "伪造的"}},
        {"kind": "plan", "payload": {"items": "坏的"}}]})
    assert [o.kind for o in outs] == ["step", "plan", "agents"]
    outs = _tool_done(tr, "c2", {"events": [
        {"kind": "plan", "payload": {"items": [{"title": "查资料", "status": "done"}], "finished": True}},
        {"kind": "agents", "payload": {"id": "a1", "items": [{"n": 1, "title": "读论文", "status": "done"}]}},
        {"kind": "wrap", "payload": {"check": "核对过了", "left": []}},
        {"kind": "unfinished", "payload": {"left": ["出图"]}}]})
    assert [o.kind for o in outs] == ["step", "plan", "agents", "wrap", "unfinished"]
    tr.feed(MessageChunk("s", "做完了。"))
    tr.finish("end_turn")
    p = tr.payload()
    assert p["plan"]["finished"] is True and p["plan"]["items"][0]["status"] == "done"
    assert [(a["id"], a["items"][0]["status"]) for a in p["agents"]] == [("a1", "done")]      # 同一张卡只留最新的
    assert p["wrap"] == {"check": "核对过了", "left": []} and p["unfinished"] == ["出图"]
    # 没有这些的回答，存下来的那份里也没有这几个键
    plain = Translator(clock=Clock())
    plain.start()
    plain.finish("end_turn")
    assert not {"plan", "agents", "wrap", "unfinished"} & set(plain.payload())


def test_tool_progress_and_live_output_update_the_running_step():
    tr = Translator(clock=Clock())
    tr.start()
    tr.feed(ToolCall("s", "c1", "shell", "shell", "developer", {"command": "make build"}))
    out = tr.feed(ToolCallUpdate("s", "c1", None, notification_type="live_output",
                                 notification={"chunks": [{"output": "编译第 1 个文件\n"}, {"output": "编译第 2 个文件\n"}]}))
    assert [o.payload["detail"] for o in out] == ["make build（输出：编译第 2 个文件）"]
    assert tr.feed(ToolCallUpdate("s", "c1", None, notification_type="live_output",
                                  notification={"chunks": [{"output": "\n"}]})) == []                # 最新一行没变就不重发
    out = tr.feed(ToolCallUpdate("s", "c1", None, notification_type="progress", notification={"message": "打包中"}))
    assert out[0].payload == {"id": "c1", "tool": "shell", "label": "跑命令", "detail": "make build（打包中）", "status": "running"}
    done = tr.feed(ToolCallUpdate("s", "c1", "completed", text="ok", raw_output={"exit_code": 0}))[0].payload
    assert done["detail"] == "make build" and done["result"] == "完成" and done["output"].startswith("编译第 1 个文件")


def test_think_line_carries_the_level():
    tr = Translator(clock=Clock())
    tr.level_head = "标准（自动：问题里有「选型」）"
    tr.start()
    tr.feed(ThoughtChunk("s", "想一下"))
    tr.feed(MessageChunk("s", "答"))
    think = [o.payload for o in tr.finish("end_turn") if o.kind == "step"][-1]
    assert think["detail"].startswith("标准（自动：问题里有「选型」） · 想了")
    quick = Translator(clock=Clock())
    quick.level_head = "快速"
    quick.start()
    quick.feed(MessageChunk("s", "答"))
    assert [o.payload for o in quick.finish("end_turn") if o.kind == "step"][-1]["detail"] == "快速 · 不思考，直接答"


def test_tool_ask_is_noted_only_when_the_card_is_well_formed():
    from app.goose.translate import ask_from_tool

    good = {"question": "要哪一台？", "multiple": True,
            "options": [{"label": "A", "detail": "甲"}, {"label": "B"}, "乱写的", {"label": ""}],
            "more": [{"question": "材质？", "options": [{"label": "316L"}, {"label": "哈氏合金", "detail": None}]},
                     {"question": "选项不够的不要", "options": [{"label": "只有一个"}]}]}
    assert ask_from_tool(good) == {
        "question": "要哪一台？", "multiple": True,
        "options": [{"label": "A", "detail": "甲"}, {"label": "B", "detail": None}],
        "more": [{"question": "材质？", "multiple": False,
                  "options": [{"label": "316L", "detail": None}, {"label": "哈氏合金", "detail": None}]}]}
    for bad in (None, "x", {}, {"question": "", "options": good["options"]}, {"question": "q", "options": [{"label": "A"}]}):
        assert ask_from_tool(bad) is None

    def run(raw):
        tr = Translator()
        tr.start()
        tr.feed(ToolCall("s", "c1", "", "steward__ask_user", "steward", {"question": "q"}))
        outs = tr.feed(ToolCallUpdate("s", "c1", "completed", text="已交给用户", raw_output={"rtqen": raw}))
        return tr, outs

    tr, outs = run({"ask": good, "events": [{"kind": "ask", "payload": good}]})
    assert tr.tool_ask["question"] == "要哪一台？"
    assert [o.kind for o in outs] == ["step"]                       # 卡由对话那块发；工具结果里夹带的 ask 事件不认
    assert [o.kind for o in tr.finish("ask")] == ["step"]           # 停下来问用户：不核对、没有依据就不发依据
    tr, _ = run({"ask": {"question": "q", "options": []}})
    assert tr.tool_ask is None
    tr, _ = run({"step": {"status": "error"}, "ask": good})        # 这一步没做成：不问
    assert tr.tool_ask is None
