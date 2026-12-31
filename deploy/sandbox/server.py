"""助手的代码解释器：收一段 Python，在独立进程里跑，返回输出、图和做好的文件。

做文件：请求里的 inputs（对话附件的只读副本）放进 in/；代码把文件写到 out/，跑完收走（最多 3 个，单个 20MB 以内）。

隔离靠四层：
1. 容器：不接外网（compose 里是 internal 网络）、根文件系统只读、只留换用户要的那几项 capability、限内存/CPU/进程数；
2. 用户：大家的代码都在这一个容器里跑，所以**每次运行换一个没人用过的用户编号**（RUN_UIDS 里轮着来）。
   工作文件夹只有这个编号进得去：别人的附件、做出来的文件、进程的内存和环境变量都看不到。
   为了能换用户，这个服务自己用容器里的 root 跑（compose 里只给了 SETUID、SETGID、CHOWN、DAC_OVERRIDE、FOWNER、KILL 六项）；
   用户的代码一换过去就什么特权都没有了，no-new-privileges 也不许它再拿回来；
3. 进程：每次一个新的子进程，限 CPU 时间、内存、单文件大小、进程数。跑完把这个编号名下的进程**全部**杀掉
   （自己脱离出去的也算），再收文件、删工作文件夹，还有它留在 /tmp、/dev/shm 里的东西；
4. 服务：只有 /run 和 /health 两个口，只在容器网络里可见。

不是 root（换不了用户）时不接活，直接说明原因：宁可用不了，也不让各人的代码混在一起跑。
"""
import base64
import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PRELUDE = r'''
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
plt.rcParams["font.sans-serif"] = ["WenQuanYi Micro Hei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
# 模型写的代码常自己设 rcParams["font.sans-serif"] = ["SimHei"] 之类，容器里没有这些字体，中文就成了方框：
# 把常见的中文字体名都指到装好的文泉驿微米黑上，写哪个名字都能显示中文
def __cjk_alias():
    import dataclasses
    from matplotlib import font_manager as fm
    wqy = [f for f in fm.fontManager.ttflist if "WenQuanYi" in f.name]
    if not wqy:
        return
    have = {f.name for f in fm.fontManager.ttflist}
    for alias in ("SimHei", "Microsoft YaHei", "Microsoft JhengHei", "SimSun", "NSimSun", "KaiTi", "FangSong", "STSong", "STHeiti", "STKaiti",
                  "Heiti SC", "PingFang SC", "Songti SC", "Noto Sans CJK SC", "Noto Sans SC", "Noto Serif CJK SC", "Source Han Sans SC",
                  "Source Han Serif SC", "WenQuanYi Zen Hei", "Arial Unicode MS", "Droid Sans Fallback"):
        if alias not in have:
            fm.fontManager.ttflist.append(dataclasses.replace(wqy[0], name=alias))
    # 改成衬线、等宽字体的也带上中文（matplotlib 3.6 起一个字体缺字会往后找）
    for key, base in (("font.serif", "DejaVu Serif"), ("font.monospace", "DejaVu Sans Mono")):
        plt.rcParams[key] = [base, wqy[0].name] + [x for x in plt.rcParams[key] if x not in (base, wqy[0].name)]
try:
    __cjk_alias()
except Exception:
    pass
__n = [0]
def __save(*a, **k):
    __n[0] += 1
    plt.savefig(f"out_{__n[0]}.png", dpi=110, bbox_inches="tight")
    plt.close("all")
plt.show = __save
'''
EPILOGUE = r'''
for __i in plt.get_fignums():
    plt.figure(__i)
    __save()
'''

# 报错里的行号按模型写的代码算：main.py 前面垫了 PRELUDE，要减掉这么多行
PRELUDE_LINES = (PRELUDE + "\n").count("\n")
LINE_RE = re.compile(r'File "/?main\.py", line (\d+)')


def own_lines(text):
    return LINE_RE.sub(lambda m: f'File "代码", line {max(1, int(m.group(1)) - PRELUDE_LINES)}', text)


