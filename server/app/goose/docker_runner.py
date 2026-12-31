"""每人一个容器的 goose：``DockerRunner``（和 ``LocalProcessRunner`` 同一个接口的另一种实现）。

**没有在真的 Docker 上跑过**：写的这台电脑没有 Docker，只用假的 Docker 客户端测过（tests/goose/test_docker_runner.py）。

每个人一个容器（镜像见 deploy/goose-user）：

- 名字 ``rtqen-goose-<账号编号>``，自己的命名卷 ``rtqen-goose-<账号编号>`` 挂在 ``/work``
  （goose 的数据在 ``/work/.goose``，每条对话的工作文件夹在 ``/work/sessions/<对话编号>``）；
- 不用宿主机的网、不往外开端口，只接在一张出不去的网（``internal``）上。**这张网每人一张**
  （``rtqen-goose-<账号编号>``，网段从 ``GOOSE_DOCKER_POOL`` 里切一小块），上面只有这个人的容器和后端：
  Docker 同一张网上的容器默认互相连得通，大家共用一张的话，一个人跑的代码就够得着别人的 goose 和别人代码开的端口；
  不同的网之间 Docker 是隔开的。后端在起容器时把自己接到这张网上（名字用 STEWARD_MCP_URL 里的那个，如 ``server``），
  容器关掉时把网也删掉；
- ``internal`` 只管「出不去」，Docker 照样会在服务器这一头给这张网一个网关地址，容器里的代码顺着它够得着服务器上
  听在 0.0.0.0 的东西。所以建网时另外带 ``gateway_mode_ipv4=isolated`` 把这个地址去掉（``GOOSE_DOCKER_GATEWAY``，
  要 Docker 28 以上；版本不够直接报错，不悄悄照旧）。**这一条是照 Docker 的说明写的，没在服务器上试过**；
- 只读的根文件系统、去掉全部特权、不许再提权；内存、CPU、进程数有上限（配置里定）；
- 连它要带的密钥每个容器随机一个；
- 等容器里的 ``/status`` 通了才算起来；闲置到点就停掉删掉（卷留着）；
- 后端退出时默认全部停掉；后端是被杀掉、崩掉的，下次启动会把还跑着的认回来（密钥从容器的环境变量里读回）。

**模型怎么接**（两种，默认第一种）：

1. ``proxy``：容器里的 goose 不直接连模型，连的是后端的 ``/internal/model/v1/...``（下面的 ``model_router``），
   带的是这个容器专用的随机令牌；后端认出是谁的容器，换上真的模型密钥再转给模型。
   这样容器所在的那张网上根本没有通往模型的路，真的模型地址和密钥也不进容器
   （打开「跑命令」以后，用户的代码读得到容器里所有的环境变量）。用户的代码仍然可以拿容器里的令牌经后端去问模型，
   这一点 Docker 拦不住（goose 自己就要问），但每一次都记得到是谁的容器。
   系统设置里换了模型：没有正在答的，下一次用之前重起容器；正在答的那一份照旧连它起来时的那个模型（``inst.model``），答完再换。
2. ``direct``：把真的模型地址和密钥直接给容器。那张网必须出得去才连得到模型，用户的代码也就够得着同一个网段里别的东西。
   只在转发有问题、临时排查时用。

``GOOSE_DOCKER_ISOLATION=shared`` 是退回去的办法：所有人的容器接同一张网（``GOOSE_DOCKER_NETWORK``）。
那样各人的容器互相连得通，只靠每个容器不同的密钥挡着 goose 自己的端口，用户代码自己开的端口挡不住。
只在每人一张网在服务器上跑不通时临时用。

**后端自己也要挡一下**：容器和后端在同一张网上，够得着后端的整个端口。``GooseNetGate`` 把从这些网来的请求
（来源地址落在 ``GOOSE_DOCKER_POOL`` 里的）限制在 ``/mcp`` 和 ``/internal/model`` 两处（见类上的说明，要 uvicorn 只信界面那张网传来的来访地址才挡得严：compose 里的 ``FORWARDED_ALLOW_IPS``）。
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import threading
import time
import uuid
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Request
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.background import BackgroundTask
from starlette.responses import JSONResponse, Response, StreamingResponse

from app.goose.model import NOT_CONFIGURED, ModelConfig, env_model, read_model
from app.goose.runner import GOOSE_TZ, GooseInstance, GooseRunner, GooseUnavailable
from app.goose.settings import goose_settings

log = logging.getLogger("rtqen.goose.docker")

LABEL = "rtqen.goose"                 # 我们起的容器都带这个标签，值是 "1"
LABEL_USER = "rtqen.goose.user"       # 值是账号编号
NAME_PREFIX = "rtqen-goose-"
GOOSE_PORT = 3284
WORK = PurePosixPath("/work")
MODEL_PREFIX = "/internal/model"
GATEWAY_MODE = "com.docker.network.bridge.gateway_mode_ipv4"
ALLOWED_FROM_GOOSE = ("/mcp", MODEL_PREFIX)


class DockerGooseSettings(BaseSettings):
    """「每人一个容器」这种跑法的配置（``GOOSE_RUNNER=docker`` 时才用）。全部从环境变量读，也认 server/.env。"""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # 镜像（deploy/goose-user 构建出来的）
    goose_docker_image: str = "rtqen-goose-user"
    # 网怎么分：per-user = 每人一张网，上面只有他的容器和后端（默认）；shared = 所有人的容器接同一张网（互相连得通，不推荐）
    goose_docker_isolation: str = "per-user"
    # 网的名字。每人一张时是前缀：这个人的网叫 <这个名字>-<账号编号>；共用一张时就是那张网的名字
    goose_docker_network: str = "rtqen-goose"
    # 每人一张网时，各人的网段从这一大段里切，每人一小块（下面的 /28：14 个地址，实际只用 3 个）。
    # 同时在用的人数上限 = 切得出多少块（/16 切 /28 是 4096 块）。从这一大段来的请求后端只放行工具入口和模型转发
    goose_docker_pool: str = "10.213.0.0/16"
    goose_docker_pool_prefix: int = 28
    # 共用一张网时那张网的网段，如 172.31.91.0/24。空着：建网时让 Docker 自己挑，挡请求时去问 Docker
    goose_docker_subnet: str = ""
    # 这些网在服务器这一头还留不留地址：isolated = 不留（要 Docker 28 以上）；nat = 照 Docker 平时的样子留着。
    # 光有 internal 时 Docker 仍会给服务器一个网关地址，容器里的代码够得着服务器上听在 0.0.0.0 的东西（SSH、模型……）。
    # 设成 nat 就必须另外加防火墙规则，见 deploy/README.md「Docker 版本」
    goose_docker_gateway: str = "isolated"
    # 后端自己这个容器的名字或编号（要把它接到各人的网上）。空着用主机名：容器里的主机名默认就是容器编号
    goose_docker_backend: str = ""
    # 每个容器的上限
    goose_docker_memory: str = "2g"
    goose_docker_cpus: float = 1.5
    goose_docker_pids: int = 256
    goose_docker_tmp_mb: int = 256
    # 模型怎么接：proxy = 经后端转（默认）；direct = 把真的地址和密钥给容器
    goose_docker_model: str = "proxy"
    # 后端正常退出时把容器都停掉。false = 留着，下次启动认回来（对话不断，但后端停着的时候没人管闲置）
    goose_docker_stop_on_shutdown: bool = True
    # Docker 在哪。空着用环境里的（DOCKER_HOST，或者 /var/run/docker.sock）
    goose_docker_host: str = ""


docker_settings = DockerGooseSettings()


def _key(user_id: uuid.UUID | str) -> str:
    key = str(user_id)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", key):
        raise GooseUnavailable("账号编号里有不能用在容器名字里的字符。")
    return key


def container_name(user_id: uuid.UUID | str) -> str:
    return NAME_PREFIX + _key(user_id)


def _is_not_found(e: Exception) -> bool:
    return type(e).__name__ == "NotFound" or getattr(e, "status_code", None) == 404


def _env_of(container: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in ((container.attrs or {}).get("Config") or {}).get("Env") or []:
        k, _, v = str(item).partition("=")
        out[k] = v
    return out


def _ip_of(container: Any, network: str) -> str:
    nets = (((container.attrs or {}).get("NetworkSettings") or {}).get("Networks") or {})
    return str((nets.get(network) or {}).get("IPAddress") or "")


class ContainerInstance(GooseInstance):
    """容器里的那份 goose。工作文件夹在容器里（卷上），后端这边摸不到，所以建文件夹是让容器自己建。"""

    container: Any = None
    model_token: str = ""
    dead: bool = False
    _made: set[str]

    @property
    def alive(self) -> bool:
        return not self.dead

    def session_dir(self, name: str) -> PurePosixPath:      # type: ignore[override]
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name) or name in (".", ".."):
            raise GooseUnavailable("对话编号里有不能用在文件夹名字里的字符。")
        path = WORK / "sessions" / name
        made = self.__dict__.setdefault("_made", set())
        if name not in made and self.container is not None:
            try:
                code, _ = self.container.exec_run(["mkdir", "-p", str(path)], user="goose")[:2]
                if code == 0:
                    made.add(name)
                else:
                    log.warning("容器里没建成工作文件夹 %s（退出码 %s）", path, code)
            except Exception as e:  # noqa: BLE001 建不成不拦着：goose 自己会报这个文件夹不存在
                log.warning("容器里没建成工作文件夹 %s：%s", path, e)
        return path


class DockerRunner(GooseRunner):
    """每人一个容器。``client`` 不给就用 Docker 的 Python 库连本机的 Docker；测试里给一个假的。"""

    def __init__(self, *, client: Any = None, idle_minutes: float | None = None, start_timeout: float | None = None,
                 conf: DockerGooseSettings | None = None, http: httpx.AsyncClient | None = None) -> None:
        self.conf = conf or docker_settings
        self._client = client
        self._http = http                      # 探 /status 用；测试里换成假的
        self.idle_seconds = (goose_settings.goose_idle_minutes if idle_minutes is None else idle_minutes) * 60
        self.start_timeout = goose_settings.goose_start_timeout if start_timeout is None else start_timeout
        self._instances: dict[str, ContainerInstance] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tokens: dict[str, str] = {}      # 模型令牌 → 账号编号
        self._reaper: asyncio.Task | None = None
        self._adopted = False
        self._subnet: ipaddress.IPv4Network | ipaddress.IPv6Network | None = None
        self._backend: Any = None              # 后端自己的容器（接网用），问过一次就记着
        self._net_lock = threading.Lock()      # 切网段、建网一次只做一个（建容器是在线程里跑的）

    # ── Docker 客户端 ──────────────────────────────────────

    def client(self) -> Any:
        if self._client is None:
            try:
                import docker
            except ImportError as e:  # pragma: no cover
                raise GooseUnavailable("后端里没有装 Docker 的 Python 库，不能用「每人一个容器」。") from e
            try:
                host = self.conf.goose_docker_host.strip()
                self._client = docker.DockerClient(base_url=host) if host else docker.from_env()
                self._client.ping()
            except Exception as e:  # noqa: BLE001
                self._client = None
                raise GooseUnavailable(
                    f"连不上 Docker（{type(e).__name__}）。「每人一个容器」要后端能用服务器的 Docker，见 deploy/README.md。") from e
        return self._client

    @staticmethod
    async def _io(fn, *args, **kwargs):  # noqa: ANN001, ANN205
        return await asyncio.to_thread(fn, *args, **kwargs)

    # ── 容器的参数 ──────────────────────────────────────────

    def backend_origin(self) -> str:
        """后端在容器那张网上的地址（从 STEWARD_MCP_URL 取 http://主机:端口）。"""
        u = urlsplit((goose_settings.steward_mcp_url or "").strip())
        if not u.scheme or not u.hostname:
            raise GooseUnavailable("没有配置 STEWARD_MCP_URL（容器里的 goose 靠它找后端的工具）。")
        if u.hostname in ("127.0.0.1", "localhost", "::1"):
            raise GooseUnavailable(
                "STEWARD_MCP_URL 现在写的是本机地址，容器里的 goose 连不到。"
                "「每人一个容器」时要写成容器那张网上后端的名字，如 http://server:8080/mcp。")
        return f"{u.scheme}://{u.netloc}"

    def model_env(self, model_token: str, model: ModelConfig | None = None) -> dict[str, str]:
        s, model = goose_settings, model or env_model()
        env = {
            **model.name_env(),
            "GOOSE_MODE": s.goose_mode,
            "GOOSE_CONTEXT_LIMIT": str(s.goose_context_limit),
            "GOOSE_DISABLE_KEYRING": "1",
            "TZ": GOOSE_TZ,
        }
        if self.conf.goose_docker_model.strip().lower() == "direct":
            env.update(model.endpoint_env())
        else:
            # 经后端转：真的模型地址和密钥不进容器
            env["OPENAI_HOST"] = self.backend_origin()
            env["OPENAI_BASE_PATH"] = f"{MODEL_PREFIX.lstrip('/')}/v1/chat/completions"
            env["OPENAI_API_KEY"] = model_token
        return env

    def build_env(self, secret: str, model_token: str, model: ModelConfig | None = None) -> dict[str, str]:
        """交给容器的环境变量：只有 goose 要的这几样。后端自己的（数据库地址、登录密钥……）一个都不带。"""
        env = self.model_env(model_token, model)
        env["GOOSE_PATH_ROOT"] = str(WORK / ".goose")
        env["GOOSE_SERVER__SECRET_KEY"] = secret
        env["HOME"] = "/home/goose"
        return env

    def run_options(self, key: str, secret: str, model_token: str,
                    model: ModelConfig | None = None) -> dict[str, Any]:
        """``containers.run`` 的参数。单独拿出来是为了测试能一项项核对。"""
        c = self.conf
        direct = c.goose_docker_model.strip().lower() == "direct"
        opts: dict[str, Any] = {
            "image": c.goose_docker_image,
            "name": container_name(key),
            "detach": True,
            "network": self.network_name(key),          # 不是 host，也不开端口（没有 ports）；默认每人一张
            "environment": self.build_env(secret, model_token, model),
            "volumes": {container_name(key): {"bind": str(WORK), "mode": "rw"}},
            "working_dir": str(WORK),
            "read_only": True,
            "tmpfs": {"/tmp": f"size={int(c.goose_docker_tmp_mb)}m,mode=1777",
                      "/home/goose": "size=64m,mode=0700,uid=10001,gid=10001"},
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "privileged": False,
            "mem_limit": c.goose_docker_memory,
            "memswap_limit": c.goose_docker_memory,    # 不许用交换区绕过内存上限
            "nano_cpus": int(float(c.goose_docker_cpus) * 1_000_000_000),
            "pids_limit": int(c.goose_docker_pids),
            "labels": {LABEL: "1", LABEL_USER: key},
            "init": True,                               # 收掉用户代码留下的僵尸进程
            "restart_policy": {"Name": "no"},
        }
        if direct:
            opts["extra_hosts"] = {"host.docker.internal": "host-gateway"}
        return opts

    # ── 网、卷 ──────────────────────────────────────────────

    @property
    def per_user(self) -> bool:
        return self.conf.goose_docker_isolation.strip().lower() != "shared"

    def network_name(self, key: str) -> str:
        """这个人的容器接哪张网。"""
        base = self.conf.goose_docker_network
        return f"{base}-{_key(key)}" if self.per_user else base

    def _pool(self):  # noqa: ANN202
        try:
            pool = ipaddress.ip_network(self.conf.goose_docker_pool.strip(), strict=False)
            prefix = int(self.conf.goose_docker_pool_prefix)
            if not pool.prefixlen <= prefix <= pool.max_prefixlen - 2:
                raise ValueError(prefix)
        except ValueError as e:
            raise GooseUnavailable(
                "GOOSE_DOCKER_POOL / GOOSE_DOCKER_POOL_PREFIX 写得不对：要是一个网段（如 10.213.0.0/16）"
                "和一个比它小的块的大小（如 28）。") from e
        return pool, prefix

    def backend_alias(self) -> str:
        """后端在各人的网上叫什么：STEWARD_MCP_URL 里的那个名字（goose 就是按它找后端的）。"""
        self.backend_origin()
        host = urlsplit(goose_settings.steward_mcp_url.strip()).hostname or ""
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return host
        raise GooseUnavailable(
            "STEWARD_MCP_URL 里写的是一个地址。「每人一个容器」时后端在每张网上的地址都不一样，"
            "要写成名字，如 http://server:8080/mcp。")

    def _backend_container(self) -> Any:
        if self._backend is None:
            name = self.conf.goose_docker_backend.strip() or socket.gethostname()
            try:
                self._backend = self.client().containers.get(name)
            except Exception as e:  # noqa: BLE001
                if _is_not_found(e):
                    raise GooseUnavailable(
                        f"在 Docker 里找不到后端自己的容器（按「{name}」找的）。"
                        "把后端容器的名字填到 GOOSE_DOCKER_BACKEND（docker ps 里看，如 rtqen-server-1）。") from e
                raise
        return self._backend

    def _connect_backend(self, net: Any) -> None:
        """把后端接到这张网上（已经接着就不动）。goose 靠这个连后端，后端也靠这个连 goose。"""
        backend = self._backend_container()
        with contextlib.suppress(Exception):
            net.reload()
        if getattr(backend, "id", None) in ((getattr(net, "attrs", None) or {}).get("Containers") or {}):
            return
        try:
            net.connect(backend, aliases=[self.backend_alias()])
        except GooseUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            if "already exists" not in str(e).lower():      # 两边同时接：已经接上了就行
                raise

    def _network_mode(self) -> dict[str, Any]:
        """建网时「出不出得去」那几项。版本不够就直说，不悄悄退回去：退回去等于那道墙没了却没人知道。"""
        if self.conf.goose_docker_model.strip().lower() == "direct":
            return {"internal": False}                       # 要出得去才连得到模型，这种跑法本来就不隔
        mode = self.conf.goose_docker_gateway.strip().lower()
        if mode == "nat":
            return {"internal": True}
        if mode != "isolated":
            raise GooseUnavailable("GOOSE_DOCKER_GATEWAY 只能写 isolated 或 nat。")
        version = str((self.client().version() or {}).get("Version") or "")
        major = re.match(r"\d+", version)
        if major is None or int(major.group()) < 28:
            raise GooseUnavailable(
                f"服务器的 Docker 是 {version or '认不出的版本'}，要 28 以上才能把 goose 容器和服务器隔开。"
                "请升级 Docker；暂时升不了的，按 deploy/README.md「Docker 版本」加好防火墙规则，再设 GOOSE_DOCKER_GATEWAY=nat。")
        return {"internal": True, "options": {GATEWAY_MODE: "isolated"}}

    def _create_user_network(self, name: str, key: str) -> Any:
        """从大段里切一块没人用的，建这个人的网。和服务器上别的网撞了就换下一块。"""
        import docker.types

        c = self.client()
        mode = self._network_mode()
        pool, prefix = self._pool()
        used = []
        for other in c.networks.list():
            for conf in (((getattr(other, "attrs", None) or {}).get("IPAM") or {}).get("Config") or []):
                with contextlib.suppress(ValueError, TypeError):
                    used.append(ipaddress.ip_network(conf.get("Subnet"), strict=False))
        clashes = 0
        for block in pool.subnets(new_prefix=prefix):
            if any(block.version == u.version and block.overlaps(u) for u in used):
                continue
            try:
                net = c.networks.create(
                    name, driver="bridge", labels={LABEL: "1", LABEL_USER: key},
                    **mode, ipam=docker.types.IPAMConfig(pool_configs=[docker.types.IPAMPool(subnet=str(block))]))
            except Exception as e:  # noqa: BLE001
                if "overlap" in str(e).lower() and clashes < 32:   # 和 Docker 管不到的网段（服务器自己的路由）撞了
                    clashes += 1
                    continue
                raise
            log.info("建了 goose 容器用的网：%s（%s）", name, block)
            return net
        raise GooseUnavailable(
            f"给 goose 容器用的网段（GOOSE_DOCKER_POOL={pool}）切不出空的了：同时在用的人太多，"
            "或者这一段和服务器上别的网撞了。换一段大的、没人用的。")

    def _ensure_network(self, key: str) -> str:
        """这个人的容器要接的网：没有就建，并把后端接上去。返回网的名字。"""
        c = self.client()
        name = self.network_name(key)
        with self._net_lock:
            try:
                net = c.networks.get(name)
            except Exception as e:  # noqa: BLE001
                if not _is_not_found(e):
                    raise
                if self.per_user:
                    net = self._create_user_network(name, key)
                else:
                    kwargs: dict[str, Any] = {"driver": "bridge", "labels": {LABEL: "1"}, **self._network_mode()}
                    subnet = self.conf.goose_docker_subnet.strip()
                    if subnet:
                        import docker.types
                        kwargs["ipam"] = docker.types.IPAMConfig(pool_configs=[docker.types.IPAMPool(subnet=subnet)])
                    net = c.networks.create(name, **kwargs)
                    log.info("建了 goose 容器用的网：%s", name)
            self._connect_backend(net)
            if not self.per_user:
                self._subnet = self._subnet or _subnet_of(net, self.conf.goose_docker_subnet)
        return name

    def _remove_network(self, key: str) -> None:
        """容器关掉以后把这个人的网也删掉（只在每人一张网时）。删不掉只记日志，下次启动认容器时会再扫一遍。"""
        if not self.per_user:
            return
        try:
            net = self.client().networks.get(self.network_name(key))
        except Exception as e:  # noqa: BLE001
            if not _is_not_found(e):
                log.warning("goose 的网没删掉（%s）：%s", key, e)
            return
        self._drop_network(net)

    def _drop_network(self, net: Any) -> None:
        with contextlib.suppress(Exception):               # 后端还接在上面的话网删不掉：先摘下来
            net.disconnect(self._backend_container(), force=True)
        try:
            net.remove()
        except Exception as e:  # noqa: BLE001
            if not _is_not_found(e):
                log.warning("goose 的网没删掉（%s）：%s", getattr(net, "name", "?"), e)

    def _ensure_volume(self, key: str) -> None:
        c = self.client()
        name = container_name(key)
        try:
            c.volumes.get(name)
        except Exception as e:  # noqa: BLE001
            if not _is_not_found(e):
                raise
            c.volumes.create(name=name, labels={LABEL: "1", LABEL_USER: key})

    def goose_subnet(self):  # noqa: ANN201
        """goose 容器的来源地址落在哪个网段（挡请求用）。

        每人一张网：就是切网用的那一大段。共用一张网：那张网的网段，还不知道就去问 Docker；问不到返回 None。
        """
        if self.per_user:
            with contextlib.suppress(GooseUnavailable):
                return self._pool()[0]
            return None
        if self._subnet is None:
            conf = self.conf.goose_docker_subnet.strip()
            if conf:
                self._subnet = ipaddress.ip_network(conf, strict=False)
            else:
                with contextlib.suppress(Exception):
                    self._subnet = _subnet_of(self.client().networks.get(self.conf.goose_docker_network), "")
        return self._subnet

    # ── 认回来、起、停 ──────────────────────────────────────

    def _instance_from(self, key: str, container: Any) -> ContainerInstance | None:
        """从一个跑着的容器拼出实例；缺密钥、没接在该接的那张网上的返回 None。"""
        env = _env_of(container)
        secret = env.get("GOOSE_SERVER__SECRET_KEY", "")
        try:
            ip = _ip_of(container, self.network_name(key))
        except GooseUnavailable:
            return None
        if not secret or not ip:
            return None
        host = f"[{ip}]" if ":" in ip else ip
        inst = ContainerInstance(user_key=key, ws_url=f"ws://{host}:{GOOSE_PORT}/acp?token={secret}",
                                 http_url=f"http://{host}:{GOOSE_PORT}", root_dir=WORK / ".goose",  # type: ignore[arg-type]
                                 work_dir=WORK)                                                      # type: ignore[arg-type]
        inst.container = container
        token = env.get("OPENAI_API_KEY", "")
        if self.conf.goose_docker_model.strip().lower() != "direct" and token:
            inst.model_token = token
        return inst

    def _register(self, inst: ContainerInstance) -> None:
        self._instances[inst.user_key] = inst
        if inst.model_token:
            self._tokens[inst.model_token] = inst.user_key

    def _forget(self, key: str) -> ContainerInstance | None:
        inst = self._instances.pop(key, None)
        if inst is not None:
            inst.dead = True
            self._tokens.pop(inst.model_token, None)
        return inst

    def _adopt_sync(self) -> list[str]:
        found: list[str] = []
        for container in self.client().containers.list(all=True, filters={"label": f"{LABEL}=1"}):
            key = (container.labels or {}).get(LABEL_USER) or ""
            if not key or key in self._instances:
                continue
            inst = self._instance_from(key, container) if container.status == "running" else None
            if inst is not None:
                # 后端自己可能是新起的容器，原来接在这张网上的那一头已经没了：重新接上，接不上就连不到它
                try:
                    self._ensure_network(key)
                except Exception as e:  # noqa: BLE001
                    log.warning("认回 %s 的 goose 容器时没接上它的网，先关掉：%s", key, e)
                    inst = None
            if inst is None:
                # 停着的、认不出来的、连不上的：删掉，卷还在，下次用时重新起
                with contextlib.suppress(Exception):
                    container.remove(force=True)
                continue
            self._register(inst)
            found.append(key)
        self._sweep_networks()
        return found

    def _sweep_networks(self) -> None:
        """没有容器在用的「每人一张」的网：删掉（后端被杀掉、容器自己死掉时留下的）。"""
        if not self.per_user:
            return
        try:
            nets = self.client().networks.list(filters={"label": f"{LABEL}=1"})
        except Exception as e:  # noqa: BLE001
            log.warning("没能列出 goose 的网：%s", e)
            return
        for net in nets:
            key = (((getattr(net, "attrs", None) or {}).get("Labels") or {}).get(LABEL_USER)) or ""
            if key and key not in self._instances:
                self._drop_network(net)

    async def adopt(self) -> list[str]:
        """后端重启后：把还跑着的容器认回来（之后照常算闲置、到点关）。返回认回了谁的。"""
        self._adopted = True
        found = await self._io(self._adopt_sync)
        if found:
            log.info("认回了 %d 个还跑着的 goose 容器", len(found))
            self._ensure_reaper()
        return found

    def get(self, user_id: uuid.UUID | str) -> GooseInstance | None:
        inst = self._instances.get(str(user_id))
        return inst if inst is not None and inst.alive else None

    def user_for_model_token(self, token: str) -> str | None:
        """这个模型令牌是谁的容器的；不认识返回 None。"""
        for known, key in self._tokens.items():
            if hmac.compare_digest(known, token):
                return key
        return None

    async def ensure(self, user_id: uuid.UUID | str) -> GooseInstance:
        key = _key(user_id)
        if not self._adopted:
            try:
                await self.adopt()
            except Exception as e:  # noqa: BLE001 认不回来不耽误起新的；Docker 真连不上，下面起的时候会说清楚
                log.warning("没能认回还跑着的 goose 容器：%s", e)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            model = await read_model()
            inst = self._instances.get(key)
            if inst is not None and inst.model is None and model is not None and self._same_model(inst, model):
                inst.model = model                     # 认回来的容器：和现在的设置对得上，记下来
            if inst is not None and await self._running(inst) and not self._outdated(inst, model):
                inst.touch()
                return inst
            if inst is not None:
                await self._remove(key)
            inst = await self._start(key, model or env_model())
            self._register(inst)
            self._ensure_reaper()
            return inst

    def _same_model(self, inst: ContainerInstance, model: ModelConfig) -> bool:
        """认回来的容器只有环境变量可看：和模型有关的几项跟现在该给的一不一样。
        经后端转的，地址和密钥本来就不在容器里，不用比：转发时用的就是当下的。"""
        have, want = _env_of(inst.container), self.model_env(inst.model_token, model)
        # GOOSE_MAX_TOKENS 现在不给了；带着它的是旧的容器，对不上就换掉
        names = ("GOOSE_PROVIDER", "GOOSE_MODEL", "GOOSE_MAX_TOKENS", "OPENAI_HOST", "OPENAI_BASE_PATH", "OPENAI_API_KEY")
        return all(have.get(n) == want.get(n) for n in names)

    def _outdated(self, inst: ContainerInstance, model: ModelConfig | None) -> bool:
        if inst.model is None:                         # 认回来的、对不上现在的设置
            return model is not None and inst.active <= 0
        return inst.outdated(model)

    async def _running(self, inst: ContainerInstance) -> bool:
        if inst.dead or inst.container is None:
            return False
        try:
            await self._io(inst.container.reload)
        except Exception:  # noqa: BLE001 容器没了、Docker 问不到，都当它不在了
            return False
        return inst.container.status == "running"

    async def _start(self, key: str, model: ModelConfig) -> ContainerInstance:
        direct = self.conf.goose_docker_model.strip().lower() == "direct"
        if not model.ready:
            raise GooseUnavailable(NOT_CONFIGURED)
        if not direct:
            self.backend_origin()                  # 地址写错了在这里就说清楚
        secret, model_token = secrets.token_urlsafe(24), "rtqen-" + secrets.token_urlsafe(32)
        try:
            container = await self._io(self._create_sync, key, secret, model_token, model)
        except GooseUnavailable:
            await self._io(self._remove_network, key)
            raise
        except Exception as e:  # noqa: BLE001
            await self._io(self._remove_network, key)
            if type(e).__name__ == "ImageNotFound":
                raise GooseUnavailable(
                    f"没有 {self.conf.goose_docker_image} 这个镜像，先在服务器上构建：docker build -t "
                    f"{self.conf.goose_docker_image} deploy/goose-user") from e
            raise GooseUnavailable(f"goose 容器没起来（{type(e).__name__}：{str(e)[:200]}）。") from e
        inst = self._instance_from(key, container)
        if inst is None:
            await self._io(_remove_container, container)
            await self._io(self._remove_network, key)
            raise GooseUnavailable(f"goose 容器起来了，但没接上 {self.network_name(key)} 这张网。")
        inst.model = model
        if await self._wait_healthy(inst):
            log.info("goose 容器起来了：%s", container_name(key))
            return inst
        tail = await self._io(_logs_tail, container)
        await self._io(_remove_container, container)
        await self._io(self._remove_network, key)
        raise GooseUnavailable(f"goose 容器没能起来（等了 {self.start_timeout:g} 秒没反应）。容器最后的输出：{tail or '（没有）'}")

    def _create_sync(self, key: str, secret: str, model_token: str, model: ModelConfig) -> Any:
        c = self.client()
        # 上次留下的同名容器（没正常关的）：先删掉
        try:
            _remove_container(c.containers.get(container_name(key)))
        except Exception as e:  # noqa: BLE001
            if not _is_not_found(e):
                raise
        self._ensure_network(key)
        self._ensure_volume(key)
        container = c.containers.run(**self.run_options(key, secret, model_token, model))
        container.reload()
        return container

    async def _wait_healthy(self, inst: ContainerInstance) -> bool:
        deadline = time.monotonic() + self.start_timeout
        http = self._http or httpx.AsyncClient(timeout=2.0, trust_env=False)
        try:
            while time.monotonic() < deadline:
                try:
                    await self._io(inst.container.reload)
                    if inst.container.status not in ("created", "running"):
                        return False
                except Exception:  # noqa: BLE001
                    return False
                try:
                    r = await http.get(inst.http_url + "/status")
                    if r.status_code == 200:
                        return True
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.2)
        finally:
            if self._http is None:
                await http.aclose()
        return False

    async def _remove(self, key: str) -> None:
        inst = self._forget(key)
        if inst is None:
            return
        with contextlib.suppress(Exception):
            await inst.close_acp()
        if inst.container is not None:
            await self._io(_remove_container, inst.container)
        await self._io(self._remove_network, key)

    async def stop(self, user_id: uuid.UUID | str) -> None:
        key = str(user_id)
        if key in self._instances:
            await self._remove(key)
            log.info("goose 容器关了：%s", key)

    async def reap_idle(self) -> list[str]:
        now = time.monotonic()
        gone: list[str] = []
        for key, inst in list(self._instances.items()):
            if inst.active > 0:
                continue
            if now - inst.last_used >= self.idle_seconds or not await self._running(inst):
                await self.stop(key)
                gone.append(key)
        return gone

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop(), name="goose-docker-reaper")

    async def _reap_loop(self) -> None:
        while self._instances:
            await asyncio.sleep(min(60.0, max(1.0, self.idle_seconds / 2)))
            try:
                await self.reap_idle()
            except Exception:  # noqa: BLE001
                log.exception("关闲置的 goose 容器时出错")

    async def shutdown(self) -> None:
        reaper, self._reaper = self._reaper, None
        if reaper is not None and reaper is not asyncio.current_task():
            reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reaper
        for key in list(self._instances):
            if self.conf.goose_docker_stop_on_shutdown:
                await self.stop(key)
            else:
                inst = self._forget(key)               # 容器留着，只断开连接
                if inst is not None:
                    with contextlib.suppress(Exception):
                        await inst.close_acp()

    def kill_all_now(self) -> None:
        """不在事件循环里时的兜底（进程退出前）。"""
        if not self.conf.goose_docker_stop_on_shutdown:
            return
        for key in list(self._instances):
            inst = self._forget(key)
            if inst is not None and inst.container is not None:
                _remove_container(inst.container)
                with contextlib.suppress(Exception):
                    self._remove_network(key)


