"""跑代码的沙箱（deploy/sandbox/server.py）：每次运行换一个用户，跑完清干净。

换用户、杀进程要 Linux 容器里的 root，这里没有：测的是围着它的那些判断（谁的文件能收、清的是谁、换不了用户时不接活），
真的在容器里隔不隔得开，要到服务器上照 README「沙箱隔开没有」那一段试。
"""
from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("rtqen_sandbox_server", Path(__file__).resolve().parents[1] / "sandbox" / "server.py")
sandbox = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sandbox)
ME = os.getuid()


@pytest.mark.skipif(ME == 0, reason="要用普通用户跑")
def test_不是_root_就不接活():
    with pytest.raises(sandbox.CannotIsolate, match="没有按要求启动"):
        sandbox.run("print(1)", 5)


def test_同时跑的几份用的编号不一样_还回来的不马上再用():
    a, b = sandbox.take_uid(), sandbox.take_uid()
    try:
        assert a != b and {a, b} <= set(sandbox.RUN_UIDS)
        sandbox.give_uid(a)
        c = sandbox.take_uid()
        assert c not in (a, b)
        sandbox.give_uid(c)
    finally:
        sandbox.give_uid(b)
    assert sandbox._uid_busy == set()


def _proc(root: Path, pid: int, uid: int, state: str = "S (sleeping)") -> None:
    (root / str(pid)).mkdir(parents=True)
    (root / str(pid) / "status").write_text(f"Name:\tpython\nState:\t{state}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")


def test_只清这个编号名下的进程(tmp_path, monkeypatch):
    for pid, uid, state in ((11, 20001, "S (sleeping)"), (12, 20001, "Z (zombie)"), (13, 20002, "R (running)"), (1, 0, "S (sleeping)")):
        _proc(tmp_path, pid, uid, state)
    (tmp_path / "meminfo").write_text("x")
    assert sandbox.uid_pids(20001, str(tmp_path)) == [11]

    alive, sent = {11, 14}, []

    def kill(pid, sig):
        sent.append((pid, sig))
        if sig == signal.SIGKILL:
            alive.discard(pid)

    monkeypatch.setattr(sandbox, "uid_pids", lambda uid: sorted(alive))
    monkeypatch.setattr(sandbox.os, "kill", kill)
    sandbox.kill_uid(20001)
    assert alive == set() and sent == [(11, signal.SIGSTOP), (14, signal.SIGSTOP), (11, signal.SIGKILL), (14, signal.SIGKILL)]
    for uid in (0, 1000, ME):                                    # 写错了也不会去杀别人的
        with pytest.raises(sandbox.CannotIsolate):
            sandbox.kill_uid(uid)
    alive.add(15)
    monkeypatch.setattr(sandbox.os, "kill", lambda pid, sig: None)
    with pytest.raises(sandbox.CannotIsolate, match="没清干净"):
        sandbox.kill_uid(20001, seconds=0.05)


def test_只收它自己做的普通文件(tmp_path):
    secret = tmp_path / "别人的附件.txt"
    secret.write_text("机密")
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.txt").write_text("好的")
    (out / "link.txt").symlink_to(secret)
    os.mkfifo(out / "pipe.txt")                                  # 打开它会一直等着
    assert sandbox.read_own(str(out / "a.txt"), ME, 100) == (6, "好的".encode())
    assert sandbox.read_own(str(out / "a.txt"), ME, 3) == (6, b"")
    assert sandbox.read_own(str(out / "link.txt"), ME, 100) is None
    assert sandbox.read_own(str(out / "pipe.txt"), ME, 100) is None
    assert sandbox.read_own(str(out / "a.txt"), ME + 1, 100) is None        # 主人不是它
    (tmp_path / "swapped").symlink_to(out)
    assert sandbox.own_dir(str(out), ME) and not sandbox.own_dir(str(tmp_path / "swapped"), ME)
    assert not sandbox.own_dir(str(out), ME + 1)