MAX_OUT = 100_000
MAX_IMG = 1_500_000
MAX_FILE = 20 * 1024 * 1024
MAX_FILES = 3
MAX_BODY = 90 * 1024 * 1024          # 带 3 个 20MB 附件（base64）也放得下
FILE_EXT = (".xlsx", ".docx", ".pptx", ".pdf", ".csv", ".dxf", ".step", ".stp")
# 文本类的文件也交回去（网页、文字、代码）：不做成文件卡，但助手替用户操作电脑时要用（比如把写好的 HTML 通过微信发给别人）。
# 交不交给用户、怎么交由服务器定；这里只管带回去，单个最多 2MB、一次最多 5 个，不占上面 3 个文件的名额
TEXT_EXT = (".html", ".htm", ".txt", ".md", ".json", ".svg", ".xml", ".py", ".js", ".css")
MAX_TEXT = 2 * 1024 * 1024
MAX_TEXTS = 5


def safe_name(name):
    """只留文件名本身，去掉路径和奇怪的字符。"""
    name = os.path.basename(str(name or "")).strip().replace("\x00", "")
    return name[:120] or "file"


# ── 每次运行一个用户编号 ─────────────────────────────

RUN_UIDS = range(20000, 60000)       # 容器里没有别人用的一段；轮完一圈（四万次）才会重复
MAX_RUNNING = 4                      # 同时最多跑几个，别的排队
QUEUE_SECONDS = 20                   # 排队最多等这么久（后端总共多等 30 秒）
RUN_PROCS = 100                      # 每次运行最多几个进程 / 线程。乘上 MAX_RUNNING 要小于 compose 里的 pids_limit
SCRATCH = ("/tmp", "/dev/shm", "/var/tmp")   # 谁都能写的地方：跑完把这次留下的东西扫掉

_slots = threading.BoundedSemaphore(MAX_RUNNING)
_uid_lock = threading.Lock()
_uid_next = 0
_uid_busy = set()


class CannotIsolate(Exception):
    """换不了用户，或者上一次的进程清不掉。"""


def take_uid():
    global _uid_next
    with _uid_lock:
        while True:
            uid = RUN_UIDS[_uid_next % len(RUN_UIDS)]
            _uid_next += 1
            if uid not in _uid_busy:
                _uid_busy.add(uid)
                return uid


def give_uid(uid):
    with _uid_lock:
        _uid_busy.discard(uid)


def uid_pids(uid, proc="/proc"):
    """这个编号名下还活着的进程（僵尸不算：它们已经不会动了，由容器的 init 收走）。"""
    out = []
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(proc, name, "status"), encoding="utf-8", errors="replace") as f:
                fields = dict(line.split(":", 1) for line in f if ":" in line)
        except OSError:
            continue                                   # 刚好没了
        if str(uid) in fields.get("Uid", "").split() and not fields.get("State", "").strip().startswith("Z"):
            out.append(int(name))
    return out


def kill_uid(uid, seconds=10):
    """杀掉这个编号名下的全部进程，直到一个不剩。先全部停住再杀，不停生孩子的也跑不掉。"""
    if uid not in RUN_UIDS:
        raise CannotIsolate("只清运行用的编号")
    deadline = time.time() + seconds
    while True:
        pids = uid_pids(uid)
        if not pids:
            return
        if time.time() > deadline:
            raise CannotIsolate("上一次运行的进程没清干净")
        for sig in (signal.SIGSTOP, signal.SIGKILL):
            for pid in pids:
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    pass
        time.sleep(0.02)


def sweep(uid):
    """这个编号在工作文件夹外面留下的文件：删掉，免得占满，也免得给后来的人埋东西。"""
    for base in SCRATCH:
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for name in names:
            path = os.path.join(base, name)
            try:
                st = os.lstat(path)
                if st.st_uid != uid:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.unlink(path)
            except OSError:
                pass


