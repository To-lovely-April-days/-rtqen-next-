"""「电脑助手」的主循环（照搬老系统 PcAgentService）：用户说一件事，一步一步替他在那台电脑上做。

每一步：让桌面端截屏 → 模型看着截图决定下一步（``rules``）→ 桌面端照做 → 再截屏。
发送、删除、提交这类先问用户；密码不代填；用户自己动了鼠标就停。
什么时候停：事情没做完就接着做，不数步数；卡住了才停——同一步原地打转、两个动作来回做、连着几步都没做成。步数上限只是兜底。
截屏只在这一步里用，不存、不进日志。这条线和问答的助手是分开的：不查资料、不记进对话，只管操作。
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.core import runtime_config
from app.core.audit import write_audit
from app.core.db import session_scope
from app.core.deps import CurrentUser
from app.modules.chat.service import in_thread
from app.modules.pc import rules, vision
from app.modules.pc.bridge import PcBridge, Reply, Waited
from app.modules.pc.memory import PcMemory
from app.tools.services import ModelDown, VisionDown

log = logging.getLogger("rtqen.pc")

CONFIG_ENABLED = "pc.enabled"
CONFIG_MAX_STEPS = "pc.max_steps"
runtime_config.register_defaults({CONFIG_ENABLED: "on", CONFIG_MAX_STEPS: str(rules.DEFAULT_MAX_STEPS)})

ASK_SECONDS = 300          # 问用户一句话，最多等多久
CONFIRM_SECONDS = 120      # 问同不同意，最多等多久

Emit = Callable[[str, dict[str, Any]], Awaitable[None]]
Ask = Callable[[bytes, str, str, str, int], Awaitable[str]]


def enabled(db: Any) -> bool:
    """后台有没有开（pc.enabled，默认开）。"""
    return runtime_config.get_str(db, CONFIG_ENABLED, "on").strip().lower() != "off"


def read_max_steps() -> int:
    with session_scope() as db:
        return max(5, min(1000, runtime_config.get_int(db, CONFIG_MAX_STEPS, rules.DEFAULT_MAX_STEPS)))


def write_run_audit(me: CurrentUser, ok: bool, detail: dict[str, Any]) -> None:
    write_audit("pc.run", "Success" if ok else "Failed", user=me, detail=detail)


@dataclass
class Waits:
    """等那台电脑多久（秒）。seen：多久要听到「收到了」；shot、act：收到之后截屏、动手最多等多久。测试里调短。"""

    seen: float = rules.SEEN_SECONDS
    shot: float = rules.SHOT_SECONDS
    act: float = rules.ACT_SECONDS


class PcAgent:
    def __init__(self, me: CurrentUser, bridge: PcBridge, memory: PcMemory, *, ask: Ask = vision.ask, waits: Waits | None = None,
                 pause: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 max_steps: Callable[[], int] = read_max_steps,
                 audit: Callable[[CurrentUser, bool, dict[str, Any]], None] = write_run_audit) -> None:
        self.me, self.bridge, self.memory = me, bridge, memory
        self.ask, self.waits, self.pause = ask, waits or Waits(), pause       # pause：步和步之间歇一下，等界面反应过来
        self.max_steps, self.audit = max_steps, audit

    async def run(self, task: str, acks: bool, emit: Emit) -> None:
        """做一件事，过程随 emit 发出去：

        - ``need``：要桌面端做的，op = shot 截屏 / act 动手 / confirm 问同不同意 / ask 问一句话，都带 id，做完用这个 id 回话；
        - ``step``：第几步、在干什么、状态 doing / done / skipped / failed；
        - ``end``：结束，ok、text 一句话、steps 做了几步。

        acks：页面会不会对每个 need 先回一声「收到了」（旧页面不会，那时分不清慢和掉线，只等一段）。
        这个任务被取消 = 用户停了或连接断了：安静收场，照样记住做到哪、照样留记录。"""
        r = _Run(self, task, acks, emit)
        r.past = self.memory.recall(self.me.id)            # 之前让它做过的事：这句话可能是接着那些说的
        started = time.monotonic()
        try:
            await r.loop(await in_thread(self.max_steps))
        finally:
            cut = r.why == "cut"
            self.memory.remember(self.me.id, rules.summarize(
                task, r.history, "没做完就停了（用户点了停下，或者连接断了）" if cut else r.outcome))
            # 留一条记录：谁、让它做什么、做了哪几步、结果（截屏不留）
            await in_thread(self.audit, self.me, r.ok, {
                "task": rules.clip(task, 300), "steps": r.history[-60:], "outcome": rules.clip(r.outcome, 300), "why": r.why,
                "loops": r.loops, "done": r.done, "remembered": len(r.past), "seconds": int(time.monotonic() - started)})


class _Run:
    """正在做的这一件事。"""

    def __init__(self, agent: PcAgent, task: str, acks: bool, emit: Emit) -> None:
        self.a, self.task, self.acks, self.emit = agent, task, acks, emit
        self.past: list[rules.Past] = []
        self.history: list[str] = []
        self.done = 0
        self.loops = 0
        self.failed = 0                 # 连着几步没做成
        self.ok = False
        self.outcome = "断开了"
        self.why = "cut"                # 为什么停的（记进操作记录，排查用）：cut 是用户停了或连接断了

    async def need(self, within: float, **what: Any) -> Waited:
        id_ = uuid.uuid4().hex
        slot = self.a.bridge.open(self.a.me.id, id_)
        try:
            await self.emit("need", {"id": id_, **what})
            return await slot.wait(self.a.waits.seen if self.acks else None, within)
        finally:
            slot.close()

    async def end(self, ok: bool, why: str, text: str) -> None:
        self.ok, self.why, self.outcome = ok, why, text
        await self.emit("end", {"ok": ok, "text": text, "steps": self.done})

    async def gone(self) -> None:
        """那台电脑连「收到了」都没回：联系不上了。页面是旧的（不会回「收到了」）时分不清，照原来的说法。"""
        await self.end(False, "gone", "联系不上这台电脑上的小窗口了（可能是网络断了、登录过期了，或者小窗口被关了），我先停下。重新打开 RTQEN 再试。"
                       if self.acks else "桌面端没有回应，我先停下。")

    async def step(self, n: int, say: str, state: str) -> None:
        await self.emit("step", {"n": n, "say": say, "state": state})

    async def stuck(self) -> bool:
        """这一步没做成：记一笔；连着太多步都这样就是卡住了，停下（返回 True）。"""
        self.failed += 1
        if self.failed < rules.MAX_FAILED_IN_A_ROW:
            return False
        await self.end(False, "stalled", f"连着 {self.failed} 步都没做成，我先停下。你看一下屏幕上是什么情况。")
        return True

    async def shot(self) -> bytes | None:
        """截屏。那边回了「没截成」先再截两次，偶尔一次截不到不让整件事停。截不到就已经说了结束，返回 None。"""
        for attempt in range(1, rules.SHOT_TRIES + 1):
            got = await self.need(self.a.waits.shot, op="shot")
            if got.reply is None:
                if not got.seen:
                    await self.gone()
                else:
                    await self.end(False, "shot_slow", f"这台电脑截屏等了 {int(self.a.waits.shot)} 秒还没截出来（电脑可能卡住了），我先停下。等它缓过来再说一遍。")
                return None
            if got.reply.ok and got.reply.image is not None:
                return got.reply.image
            if attempt < rules.SHOT_TRIES:
                await self.a.pause(1.0)
        why = f"：{rules.clip(got.reply.error, 100)}" if got.reply.error else ""
        await self.end(False, "shot_failed", f"截不到这台电脑的屏幕{why}。")
        return None

    async def decide(self, image: bytes) -> str | None:
        """模型看着截图决定下一步。问不成就已经说了结束，返回 None。"""
        try:
            return await self.a.ask(image, "image/jpeg", rules.RULES,
                                    rules.step_prompt(self.task, self.history, past=self.past), rules.REPLY_TOKENS)
        except VisionDown as e:
            log.warning("电脑助手：模型看不了图：%s", e)
            await self.end(False, "no_vision", "模型现在看不了图，做不了电脑上的操作。请告诉管理员。")
        except ModelDown as e:
            log.warning("电脑助手：模型服务出错：%s", e)
            await self.end(False, "model_down", "模型服务现在连不上，先停下。过一会儿再试。")
        return None

    async def loop(self, max_steps: int) -> None:
        last_sig, last_say = "", ""
        sigs: list[str] = []
        same = bad = 0
        # 用户刚同意过的那一类动作（发送 / 删除……）和这个同意还管几步。同意以后不马上照旧图去做：用户点小窗口的时候，
        # 键盘焦点到了小窗口上、目标软件里弹出来的菜单也可能收回去了，照旧图做会按空、点空（2026-12-30 用户反映「点了同意，操作就做不成」）。
        # 所以同意后先重新看一眼屏幕，模型再出这一步时直接做、不再问第二遍
        ok_risk: str | None = None
        ok_left = 0
        n = 0
        while True:
            n += 1
            self.loops = n
            if ok_left > 0:
                ok_left -= 1
                if ok_left == 0:
                    ok_risk = None
            if n > max_steps:
                await self.end(False, "max_steps", f"已经连着做了 {max_steps} 步还没做完，我先停下。你看一下屏幕上做到哪了，要接着做就说一声「继续」。")
                return
            # 1. 截屏  2. 模型看着截图决定下一步
            image = await self.shot()
            if image is None:
                return
            reply = await self.decide(image)
            if reply is None:
                return
            step = rules.parse(reply)
            if step is None:
                log.warning("电脑助手：模型的回话读不懂：%s", rules.clip(reply, 200))
                bad += 1
                if bad >= rules.MAX_BAD_IN_A_ROW:
                    await self.end(False, "bad_reply", "模型这一步的回话读不懂，我先停下。换个说法再试一次。")
                    return
                self.history.append("（这一步的回话太长，写到一半被截断了，没有执行。要打的字多就分几步打，一步少打一点；只输出一行 JSON）"
                                    if rules.looks_cut(reply) else "（这一步的回话格式不对，没有执行。只输出一行 JSON）")
                continue
            bad = 0
            talking = step.kind in ("done", "fail", "ask")
            # 原地打转：同一步连着做，就是点了没反应还在点
            sig = rules.signature(step)
            same = same + 1 if sig == last_sig else 1
            last_sig = sig
            if same >= rules.MAX_SAME_IN_A_ROW and not talking:
                await self.end(False, "same_step", f"「{step.say}」连着做了 {same} 次都没有变化，我先停下。你看一下屏幕上是什么情况。")
                return
            # 两个动作来回做（点开、报错、关掉、再点开……）：来回两遍先提醒它换办法，四遍还这样就停
            sigs.append(sig)
            rounds = 0 if talking else rules.back_and_forth(sigs)
            if rounds >= rules.MAX_BACK_AND_FORTH * 2:
                await self.end(False, "back_forth", f"「{last_say}」和「{step.say}」来回做了 {rounds // 2} 遍都没有进展，我先停下。你看一下屏幕上是什么情况。")
                return
            if rounds == rules.NUDGE_ROUNDS * 2:
                self.history.append(f"（注意：「{last_say}」和「{step.say}」这两步在来回重复，结果一直一样。别再重复，换个办法；想不出别的办法就用 fail 说清楚卡在哪）")
            last_say = step.say

            if step.kind == "done":
                await self.end(True, "done", step.text or "做完了。")
                return
            if step.kind == "fail":
                await self.end(False, "fail", step.text or "这件事我做不了。")
                return
            if step.kind == "ask":
                if not await self.ask_user(n, step):
                    return
                continue
            if step.kind == "wait":
                await self.step(n, step.say, "doing")
                await self.a.pause(1.5)
                self.history.append(step.say)
                await self.step(n, step.say, "done")
                self.done += 1
                continue

            # 3. 要动手的：点、打字、按键、滚动
            if rules.is_secret_typing(step):
                self.history.append(f"{step.say} → 没有做：密码、验证码这类不替用户填，用 ask 请用户自己填")
                await self.step(n, step.say, "skipped")
                if await self.stuck():
                    return
                continue
            confirmed = False
            risk = rules.risk_of(step)
            if risk is not None and risk == ok_risk:
                # 这一类动作用户刚同意过、屏幕也重新看过了：直接做，同意用掉
                confirmed, ok_risk, ok_left = True, None, 0
            elif risk is not None:
                agreed = await self.confirm(n, step)
                if agreed is None:
                    return
                if not agreed:
                    if await self.stuck():
                        return
                    continue
                ok_risk, ok_left = risk, rules.APPROVAL_STEPS
                continue
            if not await self.act(n, step, confirmed):
                return

    async def ask_user(self, n: int, step: rules.Step) -> bool:
        """问用户一句话。没等到就已经说了结束，返回 False。"""
        await self.step(n, step.say, "doing")
        got = await self.need(ASK_SECONDS, op="ask", text=step.text)
        if got.reply is None:
            if self.acks and not got.seen:
                await self.gone()
            else:
                await self.end(False, "ask_timeout", "等了 5 分钟没有回答，我先停下。")
            return False
        self.history.append(f"问用户：{step.text} → 用户回答：{rules.clip((got.reply.text or '').strip(), 300)}"
                            "（用户刚在小窗口里打过字，键盘焦点可能不在原来的软件上：接下来要按键、打字的话，先点一下要操作的地方）")
        await self.step(n, step.say, "done")
        self.done += 1
        self.failed = 0
        return True

    async def confirm(self, n: int, step: rules.Step) -> bool | None:
        """问用户同不同意这一步。没等到就已经说了结束，返回 None。"""
        await self.step(n, step.say, "doing")
        got = await self.need(CONFIRM_SECONDS, op="confirm", text=step.say)
        if got.reply is None:
            if self.acks and not got.seen:
                await self.gone()
            else:
                await self.end(False, "confirm_timeout", f"「{step.say}」要你同意才做，等了 2 分钟没有回应，我先停下。")
            return None
        if not got.reply.ok:
            self.history.append(f"{step.say} → 用户没同意，没有做")
            await self.step(n, step.say, "skipped")
            return False
        self.history.append(f"{step.say} → 用户同意了，但还没有做。用户刚点过小窗口，键盘焦点可能不在原来的软件上，弹出来的菜单、对话框也可能收回去了："
                            "看现在的屏幕，把这一步再出一遍（不会再问用户）；要按键、打字的，先点一下要操作的地方；东西不见了就先把它重新弄出来。")
        await self.step(n, step.say + "（你同意了，我重新看一眼屏幕再做）", "done")
        return True

    async def act(self, n: int, step: rules.Step, confirmed: bool) -> bool:
        """让桌面端动手。整件事要停就已经说了结束，返回 False。"""
        await self.step(n, step.say, "doing")
        # 打字切成小段，一段一段交过去：桌面端是一个字一个字打的，一长段一次交过去要打半分钟，等不到回话；
        # 分开以后每段两三秒回一次话，用户动鼠标、按 Esc 也能在段和段之间停下
        # （模型只写了换行这类时也不会切成空的：parse 已经保证 type 有字）
        parts = rules.type_chunks(step.text) if step.kind == "type" else [step.text]
        keys = "+".join(rules.normalize_keys(step.keys) or []) if step.kind == "key" else ""
        acted = Reply(True)
        typed = 0
        for i, part in enumerate(parts):
            got = await self.need(self.a.waits.act, op="act", kind=step.kind, x=step.x, y=step.y, text=part, keys=keys,
                                  direction=step.direction, amount=step.amount, enter=step.enter and i == len(parts) - 1)
            if got.reply is None:
                await self.step(n, step.say, "failed")
                if not got.seen:
                    await self.gone()
                else:
                    await self.end(False, "act_slow", f"「{step.say}」这一步等了 {int(self.a.waits.act)} 秒，这台电脑还没做完，我先停下。屏幕上可能还在动，等它停了你看一下做到哪了。")
                return False
            acted = got.reply
            if acted.moved or not acted.ok:
                break
            typed += len(part)
        if acted.moved:
            await self.step(n, step.say, "skipped")
            await self.end(False, "user_moved", "你动了鼠标，我先停下了。要接着做就说一声「继续」。")
            return False
        if not acted.ok:
            some = f"只打出了前 {typed} 个字，后面的" if typed > 0 else ""
            self.history.append(f"{step.say} → {some}没做成：{rules.clip(acted.error or '桌面端没做成', 100)}")
            await self.step(n, step.say, "failed")
            return not await self.stuck()
        self.history.append(step.say + ("（用户同意了）" if confirmed else ""))
        await self.step(n, step.say, "done")
        self.done += 1
        self.failed = 0
        await self.a.pause(0.3 if step.kind == "type" else 0.8)      # 等界面反应过来再截下一张
        return True
