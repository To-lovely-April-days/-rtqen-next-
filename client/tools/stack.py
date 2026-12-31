"""check-backend.py、check-local.py 共用的：在本机临时起一套真的后端、真的客户端程序（不开窗口）、假中转、假模型。

后端用临时的 SQLite 和文件夹，中转是 cmd/fakerelay（真的 WireGuard，照 nginx 的样子把请求转给后端）。
客户端用 RTQEN_DIR 指到临时文件夹，不碰这台电脑上正在用的 RTQEN（钥匙串、设置、废纸篓都不碰）。
要有 Go（~/.local/go 或 PATH）和 uv（~/.local/bin）。KEEP=1 时留着临时文件夹好查日志；有没过的也留着。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

CLIENT = Path(__file__).resolve().parents[1]
REPO = CLIENT.parent
SERVER = REPO / "server"
HOME = Path.home()
ENV = {**os.environ, "PATH": f"{HOME}/.local/go/bin:{HOME}/.local/bin:{HOME}/.local/node/bin:{os.environ['PATH']}"}
API_PORT, LAN_PORT, UDP_PORT, CLIENT_PORT, MODEL_PORT = 8594, 18094, 51994, 48615, 18594
API, LOCAL = f"http://127.0.0.1:{API_PORT}", f"http://127.0.0.1:{CLIENT_PORT}"
ADMIN_PW, USER, USER_PW = "Check@12345", "zhangsan", "Zhang@12345"
TERMINAL = "check-terminal-1"
REAL_KEY = "real-model-key"

tmp = Path(tempfile.mkdtemp(prefix="rtqen-check-"))
procs: list[subprocess.Popen] = []
bad: list[str] = []
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method: str, url: str, body=None, headers=None, raw=None, ctype=None, timeout: float = 40):
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    h = dict(headers or {})
    if data is not None:
        h["Content-Type"] = ctype or "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        r = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        r = e
    content = r.read()
    try:
        js = json.loads(content) if content else None
    except ValueError:
        js = None
    return r.status, js, content, r.headers


def form(fields: dict[str, str], name: str, data: bytes) -> dict:
    """带一个文件的表单，直接展开给 http() 用。"""
    b = "xxcheckxx"
    head = "".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    head += f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\nContent-Type: text/plain\r\n\r\n'
    return {"raw": head.encode() + data + f"\r\n--{b}--\r\n".encode(), "ctype": f"multipart/form-data; boundary={b}"}


def check(name: str, ok: bool, detail="") -> None:
    print(("通过  " if ok else "不对  ") + name + ("" if ok else f"\n      {str(detail)[:600]}"), flush=True)
    if not ok:
        bad.append(name)


def wait(what: str, fn, seconds: float = 25, every: float = 0.25):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            v = fn()
            if v:
                return v
        except (OSError, ValueError):
            pass
        time.sleep(every)
    return None


def start(name: str, args: list[str], env: dict[str, str], cwd: Path = CLIENT) -> subprocess.Popen:
    log = open(tmp / f"{name}.log", "wb")
    procs.append(subprocess.Popen(args, cwd=cwd, env={**ENV, **env}, stdout=log, stderr=log, start_new_session=True))
    return procs[-1]


def start_backend(extra: dict[str, str] | None = None, relay_env: dict[str, str] | None = None) -> subprocess.Popen:
    """起后端和假中转，返回中转那个进程。"""
    subprocess.run(["go", "build", "-o", str(tmp / "fakerelay"), "./cmd/fakerelay"], cwd=CLIENT, env=ENV, check=True)
    start("backend", ["uv", "run", "uvicorn", "app.main:create_app", "--factory", "--host", "127.0.0.1", "--port",
                      str(API_PORT), "--log-level", "warning"],
          {"DATABASE_URL": f"sqlite+pysqlite:///{tmp}/rtqen.db", "FILES_ROOT": str(tmp / "files"),
           "GOOSE_ROOT": str(tmp / "goose"), "JWT_SIGNING_KEY": "client-check-key-0123456789abcdef0123",
           "SEED_ADMIN_PASSWORD": ADMIN_PW,
           "JWT_ALLOW_INSECURE_DEV_KEY": "true",  # 试验用：不开的话，管理员第一次登录必须先改口令
           "RAGFLOW_URL": "", "RAGFLOW_API_KEY": "",
           "SEED_CONFIG": json.dumps({"app.drive_only": "off", "remote.lan_url": f"http://127.0.0.1:{LAN_PORT}"}),
           **(extra or {})}, SERVER)
    relay = start("relay", [str(tmp / "fakerelay"), str(tmp / "relay")],
                  {"FAKE_BACKEND": API, "FAKE_LAN": f"127.0.0.1:{LAN_PORT}", "FAKE_PORT": str(UDP_PORT), **(relay_env or {})})
    if not wait("后端", lambda: http("GET", API + "/healthz")[0] == 200, 40) or \
            not wait("中转", lambda: (tmp / "relay/doors.txt").exists()):
        sys.exit(f"后端或中转没起来，看 {tmp} 里的日志")
    return relay


def admin_setup() -> tuple[dict[str, str], dict]:
    """管理员：导钥匙、建一个员工账号。返回（管理员的请求头, 导钥匙的结果）。"""
    js = http("POST", API + "/api/auth/login", {"username": "admin", "password": ADMIN_PW}, {"X-Terminal-Id": "a"})[1]
    admin = {"Authorization": f"Bearer {js['token']}", "X-Terminal-Id": "a"}
    st, keys, _, _ = http("POST", API + "/api/ops/remote-keys/import", headers=admin,
                          raw=(tmp / "relay/rtqen-keys-import.json").read_bytes())
    if st != 200:
        sys.exit(f"导钥匙没成：{keys}")
    roles = http("GET", API + "/api/roles", headers=admin)[1]
    role = next(r for r in roles if "corpus.upload" in r["permissions"] and "system.config" not in r["permissions"])
    st, js, _, _ = http("POST", API + "/api/users", {"username": USER, "displayName": "张三", "initialPassword": USER_PW,
                                                    "roleId": role["id"]}, admin)
    if st != 200:
        sys.exit(f"建账号没成：{js}")
    return admin, keys


def start_client(extra: dict[str, str] | None = None) -> tuple[Path, dict[str, str]]:
    """编客户端、起起来（不开窗口）。返回（它的数据文件夹, 带暗号的 cookie）。"""
    doors = (tmp / "relay/doors.txt").read_text()
    subprocess.run(["go", "build", "-ldflags", f"-X main.doors={doors} -X main.version=2026.1.1", "-o", str(tmp / "rtqen"),
                    "./cmd/rtqen"], cwd=CLIENT, env=ENV, check=True)
    cdir = tmp / "client"
    start("client", [str(tmp / "rtqen")], {"RTQEN_DIR": str(cdir), "RTQEN_HEADLESS": "1", "RTQEN_DEBUG": "1",
                                          "RTQEN_PORT": str(CLIENT_PORT), "RTQEN_TARGET": "", "RTQEN_DEV_CONF": "",
                                          **(extra or {})})
    if not wait("客户端", lambda: http("GET", LOCAL + "/__rtqen/ping")[2] == b"rtqen"):
        sys.exit(f"客户端没起来，看 {tmp}/client.log")
    return cdir, {"Cookie": "rtqen_k=" + json.loads((cdir / "config.json").read_text())["secret"]}


def backend_errors() -> list[str]:
    return [ln for ln in (tmp / "backend.log").read_text(errors="replace").splitlines() if "Traceback" in ln or "ERROR" in ln]


def run(main) -> None:
    """跑一遍，跑完把起的都关掉（只关自己起的），打出结果。"""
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
