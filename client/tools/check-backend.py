#!/usr/bin/env python3
"""拿真的客户端程序（不开窗口）对着真的后端走一遍：登录换钥匙、经通道访问、本地同步、内网直连、收回钥匙。

    python3 tools/check-backend.py            （在 client 文件夹里跑，约一分钟）

全在本机：后端用临时的 SQLite 和文件夹，中转是 cmd/fakerelay（真的 WireGuard，照 nginx 的样子把请求转给后端）。
客户端用 RTQEN_DIR 指到临时文件夹，不碰这台电脑上正在用的 RTQEN（钥匙串、设置、废纸篓都不碰）。
跑完最后打一张表：客户端实际调了后端的哪些地址、各回了什么。
要有 Go（~/.local/go 或 PATH）和 uv（~/.local/bin）。KEEP=1 时留着临时文件夹好查日志。
"""
from __future__ import annotations

import base64
import collections
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

CLIENT = Path(__file__).resolve().parents[1]
SERVER = CLIENT.parent / "server"
HOME = Path.home()
ENV = {**os.environ, "PATH": f"{HOME}/.local/go/bin:{HOME}/.local/bin:{os.environ['PATH']}"}
API_PORT, LAN_PORT, UDP_PORT, CLIENT_PORT = 8594, 18094, 51994, 48615
API, LOCAL = f"http://127.0.0.1:{API_PORT}", f"http://127.0.0.1:{CLIENT_PORT}"
ADMIN_PW, USER, USER_PW = "Check@12345", "zhangsan", "Zhang@12345"
TERMINAL = "check-terminal-1"

tmp = Path(tempfile.mkdtemp(prefix="rtqen-check-"))
procs: list[subprocess.Popen] = []
bad: list[str] = []
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method: str, url: str, body=None, headers=None, raw=None, ctype=None):
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    h = dict(headers or {})
    if data is not None:
        h["Content-Type"] = ctype or "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        r = opener.open(req, timeout=40)
    except urllib.error.HTTPError as e:
        r = e
    content = r.read()
    try:
        js = json.loads(content) if content else None
    except ValueError:
        js = None
    return r.status, js, content, r.headers


def check(name: str, ok: bool, detail="") -> None:
    print(("通过  " if ok else "不对  ") + name + ("" if ok else f"\n      {str(detail)[:600]}"), flush=True)
    if not ok:
        bad.append(name)


