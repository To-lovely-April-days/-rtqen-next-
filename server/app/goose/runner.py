"""每人一份 goose：谁来起、起在哪、什么时候关。

``GooseRunner`` 是接口，两种实现：``LocalProcessRunner``（本机进程，写在这里）和
``DockerRunner``（每人一个容器，写在 docker_runner.py；配置 ``GOOSE_RUNNER=docker`` 时用）。

用法::

    runner = get_runner()
    inst = await runner.ensure(user_id)        # 这个人的 goose（没起就起，等它能用）
    acp = await inst.acp()                     # 连好的 ACP 连接（一份 goose 共用一条）
    with inst.using():                         # 正在用：这期间不会被当成闲置关掉
        ...

应用退出时 ``await runner.shutdown()`` 把起过的都关掉。
"""
from __future__ import annotations

import asyncio
import atexit
import contextlib
import logging
import os
import secrets
import shutil
import socket
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.goose.acp import AcpClient
from app.goose.model import NOT_CONFIGURED, ModelConfig, env_model, read_model
from app.goose.settings import goose_settings, resolve_goose_bin

log = logging.getLogger("rtqen.goose.runner")


class GooseUnavailable(Exception):
    """goose 起不来（没装、没配模型、启动超时）。话是给人看的。"""


@dataclass
class GooseInstance:
    """一个人的那份 goose。"""

    user_key: str
    ws_url: str                    # ws://127.0.0.1:端口/acp?token=密钥
    http_url: str                  # http://127.0.0.1:端口
    root_dir: Path                 # GOOSE_PATH_ROOT
    work_dir: Path                 # 工作文件夹（每个对话在里面各有一个子文件夹）
    started_at: float = field(default_factory=time.monotonic)
    last_used: float = field(default_factory=time.monotonic)
    active: int = 0                # 正在答的有几轮
    # 这一份 goose 里已经开过的会话：goose 会话编号 → 给它的身份令牌什么时候到期（秒）
    opened: dict[str, float] = field(default_factory=dict)
    # 这些会话的令牌是哪一次登录发的：换了登录就要重开会话、换新令牌（旧的已经作废）
    logins: dict[str, uuid.UUID | None] = field(default_factory=dict)
    model: ModelConfig | None = None       # 起来时用的模型；None = 不知道（认回来的容器、测试里的假 goose）
    process: Any = None
    _acp: AcpClient | None = None
    _acp_lock: asyncio.Lock | None = None

    def touch(self) -> None:
        self.last_used = time.monotonic()

    @contextlib.contextmanager
    def using(self) -> Iterator["GooseInstance"]:
        self.active += 1
        self.touch()
        try:
            yield self
        finally:
            self.active -= 1
            self.touch()

    def outdated(self, wanted: ModelConfig | None) -> bool:
        """设置里换了模型、又没有正在答的：该关掉重起了。"""
        return self.active <= 0 and wanted is not None and self.model is not None and self.model != wanted

    @property
    def alive(self) -> bool:
        return self.process is None or self.process.returncode is None

    def session_dir(self, name: str) -> Path:
        """某个对话的工作文件夹（没有就建）。"""
        d = self.work_dir / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def acp(self) -> AcpClient:
        if self._acp_lock is None:
            self._acp_lock = asyncio.Lock()
        async with self._acp_lock:
            if self._acp is None or not self._acp.connected:
                client = AcpClient(self.ws_url)
                await client.connect()
                self._acp = client
                self.opened.clear()          # 换了连接：会话要重新开一下
            return self._acp

    async def close_acp(self) -> None:
        client, self._acp = self._acp, None
        if client is not None:
            await client.close()