def _remove_container(container: Any) -> None:
    """停掉并删除容器（卷留着）。本来就没了不算错。"""
    try:
        container.remove(force=True)
    except Exception as e:  # noqa: BLE001
        if not _is_not_found(e):
            log.warning("goose 容器没删掉：%s", e)


def _logs_tail(container: Any) -> str:
    try:
        raw = container.logs(tail=20)
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        return text.strip()[-600:]
    except Exception:  # noqa: BLE001
        return ""


def _subnet_of(network: Any, configured: str):  # noqa: ANN202
    if configured.strip():
        return ipaddress.ip_network(configured.strip(), strict=False)
    for conf in (((getattr(network, "attrs", None) or {}).get("IPAM") or {}).get("Config") or []):
        if conf.get("Subnet"):
            return ipaddress.ip_network(conf["Subnet"], strict=False)
    return None


# ── 模型转发：容器里的 goose 经这里问模型 ────────────────────────

model_router = APIRouter(prefix=MODEL_PREFIX, include_in_schema=False)

# 转给模型时不带过去 / 不带回来的头
_HOP = {"host", "authorization", "content-length", "connection", "keep-alive", "transfer-encoding", "upgrade",
        "proxy-authorization", "proxy-connection", "te", "trailer", "x-real-ip", "x-forwarded-for",
        "x-forwarded-proto", "x-forwarded-host", "cookie", "content-encoding"}