def test_外面留下的东西扫掉(tmp_path, monkeypatch):
    (tmp_path / "left").mkdir()
    (tmp_path / "left" / "x").write_text("x")
    (tmp_path / "f").write_text("x")
    monkeypatch.setattr(sandbox, "SCRATCH", (str(tmp_path), str(tmp_path / "no-such")))
    sandbox.sweep(ME + 1)
    assert len(list(tmp_path.iterdir())) == 2
    sandbox.sweep(ME)
    assert list(tmp_path.iterdir()) == []


@pytest.fixture()
def as_me(monkeypatch):
    """不换用户地跑一遍（只看收文件、报错这些还对不对）。"""
    popen = subprocess.Popen
    killed = []

    def fake(argv, **kw):
        assert kw["user"] == kw["group"] == ME and kw["extra_groups"] == [] and kw["start_new_session"] is True
        for k in ("user", "group", "extra_groups", "preexec_fn"):
            kw.pop(k)
        fake.p = popen(argv, **kw)
        return fake.p

    def kill_uid(uid, seconds=10):
        killed.append(uid)
        if fake.p.poll() is None:
            os.killpg(fake.p.pid, signal.SIGKILL)

    monkeypatch.setattr(sandbox.subprocess, "Popen", fake)
    monkeypatch.setattr(sandbox, "kill_uid", kill_uid)
    monkeypatch.setattr(sandbox.os, "chown", lambda *a: None)
    monkeypatch.setattr(sandbox, "PRELUDE", "")
    monkeypatch.setattr(sandbox, "PRELUDE_LINES", 1)
    monkeypatch.setattr(sandbox, "EPILOGUE", "")
    return killed


def test_跑一段代码_附件和做好的文件照旧(as_me):
    code = ("import os\nprint(open('in/数据.csv').read())\nopen('out/结果.csv','w').write('1,2')\nopen('out/x.bin','w').write('?')\n"
            "os.symlink('/etc/hosts','out/hosts.txt')\n")
    r = sandbox.run_as(ME, code, 10, [{"name": "../数据.csv", "data": "YSxi"}])
    assert r["error"] is None and r["stdout"].strip() == "a,b"
    assert [f["name"] for f in r["files"]] == ["结果.csv"] and r["skipped"] == ["x.bin（只收 xlsx、docx、pptx、pdf、csv）"]
    assert as_me == [ME]                                         # 收文件之前先把进程清掉
    r = sandbox.run_as(ME, "x = 1\nraise ValueError('不对')", 10)
    assert "ValueError: 不对" in r["error"] and "/run-" not in r["error"]
    assert sandbox.own_lines('  File "/main.py", line 3, in <module>') == '  File "代码", line 2, in <module>'


def test_脱离出去的进程不耽误返回_超时照样停(as_me):
    code = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])\nprint('完了')"
    r = sandbox.run_as(ME, code, 5)
    assert r["stdout"].strip() == "完了" and r["seconds"] < 4
    os.killpg(sandbox.subprocess.Popen.p.pid, signal.SIGKILL)      # 真的沙箱按编号清，这里替它清掉
    r = sandbox.run_as(ME, "while True: pass", 1)
    assert "超过 1 秒" in r["error"]


def test_容器的参数和程序对得上():
    import yaml

    deploy = Path(__file__).resolve().parents[1]
    svc = yaml.safe_load((deploy / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["sandbox"]
    assert svc["cap_drop"] == ["ALL"] and "no-new-privileges:true" in svc["security_opt"] and svc["init"] is True
    assert set(svc["cap_add"]) == {"SETUID", "SETGID", "CHOWN", "DAC_OVERRIDE", "FOWNER", "KILL"}
    assert sandbox.MAX_RUNNING * sandbox.RUN_PROCS < svc["pids_limit"]
    dockerfile = (deploy / "sandbox" / "Dockerfile").read_text(encoding="utf-8")
    assert not [ln for ln in dockerfile.splitlines() if ln.startswith("USER ")]
    assert sys.version_info >= (3, 9)