class GooseRunner(ABC):
    """管每个人那份 goose 的接口。"""

    @abstractmethod
    async def ensure(self, user_id: uuid.UUID | str) -> GooseInstance:
        """这个人的 goose：没起就起，等到能用再返回。起不来抛 GooseUnavailable。"""

    @abstractmethod
    def get(self, user_id: uuid.UUID | str) -> GooseInstance | None:
        """已经起着的那份；没有返回 None（不会去起）。"""

    @abstractmethod
    async def stop(self, user_id: uuid.UUID | str) -> None:
        """关掉这个人的那份（没起着就什么都不做）。"""

    @abstractmethod
    async def reap_idle(self) -> list[str]:
        """把闲置太久的关掉，返回关了谁的。"""

    @abstractmethod
    async def shutdown(self) -> None:
        """应用退出：全部关掉。"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# 交给 goose 的环境变量：只带这几样系统的，后端自己的（数据库地址、登录密钥……）一个都不带，
# 免得模型跑命令时读到
# goose 每次都把「现在几点」告诉模型，助手写「今天」靠它。容器里默认是 UTC，早上 8 点以前会写成前一天，所以定成北京时间。
# 写成 CST-8（比 UTC 早 8 小时），不写 Asia/Shanghai：小镜像里不一定装了时区数据，这种写法不用查数据
GOOSE_TZ = "CST-8"



def block_model_catalog(root_dir: Path) -> None:
    """不让 goose 换模型清单，起它之前叫。

    goose 1.64.0 一起来就去 models.dev 下一份模型清单，下完当场换上。换的那一刻要是正好第一次新开对话，它自己锁死
    （同一把读锁拿了两次，中间排进一个要写的），这份 goose 从此开不了对话。没有开关能关掉这个下载；
    在它放清单的地方占一个空文件，清单存不下，就走不到换的那一步。清单我们用不着：模型是公司自己的。
    """
    at = root_dir / "data" / "model_catalog"
    if at.is_file():
        return
    if at.is_dir():                                     # 以前下过的，只是缓存
        shutil.rmtree(at)
    at.parent.mkdir(parents=True, exist_ok=True)
    at.touch()


_PASS_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "USER", "LOGNAME", "SHELL",
             "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
             "SSL_CERT_FILE", "SSL_CERT_DIR")


class LocalProcessRunner(GooseRunner):
    """本机进程：每人起一个 ``goose serve``，各自的数据目录、工作文件夹、随机端口、随机密钥。"""

    def __init__(self, *, root: str | Path | None = None, goose_bin: str | None = None,
                 idle_minutes: float | None = None, start_timeout: float | None = None,
                 extra_env: dict[str, str] | None = None) -> None:
        self.root = Path(root or goose_settings.goose_root).expanduser().resolve()
        self._goose_bin = goose_bin
        self.idle_seconds = (goose_settings.goose_idle_minutes if idle_minutes is None else idle_minutes) * 60
        self.start_timeout = goose_settings.goose_start_timeout if start_timeout is None else start_timeout
        self.extra_env = dict(extra_env or {})
        self._instances: dict[str, GooseInstance] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._reaper: asyncio.Task | None = None

    # 环境 ---------------------------------------------------------------

    def model_env(self, model: ModelConfig | None = None) -> dict[str, str]:
        """公司模型怎么接。不给就用部署配置里的那一组。"""
        s, model = goose_settings, model or env_model()
        return {
            "GOOSE_MODE": s.goose_mode,
            "GOOSE_CONTEXT_LIMIT": str(s.goose_context_limit),
            "GOOSE_DISABLE_KEYRING": "1",
            "TZ": GOOSE_TZ,
            **model.name_env(), **model.endpoint_env(),
        }

    def build_env(self, root_dir: Path, secret: str, model: ModelConfig | None = None) -> dict[str, str]:
        env = {k: os.environ[k] for k in _PASS_ENV if k in os.environ}
        env.update(self.model_env(model))
        env.update(self.extra_env)
        env["GOOSE_PATH_ROOT"] = str(root_dir)
        env["GOOSE_SERVER__SECRET_KEY"] = secret
        return env

    # 起、停 --------------------------------------------------------------

    def get(self, user_id: uuid.UUID | str) -> GooseInstance | None:
        inst = self._instances.get(str(user_id))
        return inst if inst is not None and inst.alive else None

    async def ensure(self, user_id: uuid.UUID | str) -> GooseInstance:
        key = str(user_id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            model = await read_model()
            inst = self._instances.get(key)
            if inst is not None and inst.alive and not inst.outdated(model):
                inst.touch()
                return inst
            if inst is not None:                       # 自己退了（崩了、被人关了）、设置里换了模型：收拾掉重新起
                self._instances.pop(key, None)
                await self._kill(inst)
            inst = await self._start(key, model or env_model())
            self._instances[key] = inst
            self._ensure_reaper()
            return inst

    async def _start(self, key: str, model: ModelConfig) -> GooseInstance:
        goose = resolve_goose_bin(self._goose_bin)
        if goose is None:
            raise GooseUnavailable("这台服务器上没有装 goose（配置 GOOSE_BIN 指到 goose 程序）。")
        if not (self.extra_env.get("OPENAI_HOST") or model.ready):
            raise GooseUnavailable(NOT_CONFIGURED)
        base = self.root / key
        root_dir, work_dir = base / "root", base / "work"
        root_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        block_model_catalog(root_dir)
        last_error = ""
        for _ in range(2):                              # 端口被别人抢了就换一个再来一次
            port, secret = _free_port(), secrets.token_urlsafe(24)
            log_file = open(base / "goose.log", "ab")  # noqa: SIM115 进程活着就一直开着
            try:
                proc = await asyncio.create_subprocess_exec(
                    goose, "serve", "--host", "127.0.0.1", "--port", str(port),
                    env=self.build_env(root_dir, secret, model), cwd=str(work_dir),
                    stdin=asyncio.subprocess.DEVNULL, stdout=log_file, stderr=asyncio.subprocess.STDOUT)
            except OSError as e:
                log_file.close()
                raise GooseUnavailable(f"goose 启动不了：{e}") from e
            finally:
                with contextlib.suppress(Exception):
                    log_file.close()                    # 子进程已经拿到这个文件了
            inst = GooseInstance(user_key=key, ws_url=f"ws://127.0.0.1:{port}/acp?token={secret}",
                                 http_url=f"http://127.0.0.1:{port}", root_dir=root_dir, work_dir=work_dir,
                                 process=proc, model=model)
            if await self._wait_healthy(inst):
                log.info("goose 起来了：%s 端口 %s", key, port)
                return inst
            last_error = f"退出码 {proc.returncode}" if proc.returncode is not None else "等了太久没反应"
            await self._kill(inst)
        raise GooseUnavailable(f"goose 没能起来（{last_error}），细节见 {base / 'goose.log'}。")

    async def _wait_healthy(self, inst: GooseInstance) -> bool:
        deadline = time.monotonic() + self.start_timeout
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as http:
            while time.monotonic() < deadline:
                if inst.process.returncode is not None:
                    return False
                try:
                    r = await http.get(inst.http_url + "/status")
                    if r.status_code == 200:
                        return True
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
        return False

    async def _kill(self, inst: GooseInstance) -> None:
        with contextlib.suppress(Exception):
            await inst.close_acp()
        proc = inst.process
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)

    async def stop(self, user_id: uuid.UUID | str) -> None:
        inst = self._instances.pop(str(user_id), None)
        if inst is not None:
            await self._kill(inst)
            log.info("goose 关了：%s", inst.user_key)

    async def reap_idle(self) -> list[str]:
        now = time.monotonic()
        gone: list[str] = []
        for key, inst in list(self._instances.items()):
            if not inst.alive or (inst.active <= 0 and now - inst.last_used >= self.idle_seconds):
                await self.stop(key)
                gone.append(key)
        return gone

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop(), name="goose-reaper")

    async def _reap_loop(self) -> None:
        while self._instances:
            await asyncio.sleep(min(60.0, max(1.0, self.idle_seconds / 2)))
            try:
                await self.reap_idle()
            except Exception:  # noqa: BLE001
                log.exception("关闲置的 goose 时出错")

    async def shutdown(self) -> None:
        reaper, self._reaper = self._reaper, None
        if reaper is not None and reaper is not asyncio.current_task():
            reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reaper
        for key in list(self._instances):
            await self.stop(key)

    def kill_all_now(self) -> None:
        """不在事件循环里时的兜底（进程退出前）：直接把还活着的都杀掉。"""
        for inst in list(self._instances.values()):
            proc = inst.process
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(Exception):
                    proc.kill()
        self._instances.clear()


def __getattr__(name: str):  # noqa: ANN202
    """``DockerRunner``（每人一个容器）写在 docker_runner.py 里，用到时才引入：它反过来要用这个文件里的东西。"""
    if name == "DockerRunner":
        from app.goose.docker_runner import DockerRunner

        return DockerRunner
    raise AttributeError(name)


# ── 全局用哪一个 ─────────────────────────────────────────

_runner: GooseRunner | None = None


def get_runner() -> GooseRunner:
    global _runner
    if _runner is None:
        kind = (goose_settings.goose_runner or "local").strip().lower()
        if kind == "docker":
            from app.goose.docker_runner import DockerRunner

            _runner = DockerRunner()
        elif kind in ("", "local"):
            _runner = LocalProcessRunner()
        else:
            raise GooseUnavailable(f"GOOSE_RUNNER 只能填 local 或 docker，现在是 {kind!r}。")
        atexit.register(_runner.kill_all_now)          # 没走到正常关闭也别留下没人管的 goose
    return _runner


def set_runner(runner: GooseRunner | None) -> None:
    """换掉全局的那个（测试用；给 None 就是下次用的时候按配置重新建）。"""
    global _runner
    _runner = runner