_model_http: httpx.AsyncClient | None = None


def _model_client() -> httpx.AsyncClient:
    global _model_http
    if _model_http is None:
        # 回答可能想很久才出第一个字：读不设上限，连接 10 秒
        _model_http = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0), trust_env=False)
    return _model_http


def set_model_client(client: httpx.AsyncClient | None) -> None:
    """换掉转发用的客户端（测试用）。"""
    global _model_http
    _model_http = client


async def close_model_client() -> None:
    global _model_http
    client, _model_http = _model_http, None
    if client is not None:
        await client.aclose()


def _problem(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": code, "message": message})


@model_router.api_route("/{path:path}", methods=["GET", "POST"])
async def model_proxy(path: str, request: Request):  # noqa: ANN201
    """只认「每人一个容器」发给容器的令牌；认出来了换上真的模型密钥转给模型，回答一点点流回去。"""
    from app.goose.runner import get_runner

    runner = get_runner()
    header = request.headers.get("authorization") or ""
    token = header[7:].strip() if header[:7].lower() == "bearer " else ""
    user = runner.user_for_model_token(token) if isinstance(runner, DockerRunner) and token else None
    if user is None:
        return _problem(401, "MODEL_TOKEN_INVALID", "这个入口只给 goose 容器用")
    if not path.startswith("v1/") or ".." in path:
        return _problem(404, "NOT_FOUND", "没有这个地址")
    inst = runner.get(user)
    if inst is not None:
        inst.touch()
    # 用这个容器起来时的那个模型：设置里刚换过、这一问还没答完的，容器里报的还是老的模型名，不能半路转到新模型去
    model = (inst.model if inst is not None else None) or await read_model() or env_model()
    base = model.base_url
    if not base:
        return _problem(503, "MODEL_NOT_CONFIGURED", NOT_CONFIGURED.rstrip("。"))
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
    if model.api_key:
        headers["Authorization"] = f"Bearer {model.api_key}"
    client = _model_client()
    try:
        upstream = await client.send(
            client.build_request(request.method, f"{base}/{path[len('v1/'):]}", params=request.query_params,
                                 headers=headers, content=await request.body()),
            stream=True)
    except httpx.HTTPError as e:
        log.warning("转给模型没成（%s 的容器）：%s", user, e)
        return _problem(502, "MODEL_UNREACHABLE", "连不上模型服务")
    back = {k: v for k, v in upstream.headers.items() if k.lower() not in _HOP}
    if upstream.is_stream_consumed:            # 已经整个读进来了（假模型会这样）
        return Response(content=upstream.content, status_code=upstream.status_code, headers=back)
    return StreamingResponse(upstream.aiter_raw(), status_code=upstream.status_code, headers=back,
                             background=BackgroundTask(upstream.aclose))


# ── 从容器那张网来的请求只许碰两处 ──────────────────────────────

class GooseNetGate:
    """ASGI 中间件：来源地址落在 goose 容器的网段里的请求（每人一张网时是切网用的那一大段），只放行 ``/mcp`` 和 ``/internal/model``，别的一律 403。

    容器和后端在同一张网上，不挡的话用户在容器里跑的代码够得着后端的全部接口（登录、桌面端的对暗号……），
    还能自己编 ``X-Real-IP`` 这些头。

    **要挡得严**，后端看到的来源地址必须是真的：uvicorn 的 ``--forwarded-allow-ips`` 不能是 ``*``
    （那样容器自己带一个 ``X-Forwarded-For`` 就能冒充别的地址），要写成界面那个容器所在的网段。
    deploy/docker-compose.docker-runner.yml 里已经这样写了。
    """

    def __init__(self, app, subnet=None) -> None:  # noqa: ANN001
        self.app = app
        self._subnet = subnet                   # 网段，或者一个返回网段的函数

    def _net(self):  # noqa: ANN202
        net = self._subnet() if callable(self._subnet) else self._subnet
        if isinstance(net, str):
            net = ipaddress.ip_network(net, strict=False) if net.strip() else None
        return net

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope["type"] in ("http", "websocket"):
            client = scope.get("client")
            net = self._net()
            if client and net is not None:
                try:
                    inside = ipaddress.ip_address(client[0]) in net
                except ValueError:
                    inside = False
                path = scope.get("path") or ""
                if inside and not any(path == p or path.startswith(p + "/") for p in ALLOWED_FROM_GOOSE):
                    if scope["type"] == "websocket":
                        await send({"type": "websocket.close", "code": 1008})
                        return
                    body = json.dumps({"code": "GOOSE_NET_ONLY_TOOLS", "message": "从 goose 容器只能用工具入口"},
                                      ensure_ascii=False).encode("utf-8")
                    await send({"type": "http.response.start", "status": 403,
                                "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                            (b"content-length", str(len(body)).encode())]})
                    await send({"type": "http.response.body", "body": body})
                    return
        await self.app(scope, receive, send)


def _subnet_now():  # noqa: ANN202
    """现在这份 goose 管理是「每人一个容器」的就给它的网段，不是就 None（不挡）。每个请求问一次，换了管理也跟得上。"""
    from app.goose.runner import get_runner

    try:
        runner = get_runner()
    except Exception:  # noqa: BLE001 管理都建不起来时没有容器可挡
        return None
    return runner.goose_subnet() if isinstance(runner, DockerRunner) else None


def install_gate(app) -> bool:  # noqa: ANN001
    """把 ``GooseNetGate`` 加到应用上。只在 ``GOOSE_RUNNER=docker`` 时加；返回加了没有。

    建应用时由 ``app/goose/middleware.py`` 调（``app/main.py`` 收各包的 ``middleware.py``）。网段到有请求时才去问，
    所以这时候 Docker 连不连得上都不要紧。
    """
    if (goose_settings.goose_runner or "local").strip().lower() != "docker":
        return False
    if getattr(app.state, "goose_net_gate_installed", False):
        return True
    app.add_middleware(GooseNetGate, subnet=_subnet_now)
    app.state.goose_net_gate_installed = True
    return True