def wait(what: str, fn, seconds: float = 25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            v = fn()
            if v:
                return v
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    return None


def start(name: str, args: list[str], env: dict[str, str], cwd: Path = CLIENT) -> None:
    log = open(tmp / f"{name}.log", "wb")
    procs.append(subprocess.Popen(args, cwd=cwd, env={**ENV, **env}, stdout=log, stderr=log, start_new_session=True))


def main() -> None:
    # ── 起三样 ──
    subprocess.run(["go", "build", "-o", str(tmp / "fakerelay"), "./cmd/fakerelay"], cwd=CLIENT, env=ENV, check=True)
    start("backend", ["uv", "run", "uvicorn", "app.main:create_app", "--factory", "--host", "127.0.0.1", "--port",
                      str(API_PORT), "--log-level", "warning"],
          {"DATABASE_URL": f"sqlite+pysqlite:///{tmp}/rtqen.db", "FILES_ROOT": str(tmp / "files"),
           "GOOSE_ROOT": str(tmp / "goose"), "JWT_SIGNING_KEY": "client-check-key-0123456789abcdef0123",
           "SEED_ADMIN_PASSWORD": ADMIN_PW,
           "JWT_ALLOW_INSECURE_DEV_KEY": "true",  # 试验用：不开的话，管理员第一次登录必须先改口令
           "RAGFLOW_URL": "", "RAGFLOW_API_KEY": "",
           "SEED_CONFIG": json.dumps({"app.drive_only": "off", "remote.lan_url": f"http://127.0.0.1:{LAN_PORT}"})}, SERVER)
    start("relay", [str(tmp / "fakerelay"), str(tmp / "relay")],
          {"FAKE_BACKEND": API, "FAKE_LAN": f"127.0.0.1:{LAN_PORT}", "FAKE_PORT": str(UDP_PORT)})
    if not wait("后端", lambda: http("GET", API + "/healthz")[0] == 200, 40) or \
            not wait("中转", lambda: (tmp / "relay/doors.txt").exists()):
        sys.exit(f"后端或中转没起来，看 {tmp} 里的日志")

    # ── 管理员：导钥匙、建人 ──
    st, js, _, _ = http("POST", API + "/api/auth/login", {"username": "admin", "password": ADMIN_PW}, {"X-Terminal-Id": "a"})
    admin = {"Authorization": f"Bearer {js['token']}", "X-Terminal-Id": "a"}
    st, js, _, _ = http("POST", API + "/api/ops/remote-keys/import", headers=admin,
                        raw=(tmp / "relay/rtqen-keys-import.json").read_bytes())
    check("后台导入钥匙文件（deploy/wg-relay 那种格式）", st == 200 and js["doors"] == 1 and js["keys"] == 6, js)
    roles = http("GET", API + "/api/roles", headers=admin)[1]
    role = next(r for r in roles if "corpus.upload" in r["permissions"] and "system.config" not in r["permissions"])
    st, js, _, _ = http("POST", API + "/api/users", {"username": USER, "displayName": "张三", "initialPassword": USER_PW,
                                                    "roleId": role["id"]}, admin)
    if st != 200:
        sys.exit(f"建账号没成：{js}")

    # ── 客户端 ──
    doors = (tmp / "relay/doors.txt").read_text()
    subprocess.run(["go", "build", "-ldflags", f"-X main.doors={doors} -X main.version=2026.1.1", "-o", str(tmp / "rtqen"),
                    "./cmd/rtqen"], cwd=CLIENT, env=ENV, check=True)
    cdir = tmp / "client"
    goose = next(iter(sorted((CLIENT.parent / "spike/goose/node_modules/@aaif").glob("goose-binary-*/bin/goose*"))), None)
    start("client", [str(tmp / "rtqen")], {"RTQEN_LOCAL_GOOSE": "1", "RTQEN_GOOSE_BIN": str(goose or ""),
                                          "RTQEN_DIR": str(cdir), "RTQEN_HEADLESS": "1", "RTQEN_DEBUG": "1",
                                          "RTQEN_PORT": str(CLIENT_PORT), "RTQEN_TARGET": "", "RTQEN_DEV_CONF": ""})
    if not wait("客户端", lambda: http("GET", LOCAL + "/__rtqen/ping")[2] == b"rtqen"):
        sys.exit(f"客户端没起来，看 {tmp}/client.log")
    cookie = {"Cookie": "rtqen_k=" + json.loads((cdir / "config.json").read_text())["secret"]}
    own = lambda m, p, b=None: http(m, LOCAL + "/__rtqen/" + p, b, cookie)  # noqa: E731
    phase = lambda: own("GET", "status")[1]["phase"]  # noqa: E731

    check("没带暗号的进不了本机入口", http("GET", LOCAL + "/api/auth/me")[0] == 403)
    s = own("GET", "status")[1]
    check("第一次打开：没有钥匙、能用账号登录", s["phase"] == "need_key" and s["canEnroll"] is True, s)

    # 登录换钥匙
    st, js, _, _ = own("POST", "enroll", {"username": USER, "password": "不对的", "terminalId": TERMINAL})
    check("口令不对：把后端的话原样给用户看", st == 400 and js["message"] == "账号或口令不正确", (st, js))
    st, js, _, _ = own("POST", "enroll", {"username": USER, "password": USER_PW, "terminalId": TERMINAL})
    login = (js or {}).get("login") or {}
    check("登录换钥匙：拿到令牌、个人信息、一把钥匙", st == 200 and login.get("token") and login["profile"]["username"] == USER
          and "supersededOther" in login and (cdir / "key.bin").exists(), js)
    check("换上自己的钥匙以后连上了", bool(wait("连接", lambda: phase() == "ok")), own("GET", "status")[1])
    me = {**cookie, "Authorization": f"Bearer {login.get('token')}", "X-Terminal-Id": TERMINAL}
    api = lambda m, p, b=None, **k: http(m, LOCAL + p, b, me, **k)  # noqa: E731
    st, js, _, _ = api("GET", "/api/auth/me")
    check("网页的请求经通道到后端，认得是谁", st == 200 and js["username"] == USER, js)
    audit = http("GET", API + "/api/audit?page=1&pageSize=50", headers=admin)
    check("后端记下的来访地址是通道地址（10.8.0.x）", b"10.8.0.250" in audit[2] or audit[0] == 404, audit[2][:300])
    check("客户端更新提醒要的接口", set(api("GET", "/api/remote/client")[1]) == {"version", "note"})

    # ── 本地同步 ──
    uid = api("GET", "/api/drive/people")[1]["me"]["id"]
    folder = api("POST", "/api/drive/folders", {"name": "技术协议"})[1]

    def web_upload(name: str, data: bytes, folder_id: str):
        b = "xxcheckxx"
        raw = (f'--{b}\r\nContent-Disposition: form-data; name="folderId"\r\n\r\n{folder_id}\r\n--{b}\r\nContent-Disposition: '
               f'form-data; name="file"; filename="{name}"\r\nContent-Type: text/plain\r\n\r\n').encode() + data + f"\r\n--{b}--\r\n".encode()
        return api("POST", "/api/drive/files", raw=raw, ctype=f"multipart/form-data; boundary={b}")

    st, js, _, _ = web_upload("服务器上的.txt", "网页传的".encode(), folder["id"])
    check("网页经客户端上传", st == 200 and js["fileName"] == "服务器上的.txt", js)
    known = wait("同步认出是谁", lambda: own("GET", "sync/status")[1]["sync"]["user"] == "张三")
    check("同步认出现在登录的是谁", bool(known), own("GET", "sync/status")[1])
    # 和「本地同步」那一页一样：先等清单出来（有哪些最外层文件夹可勾），再开
    tops = wait("文件夹清单", lambda: folder["id"] in [t["id"] for t in own("GET", "sync/status")[1]["sync"]["tops"]], 30)
    check("列出服务器上可以勾选的文件夹", bool(tops), own("GET", "sync/status")[1]["sync"])
    st, js, _, _ = own("POST", "sync/setup", {"path": str(tmp / "pc"), "picks": [folder["id"]]})
    check("开启同步", st == 200, js)
    root = tmp / "pc" / "RTQEN资料夹" / "技术协议"
    got = wait("下载", lambda: (root / "服务器上的.txt").read_bytes() if (root / "服务器上的.txt").exists() else None)
    check("服务器上的文件下到电脑上，一字不差", got == "网页传的".encode(), got)

    def tree() -> dict[str, dict]:
        """服务器上「技术协议」下面现在有什么：相对路径 → 那一行。"""
        out, folders = {}, api("GET", f"/api/drive/{uid}/folders")[1]
        paths = {folder["id"]: ""}
        for _ in range(4):
            for f in folders:
                if f["parentId"] in paths:
                    paths[f["id"]] = paths[f["parentId"]] + f["name"] + "/"
        for fid, p in paths.items():
            if p:
                out[p] = {}
            for x in (api("GET", f"/api/drive/{uid}/items?folderId={fid}")[1] or {}).get("files", []):
                out[p + x["fileName"]] = x
        return out

    (root / "新的").mkdir()
    (root / "新的" / "电脑上写的.txt").write_text("第一版", encoding="utf-8")
    v1 = wait("上传", lambda: tree().get("新的/电脑上写的.txt"))
    check("电脑上新建文件夹、放文件：传上去了", bool(v1) and v1["version"] == 1, tree())
    (root / "新的" / "电脑上写的.txt").write_text("第二版，长一点", encoding="utf-8")
    v2 = wait("新版本", lambda: (x := tree().get("新的/电脑上写的.txt")) and x["version"] == 2 and x)
    check("电脑上改了：当新版本传上去", bool(v2), tree())
    (root / "新的" / "电脑上写的.txt").rename(root / "改了名.txt")
    moved = wait("改名", lambda: tree().get("改了名.txt"))
    check("电脑上改名、挪文件夹：服务器上跟着改，编号不变", bool(moved) and bool(v2) and moved["id"] == v2["id"], tree())
    (root / "改了名.txt").unlink()
    check("电脑上删了：服务器上那份进最近删除", bool(wait("删", lambda: "改了名.txt" not in tree()))
          and "改了名.txt" in json.dumps(api("GET", "/api/drive/trash")[1], ensure_ascii=False), tree())
    (root / "新的").rmdir()
    check("电脑上删文件夹：服务器上跟着删", bool(wait("删文件夹", lambda: "新的/" not in tree())), tree())
    doc = tree()["服务器上的.txt"]["id"]
    check("网页上删文件", api("DELETE", f"/api/drive/files/{doc}")[0] == 204)
    own("POST", "sync/retry", {})
    check("服务器上删了：电脑上那份进回收站", bool(wait("回收", lambda: not (root / "服务器上的.txt").exists(), 45))
          and any("服务器上的.txt" in p.name for p in (cdir / "trash").glob("*")))
    skipped = wait("同步歇下来", lambda: (x := own("GET", "sync/status")[1])["sync"]["phase"] == "ok" and x) or own("GET", "sync/status")[1]
    check("同步没有报错，也没有跳过的", skipped["sync"]["phase"] == "ok" and not skipped["sync"]["skipped"], skipped["sync"])
    check("人在公司：对上暗号，同步改走内网直连", skipped["direct"] is True, skipped)
    st, js, _, _ = http("POST", LOCAL + "/api/remote/lan-proof", {"uid": uid, "nonce": "ab" * 32}, cookie)
    check("经中转来的题后端不答", st == 403 and js["code"] == "NOT_ON_LAN", js)

    # ── 本机助手：只有开、关（和公司服务器还没接上）──
    pids = lambda: subprocess.run(["pgrep", "-f", f"{goose} serve"], capture_output=True, text=True).stdout.split()  # noqa: E731
    if goose:
        before = set(pids())
        st, js, _, _ = own("POST", "goose/start", {})
        s, _, raw, _ = own("GET", "goose/status")
        check("本机助手起得来，状态里没有端口和密钥", st == 200 and json.loads(raw) == {"supported": True, "phase": "running", "error": ""}, (js, raw))
        check("数据放在这个账号自己的文件夹里", (cdir / "goose" / uid / "root" / "data").is_dir())
        ours = set(pids()) - before
        check("关得掉", own("POST", "goose/stop", {})[0] == 200 and bool(ours) and not ours & set(pids()), ours)
        own("POST", "goose/start", {})
        ours = set(pids()) - before
    else:
        print("跳过  这台电脑上没有 goose，本机助手没试")

    # ── 退出、别处登录、收回钥匙 ──
    http("POST", API + "/api/auth/login", {"username": USER, "password": USER_PW}, {"X-Terminal-Id": "another"})
    st, js, _, _ = api("GET", "/api/auth/me")
    check("在别处登录了：这边收到 SESSION_SUPERSEDED", st == 401 and js["code"] == "SESSION_SUPERSEDED", js)
    st, js, _, _ = http("POST", LOCAL + "/api/auth/login", {"username": USER, "password": USER_PW}, {**cookie, "X-Terminal-Id": TERMINAL})
    me["Authorization"] = f"Bearer {js['token']}"
    check("在客户端里重新登录", st == 200 and api("GET", "/api/auth/me")[0] == 200, js)
    check("退出登录", api("POST", "/api/auth/logout")[0] == 204
          and bool(wait("退出", lambda: own("GET", "sync/status")[1]["sync"]["phase"] == "need_login", 8)))
    if goose:
        check("退出登录以后本机助手跟着关", bool(ours) and bool(wait("goose 关", lambda: not ours & set(pids()), 8)), ours)
    keys = http("GET", API + "/api/ops/remote-keys", headers=admin)[1]
    mine = next(k for k in keys["items"] if k["username"] == USER)
    http("POST", API + f"/api/ops/remote-keys/{mine['id']}/revoke", headers=admin)
    api("GET", "/api/auth/me")
    s = wait("收回", lambda: (x := own("GET", "status")[1])["phase"] == "need_key" and x)
    check("管理员收回钥匙：客户端删掉钥匙、回到登录页、写明原因", bool(s) and "失效" in s["notice"] and not (cdir / "key.bin").exists(), s)
    st, js, _, _ = own("POST", "enroll", {"username": USER, "password": USER_PW, "terminalId": TERMINAL})
    check("重新登录领到新的钥匙", st == 200 and bool(wait("再连上", lambda: phase() == "ok")), js)

    # ── 客户端实际调了哪些 ──
    seen: dict[tuple[str, str], collections.Counter] = collections.defaultdict(collections.Counter)
    for line in (tmp / "relay/calls.jsonl").read_text().splitlines():
        c = json.loads(line)
        seen[(c["method"], re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "{编号}", c["path"]))][f"{'内网' if c['via'] == 'lan' else '通道'} {c['status']}"] += 1
    print("\n经过中转和内网入口的请求（方法、地址、从哪来、回了几号 × 次数）")
    for (m, p), n in sorted(seen.items(), key=lambda x: x[0][1]):
        print(f"  {m:6} {p:40} {'，'.join(f'{k} ×{v}' for k, v in sorted(n.items()))}")
    errs = [ln for ln in (tmp / "backend.log").read_text(errors="replace").splitlines() if "Traceback" in ln or "ERROR" in ln]
    check("后端日志里没有报错", not errs, errs[:5])


if __name__ == "__main__":
    t0 = time.monotonic()
    try:
        main()
    finally:
        for p in reversed(procs):
            p.terminate()
        for p in procs:
            try:
                p.wait(8)
            except subprocess.TimeoutExpired:
                p.kill()
        if os.environ.get("KEEP") or bad or sys.exc_info()[0]:
            print(f"日志在 {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{len(bad)} 项不对：{bad}" if bad else "\n全部通过", f"（{time.monotonic() - t0:.0f} 秒）")
    sys.exit(1 if bad else 0)