def limits(cpu_seconds):
    def apply():
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
        resource.setrlimit(resource.RLIMIT_AS, (3072 * 1024 * 1024,) * 2)   # 虚拟内存：CadQuery 的几何内核光加载就要 1 GB 多
        resource.setrlimit(resource.RLIMIT_FSIZE, (20 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        resource.setrlimit(resource.RLIMIT_NPROC, (RUN_PROCS, RUN_PROCS))   # 按用户编号数的，各次运行互不影响
    return apply


def read_own(path, uid, cap):
    """读这次运行自己做出来的文件，最多 cap 字节。返回（大小, 内容）；不是它自己的普通文件返回 None。

    这个服务是 root，用户的代码要是把 out/a.txt 做成指向别处的链接，照着读就把别人的东西交出去了：
    所以不跟链接，打开以后再核一遍是普通文件、主人是这个编号。大小超过 cap 的只给大小。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
            return None
        return st.st_size, f.read() if st.st_size <= cap else b""


def own_dir(path, uid):
    """是不是这次运行自己的真文件夹（代码可能把 out/ 换成了指向别处的链接）。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == uid


def execute(argv, work, env, timeout, uid):
    """用 uid 这个用户跑一条命令。返回（退出码, 输出, 报错, 超时了没有）；返回时它名下的进程已经全部清掉。

    输出写进文件，不用管道：脱离出去的进程会一直占着管道，等它就等不完了。"""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        p = subprocess.Popen(argv, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                             user=uid, group=uid, extra_groups=[], start_new_session=True, umask=0o077,
                             preexec_fn=limits(timeout))
        timed_out = False
        try:
            p.wait(timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            kill_uid(uid)
            p.wait()
        out.seek(0)
        size = err.seek(0, os.SEEK_END)
        err.seek(max(0, size - MAX_OUT))
        return p.returncode, out.read(MAX_OUT * 4).decode("utf-8", "replace")[:MAX_OUT], err.read().decode("utf-8", "replace"), timed_out


def run(code, timeout, inputs=()):
    if os.geteuid() != 0:
        raise CannotIsolate("沙箱没有按要求启动（要用容器里的 root 起，才能给每次运行换用户），请联系管理员")
    if not _slots.acquire(timeout=QUEUE_SECONDS):
        raise CannotIsolate("现在跑代码的人太多，请稍后再试")
    uid = take_uid()
    try:
        return run_as(uid, code, timeout, inputs)
    finally:
        try:
            kill_uid(uid)
            sweep(uid)
        except CannotIsolate:
            # 清不掉就不能再接别人的活：整个容器重来（restart: unless-stopped 会再起一个干净的）
            print("运行留下的进程清不掉，重启沙箱", file=sys.stderr, flush=True)
            os._exit(1)
        give_uid(uid)
        _slots.release()


def run_as(uid, code, timeout, inputs=()):
    work = tempfile.mkdtemp(prefix="run-", dir="/tmp")          # 0700
    started = time.time()
    try:
        for name in ("in", "out"):
            os.mkdir(os.path.join(work, name), 0o700)
            os.chown(os.path.join(work, name), uid, uid)
        for item in list(inputs)[:MAX_FILES]:
            dst = os.path.join(work, "in", safe_name(item.get("name")))
            with open(dst, "wb") as f:
                f.write(base64.b64decode(item.get("data") or ""))
            os.chmod(dst, 0o400)                      # 只读副本：改附件要另存到 out/
            os.chown(dst, uid, uid)
        with open(os.path.join(work, "main.py"), "w", encoding="utf-8") as f:
            f.write(PRELUDE + "\n" + code + "\n" + EPILOGUE)
        os.chown(os.path.join(work, "main.py"), uid, uid)
        os.chown(work, uid, uid)                      # 最后才交出去：上面几步没人能插手
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": work, "MPLCONFIGDIR": work, "PYTHONIOENCODING": "utf-8", "LANG": "C.UTF-8", "TZ": "CST-8",
               # 计算库默认按服务器有几个核开几个线程，核多的机器上会顶到进程数上限
               "OPENBLAS_NUM_THREADS": "2", "OMP_NUM_THREADS": "2", "MKL_NUM_THREADS": "2"}
        returncode, out, err, timed_out = execute([sys.executable, "-I", "main.py"], work, env, timeout, uid)
        error = None
        if timed_out:
            out, error = "", f"运行超过 {timeout} 秒，被停掉了"
        elif returncode != 0:
            # 只留最后一段报错，前面的路径对人没用
            error = own_lines("\n".join(err.strip().splitlines()[-12:]).replace(work, "")) or f"进程退出码 {returncode}"
        images = []
        for name in sorted(os.listdir(work)) if own_dir(work, uid) else []:
            if name.startswith("out_") and name.endswith(".png") and len(images) < 3:
                got = read_own(os.path.join(work, name), uid, MAX_IMG)
                if got and got[0] <= MAX_IMG:
                    images.append("data:image/png;base64," + base64.b64encode(got[1]).decode())
        files, skipped, texts = [], [], 0
        outdir = os.path.join(work, "out")
        for name in sorted(os.listdir(outdir)) if own_dir(outdir, uid) else []:
            got = read_own(os.path.join(outdir, name), uid, MAX_FILE)
            if got is None:
                continue
            size, data = got
            if name.lower().endswith(TEXT_EXT):
                if size > MAX_TEXT:
                    skipped.append(f"{name}（超过 2MB）")
                elif texts >= MAX_TEXTS:
                    skipped.append(f"{name}（文本类的一次最多 {MAX_TEXTS} 个）")
                else:
                    texts += 1
                    files.append({"name": name, "size": size, "data": base64.b64encode(data).decode()})
            elif not name.lower().endswith(FILE_EXT):
                skipped.append(f"{name}（只收 xlsx、docx、pptx、pdf、csv）")
            elif size > MAX_FILE:
                skipped.append(f"{name}（超过 20MB）")
            elif len(files) - texts >= MAX_FILES:
                skipped.append(f"{name}（一次最多 {MAX_FILES} 个）")
            else:
                files.append({"name": name, "size": size, "data": base64.b64encode(data).decode()})
        return {"stdout": out, "error": error, "images": images, "files": files, "skipped": skipped,
                "seconds": round(time.time() - started, 2)}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def read_body(handler, limit):
    """读请求体：带 Content-Length 的按长度读；分块发来的（Transfer-Encoding: chunked）逐块拼起来。超过 limit 返回 None。"""
    if (handler.headers.get("Transfer-Encoding") or "").lower() == "chunked":
        out = bytearray()
        while True:
            size = int(handler.rfile.readline().strip().split(b";")[0] or b"0", 16)
            if size == 0:
                handler.rfile.readline()
                return bytes(out)
            out += handler.rfile.read(size)
            handler.rfile.readline()
            if len(out) > limit:
                return None
    n = int(handler.headers.get("Content-Length") or 0)
    if n > limit:
        return None
    return handler.rfile.read(n) if n else b""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            ok = os.geteuid() == 0
            self._send(200 if ok else 503, {"ok": ok})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/run":
            return self._send(404, {"error": "not found"})
        raw = read_body(self, MAX_BODY)
        if raw is None:
            return self._send(413, {"error": "代码和附件太大"})
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "不是 JSON"})
        code = str(body.get("code") or "")
        timeout = max(5, min(int(body.get("timeout") or 30), 120))
        if len(code) > 200_000:
            return self._send(413, {"error": "代码太长"})
        inputs = body.get("inputs") or []
        if not isinstance(inputs, list):
            return self._send(400, {"error": "inputs 要是列表"})
        try:
            result = run(code, timeout, inputs)
        except CannotIsolate as e:
            # 按「跑出错了」回：后端会把这句话原样告诉助手和用户
            result = {"stdout": "", "error": str(e), "images": [], "files": [], "skipped": [], "seconds": 0}
        self._send(200, result)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
