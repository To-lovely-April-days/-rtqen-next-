"""本机助手的测试：真起一个后端（tests/goose 的 ``live``），替身客户端（``pc.py``）连上来。"""
from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from app.goose.settings import goose_settings
from tests.goose.conftest import fake_services, live  # noqa: F401
from tests.goose.harness import free_port, stop_process, wait_port
from tests.local_goose.pc import Pc


@pytest.fixture()
def model_log(fake_services, monkeypatch):  # noqa: F811
    """换成会照吩咐叫工具的假模型。返回它的日志文件。"""
    port = free_port()
    log_dir = fake_services.log_dir / "local"
    log_dir.mkdir()
    proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("fake_model.py")), str(port), str(log_dir)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_port(port)
        monkeypatch.setattr(goose_settings, "openai_host", f"http://127.0.0.1:{port}")
        yield log_dir / "requests.jsonl"
    finally:
        stop_process(proc)


@pytest.fixture()
def user(make_user):
    return make_user(permissions=["qa.internal"])


@pytest.fixture()
def pcs(live, tmp_path):  # noqa: F811
    """pcs(登录好的 httpx 客户端, **Pc 的参数) → 一台电脑；用完都断开。"""
    made: list[Pc] = []

    def _make(client, **kw) -> Pc:
        folder = tmp_path / f"资料-{uuid.uuid4().hex[:6]}"
        folder.mkdir()
        home = kw.pop("home", None) or tmp_path / f"home-{uuid.uuid4().hex[:6]}"
        kw.setdefault("folder", str(folder))
        headers = {k: client.headers[k] for k in ("Authorization", "X-Terminal-Id")}
        pc = Pc(live.base, headers, home, **kw)
        made.append(pc)
        return pc

    yield _make
    for pc in made:
        pc.drop()
