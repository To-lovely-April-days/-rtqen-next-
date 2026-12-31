#!/usr/bin/env python3
"""助手在这台电脑上干活，从头走到尾：真的客户端程序（不开窗口）、真的后端、真的 goose、真的界面，只有模型是假的。

    python3 tools/check-local.py            （在 client 文件夹里跑，约一分钟）
    NO_WEB=1 python3 tools/check-local.py   不开浏览器，只走接口

先用无窗口的 Chromium 经客户端打开真的界面走一遍（web/tests/smoke/walk-client.mjs），再直接叫接口试界面上不好试的。
怎么起的见 stack.py：全在临时文件夹里，不碰这台电脑上正在用的 RTQEN。界面用 web/dist（没打过包、或者源码更新过就现打）。
要有 spike/goose 里装的 goose（打成和官方包一样的压缩包让后端发）、web/node_modules（含 Playwright 的 Chromium）。
截图放在 SHOTS 指的文件夹；不给就不留。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

from stack import (API, API_PORT, CLIENT_PORT, ENV, LAN_PORT, LOCAL, MODEL_PORT, REAL_KEY, REPO, SERVER, TERMINAL, USER, USER_PW,
                   admin_setup, backend_errors, check, form, http, run, start, start_backend, start_client, tmp, wait)

WEB = REPO / "web"


def do(*calls) -> str:
    """假模型听得懂的一句：叫它用哪几个工具。"""
    return "做【" + json.dumps(list(calls), ensure_ascii=False) + "】"


def build_web() -> Path:
    dist = WEB / "dist"
    made = (dist / "index.html").stat().st_mtime if (dist / "index.html").exists() else 0
    files = [p for d in ("src", "public") for p in (WEB / d).rglob("*") if p.is_file()] + [WEB / "index.html", WEB / "vite.config.ts"]
    if any(p.stat().st_mtime > made for p in files if p.exists()):
        print("界面改过，先打包……", flush=True)
        subprocess.run([str(WEB / "node_modules/.bin/vite"), "build", "--logLevel", "error"], cwd=WEB, env=ENV, check=True)
    return dist


def main() -> None:
    goose = next(iter(sorted((REPO / "spike/goose/node_modules/@aaif").glob("goose-binary-*/bin/goose*"))), None)
    if goose is None:
        sys.exit("这台电脑上没有 goose：先在 spike/goose 里 npm install")
    platform = goose.parents[1].name.replace("goose-binary-", "")
    pkgs, work, model = tmp / "goose-client", tmp / "工作文件夹", tmp / "model"
    for d in (pkgs, work, model):
        d.mkdir()
    pack = pkgs / f"goose-{platform}-1.64.0.tgz"
    with tarfile.open(pack, "w:gz", compresslevel=1) as tar:
        tar.add(goose, f"package/bin/{goose.name}")
    dist = build_web()
    start("model", [sys.executable, str(SERVER / "tests/local_goose/fake_model.py"), str(MODEL_PORT), str(model)], {}, model)
    start_backend({"LOCAL_GOOSE_DIR": str(pkgs), "OPENAI_HOST": f"http://127.0.0.1:{MODEL_PORT}", "OPENAI_API_KEY": REAL_KEY,
                   "GOOSE_MODEL": "fake-model"}, {"FAKE_WEB": str(dist), "FAKE_NGINX": str(WEB / "nginx.conf.template")})
    admin, _ = admin_setup()
    kb = next(k for k in http("GET", API + "/api/kbs", headers=admin)[1] if k["tier"] == "Private")

    def upload(name: str, text: str, level: str) -> str:
        st, js, _, _ = http("POST", API + "/api/documents", headers=admin,
                            **form({"kbIds": kb["id"], "classification": level}, name, text.encode()))
        if st != 200:
            sys.exit(f"传资料没成：{st} {js}")

        def parsed():
            d = next(x for x in http("GET", API + "/api/documents", headers=admin)[1] if name.rsplit(".", 1)[0] in (x["title"] or ""))
            if d["parseStatus"] == "NotParsed":
                http("POST", API + "/api/documents/parse", {"docIds": [d["id"]]}, admin)
            return d["parseStatus"] == "Parsed" and d["id"]
        return wait("解析", parsed) or sys.exit(f"{name} 一直没解析好")

    upload("密封说明.txt", "高压釜的密封：金属缠绕垫片，升压前先做气密试验。", "Internal")
    upload("机密报价.txt", "高压釜的密封：垫片底价八千八，机密不外传。", "Confidential")
    cdir, cookie = start_client({"RTQEN_DEV_FOLDER": str(work)})

    # ── 真的界面，经客户端打开 ──
    if not os.environ.get("NO_WEB"):
        shots = Path(os.environ.get("SHOTS") or tmp / "shots").resolve()
        r = subprocess.run(["node", "tests/smoke/walk.mjs", "client"], cwd=WEB, env={
            **ENV, "SMOKE_BASE": LOCAL, "SMOKE_SHOTS": str(shots), "LAN_BASE": f"http://127.0.0.1:{LAN_PORT}", "WORK": str(work),
            "CLIENT_KEY": cookie["Cookie"].split("=", 1)[1], "CUT_FILE": str(tmp / "relay/cut"), "LOCAL_USER": USER,
            "LOCAL_PASS": USER_PW}, timeout=180)
        check("真的界面走了一遍", r.returncode == 0, f"看上面，截图在 {shots}")
    else:
        http("POST", LOCAL + "/__rtqen/enroll", {"username": USER, "password": USER_PW, "terminalId": TERMINAL}, cookie)

    # ── 下面直接叫接口 ──
    own = lambda m, p: http(m, LOCAL + "/__rtqen/" + p, None, cookie)[1]  # noqa: E731
    now = lambda: own("GET", "goose/status")  # noqa: E731
    at = lambda p, t=30: bool(wait(p, lambda: now()["phase"] == p, t))  # noqa: E731
    wait("通道", lambda: own("GET", "status")["phase"] == "ok")
    js = http("POST", LOCAL + "/api/auth/login", {"username": USER, "password": USER_PW}, {**cookie, "X-Terminal-Id": TERMINAL})[1]
    me = {**cookie, "Authorization": f"Bearer {js['token']}", "X-Terminal-Id": TERMINAL}
    api = lambda m, p, b=None: http(m, LOCAL + p, b, me)  # noqa: E731
    device = json.loads((cdir / "config.json").read_text())["deviceId"]
    folder = cdir / "goose-bin/1.64.0"
    binary = folder / goose.name
    pids = lambda: subprocess.run(["pgrep", "-f", f"{binary} serve"], capture_output=True, text=True).stdout.split()  # noqa: E731
    running = lambda mark: subprocess.run(["pgrep", "-f", mark], capture_output=True, text=True).stdout.split()  # noqa: E731
    sessions = lambda: api("GET", "/api/qa-sessions")[1]  # noqa: E731

    def events(raw: bytes) -> list[tuple[str, dict]]:
        return [(e, json.loads(d)) for e, d in re.findall(r"event: ?(\S+)\r?\ndata: ?(.*)", raw.decode())]

    def ask(question: str, sid: str | None = None):
        st, js, raw, _ = api("POST", "/api/chat/completions", {"question": question, "sessionId": sid, "local": {"deviceId": device}})
        got = events(raw) if st == 200 else []
        return st, js, got, next((d["action"] for e, d in got if e == "ask" and d.get("action")), None)

    def answer(sid: str, card: dict, option: str):
        st, js, raw, _ = api("POST", "/api/chat/answer", {"sessionId": sid, "askId": card["askId"], "optionId": option})
        got = events(raw) if st == 200 else []
        return st, js, got, next((d["action"] for e, d in got if e == "ask" and d.get("action")), None)

    def later(fn, *args) -> tuple[threading.Thread, list]:
        """在旁边做，这边好去停它、断它。"""
        out: list = []
        t = threading.Thread(target=lambda: out.append(fn(*args)), daemon=True)
        t.start()
        return t, out

    said = lambda got: "".join(d.get("text", "") for e, d in got if e == "delta")  # noqa: E731
    failed = lambda got: next((d["code"] for e, d in got if e == "error"), None)  # noqa: E731

    api("GET", "/api/auth/me")       # 客户端看到带着新令牌的请求，才知道换了一次登录
    wait("认出是谁", lambda: now()["phase"] != "signed_out")
    s = own("POST", "goose/disable")
    check("关得掉：goose 没了", s["phase"] == "off" and not pids(), (s, pids()))
    n = len(sessions())
    st, js, _, _ = ask("你好")
    check("关着的时候问：说没连上，不建对话，不改到服务器上跑", st == 409 and js["code"] == "LOCAL_NOT_CONNECTED" and len(sessions()) == n, (st, js))

    # 下到一半断过的：接着下；下完核对
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    half = pack.stat().st_size // 2
    (folder / f"goose-{platform}.tgz.part").write_bytes(pack.read_bytes()[:half])
    s = own("POST", "goose/enable")
    check("没有程序的时候先要下载，记得下到哪了", s["phase"] == "need_download" and s["download"]["done"] == half, s)
    own("POST", "goose/download")
    check("接着下完、核对过、连上", at("ready", 60) and binary.stat().st_size == goose.stat().st_size, now())
    calls = [json.loads(ln) for ln in (tmp / "relay/calls.jsonl").read_text().splitlines()]
    check("后端是从断的地方接着发的（206）", any("/package/" in c["path"] and c["status"] == 206 for c in calls))
    s = own("POST", "goose/folder")
    check("工作文件夹是系统窗口里挑的那个", s["folder"] == str(work), s)
    for f in work.iterdir():
        f.unlink()

    # 公司工具：不问，按这个人的权限查
    st, js, got, card = ask(do(["search_knowledge", {"query": "高压釜 密封 垫片"}]))
    sid = next((d["sessionId"] for e, d in got if d.get("sessionId")), None)
    asked = [json.loads(ln) for ln in (model / "requests.jsonl").read_text().splitlines()]
    found = "".join(str(m.get("content")) for m in asked[-1]["body"]["messages"] if m["role"] == "tool")
    check("公司工具不问就查，查得到能看的", st == 200 and card is None and said(got) == "做完了。" and "气密试验" in found, (js, got, found))
    check("看不到比自己密级高的", "底价" not in found and "机密报价" not in found, found)

    # 跑命令、写文件
    command = "pwd > 在哪.txt\necho 第二行 >> 在哪.txt"
    _, _, _, card = ask(do(["shell", {"command": command}]), sid)
    check("跑命令先问：完整的命令、哪台电脑、哪个文件夹", card and card["kind"] == "shell" and card["command"] == command
          and card["folder"] == str(work) and not (work / "在哪.txt").exists(), card)
    st, js, _, _ = api("POST", "/api/chat/answer", {"sessionId": sid, "askId": card["askId"], "optionId": "allow_always"})
    check("「一直允许」不收", st == 422 and not (work / "在哪.txt").exists(), (st, js))
    _, _, got, _ = answer(sid, card, "allow_once")
    lines = (work / "在哪.txt").read_text().splitlines() if (work / "在哪.txt").exists() else []
    check("同意以后在工作文件夹里跑了", said(got) == "做完了。" and len(lines) == 2 and Path(lines[0]).resolve() == work.resolve(), (got, lines))
    st, js, _, _ = answer(sid, card, "allow_once")
    check("同一张卡再点一次不算", st == 409, (st, js))
    target = work / "说明.md"
    write = do(["write", {"path": str(target), "content": "# 说明\n"}])
    _, _, _, card = ask(write, sid)
    _, _, got, _ = answer(sid, card, "reject_once")
    check("写文件先问，不同意就没有写", card["kind"] == "write" and card["content"] == "# 说明\n" and not target.exists() and got[-1][0] == "done", (card, got))
    _, _, _, card = ask(write, sid)
    _, _, got, again = ask("允许这一次", sid)
    check("打字说「允许这一次」不算同意", again is None and not target.exists(), got)
    _, _, _, card = ask(write, sid)
    answer(sid, card, "allow_once")
    check("同意了就写", target.exists() and target.read_text() == "# 说明\n")
    _, _, _, one = ask(do(["edit", {"path": str(target), "before": "说明", "after": "改过"}], ["shell", {"command": "echo 二 > 第二件.txt"}]), sid)
    _, _, _, two = answer(sid, one, "allow_once")
    check("一次两件：一张一张问，后面还有几件写明了", one["kind"] == "edit" and one["waiting"] == 1 and two and two["kind"] == "shell"
          and two["waiting"] == 0 and target.read_text() == "# 说明\n", (one, two))
    answer(sid, two, "reject_once")
    check("只做了同意的那件", target.read_text() == "# 改过\n" and not (work / "第二件.txt").exists(), target.read_text())

    # 停止
    _, _, _, card = ask(do(["shell", {"command": "touch 停1; sleep 33.7; touch 停2"}]), sid)
    t, out = later(answer, sid, card, "allow_once")
    wait("命令开始", lambda: (work / "停1").exists(), 10)
    began = bool(running("sleep 33.7"))
    api("POST", "/api/chat/stop", {"sessionId": sid})
    t.join(15)
    check("跑到一半点停止：命令没了，这一轮结束", began and bool(out) and bool(wait("停", lambda: not running("sleep 33.7"), 5))
          and not (work / "停2").exists(), (began, out))

    # 命令跑到一半断线，再连回来
    old = pids()
    _, _, _, card = ask(do(["shell", {"command": "echo x >> 断线.txt; sleep 34.7; touch 断2"}]), sid)
    t, out = later(answer, sid, card, "allow_once")
    wait("命令开始", lambda: (work / "断线.txt").exists(), 10)
    began = bool(running("sleep 34.7"))
    (tmp / "relay/cut").touch()
    t.join(15)
    check("跑到一半断线：说明断开了，不是「系统出错」", began and out and failed(out[0][2]) == "LOCAL_LINK_LOST", (began, out))
    check("断线以后命令跟着没了", bool(wait("没了", lambda: not running("sleep 34.7"), 8)), running("sleep 34.7"))
    check("自己连回来，换了一份新的 goose", at("ready") and pids() and pids() != old, (now(), old, pids()))
    _, _, got, card = ask("接着做", sid)
    check("在原来的对话里接着问，同意过的命令没有自己再跑一遍", card is None and said(got) == "你好。" and (work / "断线.txt").read_text() == "x\n"
          and not running("sleep 34.7"), (got, card))
    asked = [json.loads(ln) for ln in (model / "requests.jsonl").read_text().splitlines()]
    check("前面说过的话还在", "气密试验" in json.dumps(asked[-1]["body"]["messages"], ensure_ascii=False))

    # 不该到这台电脑上的
    env = subprocess.run(["ps", "-E", "-ww", "-p", ",".join(pids())], capture_output=True).stdout.decode(errors="replace")
    check("goose 看不到真的模型地址和密钥", "OPENAI_API_KEY=" in env and REAL_KEY not in env and f":{MODEL_PORT}" not in env and str(API_PORT) not in env)
    leak = [str(p) for p in cdir.rglob("*") if p.is_file() and p != binary and p.stat().st_size < 50_000_000 and REAL_KEY.encode() in p.read_bytes()]
    check("真的密钥没有落在客户端的文件夹里", not leak, leak)
    check("goose 没往工作文件夹里放自己的东西", {p.name for p in work.iterdir()} == {"在哪.txt", "说明.md", "停1", "断线.txt"}, list(work.iterdir()))

    # 等确认的时候，在普通浏览器里登录了同一个账号
    _, _, _, card = ask(do(["shell", {"command": "touch 顶掉以后"}]), sid)
    js = http("POST", API + "/api/auth/login", {"username": USER, "password": USER_PW}, {"X-Terminal-Id": "browser"})[1]
    web = {"Authorization": f"Bearer {js['token']}", "X-Terminal-Id": "browser"}
    check("在别处登录了：几秒内这边断开、goose 关掉", bool(wait("断开", lambda: now()["phase"] == "signed_out" and not pids(), 15)), (now(), pids()))
    st, js, _, _ = http("POST", API + "/api/chat/answer", {"sessionId": sid, "askId": card["askId"], "optionId": "allow_once"}, web)
    check("原来那张卡作废，事后点不算", st == 409 and not (work / "顶掉以后").exists(), (st, js))
    line = http("GET", API + f"/api/qa-sessions/{sid}/timeline", headers=web)[1]
    check("浏览器里看得到全部历史，写着在哪台电脑", line["local"]["deviceId"] == device and "在哪.txt" in json.dumps(line, ensure_ascii=False), line["local"])
    st, js, _, _ = http("POST", API + "/api/chat/completions", {"question": "接着问", "sessionId": sid}, web)
    check("浏览器里接着问：不行，说出是哪台电脑，没有多出一轮", st == 409 and js["code"] == "LOCAL_NOT_CONNECTED" and js.get("deviceName")
          and len(http("GET", API + f"/api/qa-sessions/{sid}/timeline", headers=web)[1]["turns"]) == len(line["turns"]), (st, js))
    st, _, raw, _ = http("POST", API + "/api/chat/completions", {"question": "在服务器上问"}, web)
    check("浏览器里开新对话照旧在服务器上跑", st == 200 and said(events(raw)) == "你好。" and events(raw)[0][1]["local"] is None, raw.decode()[-400:])

    # 回到客户端，退出登录
    js = http("POST", LOCAL + "/api/auth/login", {"username": USER, "password": USER_PW}, {**cookie, "X-Terminal-Id": TERMINAL})[1]
    me["Authorization"] = f"Bearer {js['token']}"
    api("GET", "/api/auth/me")
    check("重新登录以后自己连上，不用再下", at("ready"), now())
    api("POST", "/api/auth/logout")
    check("退出登录：goose 跟着关", bool(wait("关", lambda: not pids() and now()["phase"] == "signed_out", 8)), (now(), pids()))
    rows = http("GET", API + f"/api/audit/logs?limit=1000&username={USER}", headers=admin)[1]
    actions = {r["action"] for r in rows}
    check("操作记录里有：连上、断开、每一问（带完整的命令）", {"local.link.open", "local.link.close", "qa.local.ask"} <= actions
          and any("sleep 34.7" in (r["detail"] or "") for r in rows if r["action"] == "qa.local.ask"), sorted(actions))
    errs = [e for e in backend_errors() if "和 goose 的连接断了" not in e]   # 断线是故意的
    check("后端日志里没有别的报错", not errs, errs[:5])


if __name__ == "__main__":
    t0 = time.monotonic()
    run(main)
