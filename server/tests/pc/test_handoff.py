"""问答助手交给电脑助手的那一段（翻自老系统 PcHandoffTests.cs）：先问允不允许、存文件收窗口、一步一步做、做完还原、结果交回。"""
from __future__ import annotations

from typing import Any

from app.modules.pc.bridge import Reply
from app.modules.pc.handoff import HandoffWaits, LocalFile, PcHandoff, Result
from tests.pc.conftest import JPEG, USER, FakePage, ScriptedVision, make_agent, step

CLICK = step("点微信里的「郭鹏飞」", "click", x=300, y=400)
CLICK2 = step("把文件拖进聊天框", "click", x=600, y=700)
DONE = '{"say":"做完了","action":"done","text":"文件已经发给郭鹏飞"}'


class Page(FakePage):
    def __init__(self, *, allow: bool = True, dead: bool = False, save_fails: bool = False, stop_at_act: int = 0) -> None:
        super().__init__()
        self.allow, self.dead, self.save_fails, self.stop_at_act = allow, dead, save_fails, stop_at_act
        self.kinds: list[str] = []
        self.saved: list[str] = []

    async def emit(self, kind: str, p: dict[str, Any]) -> None:
        self.kinds.append(kind)
        if self.dead or kind in ("pc_step", "pc_end"):
            return
        self.bridge.mark_seen(USER, p["id"])
        if kind == "pc_allow":
            self._answer(p["id"], Reply(self.allow))
        elif kind == "pc_start":
            if self.save_fails:
                self._answer(p["id"], Reply(False, "文件没能存到这台电脑上"))
                return
            self.saved += [f["name"] for f in p["files"]]
            self._answer(p["id"], Reply(True))
        elif p["op"] == "shot":
            self.shots += 1
            self._answer(p["id"], Reply(True, image=JPEG))
        else:
            self.acts += 1
            if self.acts == self.stop_at_act:
                assert self.bridge.stop(USER)
            else:
                self._answer(p["id"], Reply(True))


async def run(page: Page, replies: list[str], files: list[LocalFile] | None = None, allowed: bool = False) -> tuple[Result, ScriptedVision]:
    vision = ScriptedVision(replies)
    handoff = PcHandoff(make_agent(page, vision), HandoffWaits(0.2, 0.2, 0.2))
    return await handoff.run("把做好的页面通过微信发给郭鹏飞", files or [], allowed, page.emit), vision


async def test_allowed_saves_files_does_it_and_hands_the_result_back():
    page = Page()
    r, vision = await run(page, [CLICK, CLICK2, DONE], [LocalFile("骑车.html", text="<html></html>")])
    assert r.ok and r.allowed
    assert page.kinds[:2] == ["pc_allow", "pc_start"] and page.kinds[-1] == "pc_end"
    assert set(page.kinds) == {"pc_allow", "pc_start", "pc_need", "pc_step", "pc_end"}      # 电脑助手自己的事件名不直接漏进问答的流里
    assert page.saved == ["骑车.html"]
    assert "电脑上的操作做完了：文件已经发给郭鹏飞" in r.for_model and "点微信里的「郭鹏飞」；把文件拖进聊天框" in r.for_model
    assert "「下载」文件夹里：骑车.html" in vision.prompts[0]


async def test_not_allowed_touches_nothing():
    page = Page(allow=False)
    r, _ = await run(page, [DONE])
    assert not r.ok and not r.allowed and page.kinds == ["pc_allow"] and "用户没有允许" in r.for_model and page.shots == 0


async def test_already_allowed_is_not_asked_again():
    page = Page()
    r, _ = await run(page, [DONE], allowed=True)
    assert r.ok and "pc_allow" not in page.kinds and page.kinds[0] == "pc_start"


async def test_nobody_there():
    page = Page(dead=True)
    r, _ = await run(page, [DONE])
    assert not r.ok and not r.allowed and "联系不上" in r.for_model and page.kinds == ["pc_allow"]


async def test_files_not_saved_does_not_start():
    page = Page(save_fails=True)
    r, _ = await run(page, [DONE], [LocalFile("a.xlsx", url="/api/chat/made-files/1")])
    assert not r.ok and r.allowed                              # 允许是给了的，下次不用再问
    assert "文件没能存到这台电脑上" in r.for_model and page.kinds == ["pc_allow", "pc_start", "pc_end"] and page.shots == 0


async def test_stopping_halfway_stops_only_this_part():
    page = Page(stop_at_act=2)
    r, _ = await run(page, [CLICK, CLICK2, CLICK, DONE])
    assert not r.ok and "电脑上的操作没有做完：用户让停下了" in r.for_model
    assert "点微信里的「郭鹏飞」" in r.for_model and "不要说成做完了" in r.for_model      # 停之前做成的那一步还在
    assert page.kinds[-1] == "pc_end" and not page.bridge.stop(USER) and page.audit["why"] == "cut"
