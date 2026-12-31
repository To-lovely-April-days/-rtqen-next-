"""每人一个容器的 goose（DockerRunner）。

**这里全是对着假的 Docker 客户端测的**：本机没有 Docker，真的容器一个都没起过。
假客户端只学了 Docker 的 Python 库里用到的那几样：containers.run / get / list、networks.get / create / list、
网的 connect / disconnect / remove / reload、volumes.get / create，容器的 reload / remove / logs / exec_run / attrs / status / labels。
假的网学了 Docker 的两条规矩：网段不能和已有的网撞；还有容器接着的网删不掉。
"""
from __future__ import annotations

import ipaddress

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.goose import docker_runner as dr
from app.goose.docker_runner import (DockerGooseSettings, DockerRunner, GooseNetGate, container_name,
                                     model_router, set_model_client)
from app.goose.runner import GooseUnavailable, get_runner, set_runner
from app.goose.settings import goose_settings


BACKEND = "rtqen-server-1"


class NotFound(Exception):
    status_code = 404


class ImageNotFound(Exception):
    status_code = 404


class FakeContainer:
    def __init__(self, docker: "FakeDocker", opts: dict) -> None:
        self.docker = docker
        self.opts = opts
        self.name = opts["name"]
        self.labels = dict(opts.get("labels") or {})
        self.status = "running"
        self.removed = False
        self.execs: list[list[str]] = []
        self.id = f"id-{self.name}"
        net = docker.networks.items.get(opts.get("network"))
        if net is not None:
            ip = net.join(self.id)
        else:
            ip = f"172.31.91.{len(docker.created) + 2}"
        self.attrs = {
            "Config": {"Env": [f"{k}={v}" for k, v in (opts.get("environment") or {}).items()]},
            "NetworkSettings": {"Networks": {opts.get("network"): {"IPAddress": ip}}},
        }

    def reload(self) -> None:
        if self.removed:
            raise NotFound(self.name)

    def remove(self, force: bool = False) -> None:
        assert force
        self.removed = True
        self.status = "removed"
        self.docker.containers.items.pop(self.name, None)
        for net in self.docker.networks.items.values():
            net.members.pop(self.id, None)

    def logs(self, tail: int = 20) -> bytes:
        return "启动失败：缺少系统库".encode()

    def exec_run(self, cmd, user=None):  # noqa: ANN001
        self.execs.append(list(cmd))
        return (0, b"")


class FakeContainers:
    def __init__(self, docker: "FakeDocker") -> None:
        self.docker = docker
        self.items: dict[str, FakeContainer] = {}

    def run(self, **opts):
        if self.docker.image_missing:
            raise ImageNotFound(opts["image"])
        assert opts["name"] not in self.items, "同名容器还在"
        c = FakeContainer(self.docker, opts)
        if self.docker.start_status:
            c.status = self.docker.start_status
        self.items[c.name] = c
        self.docker.created.append(c)
        return c

    def get(self, name: str) -> FakeContainer:
        if name not in self.items:
            raise NotFound(name)
        return self.items[name]

    def list(self, all: bool = False, filters: dict | None = None):  # noqa: A002
        assert filters == {"label": "rtqen.goose=1"}
        return [c for c in self.items.values() if c.labels.get("rtqen.goose") == "1"]


class Overlap(Exception):
    status_code = 403


class FakeNetwork:
    def __init__(self, docker: "FakeDocker", name: str, **kw) -> None:
        self.docker, self.name, self.kw = docker, name, kw
        ipam = kw.get("ipam") or {}
        subnet = ((ipam.get("Config") or [{}])[0]).get("Subnet") or "172.31.91.0/24"
        self.subnet = ipaddress.ip_network(subnet)
        self.members: dict[str, str] = {}                 # 容器编号 → 在这张网上的地址
        self.aliases: dict[str, list[str]] = {}
        self.removed = False

    @property
    def attrs(self) -> dict:
        return {"IPAM": {"Config": [{"Subnet": str(self.subnet)}]}, "Labels": dict(self.kw.get("labels") or {}),
                "Containers": {cid: {"IPv4Address": ip} for cid, ip in self.members.items()}}

    def join(self, cid: str) -> str:
        taken = set(self.members.values())
        ip = next(str(h) for h in list(self.subnet.hosts())[1:] if str(h) not in taken)    # 第一个是网关
        self.members[cid] = ip
        return ip

    def reload(self) -> None:
        if self.removed:
            raise NotFound(self.name)

    def connect(self, container, aliases=None) -> None:  # noqa: ANN001
        assert container.id not in self.members, "已经接在这张网上了"
        self.join(container.id)
        self.aliases[container.id] = list(aliases or [])

    def disconnect(self, container, force: bool = False) -> None:  # noqa: ANN001
        self.members.pop(container.id, None)

    def remove(self) -> None:
        if self.members:
            raise RuntimeError(f"network {self.name} has active endpoints")
        self.removed = True
        self.docker.networks.items.pop(self.name, None)


class FakeNetworks:
    def __init__(self, docker: "FakeDocker") -> None:
        self.docker = docker
        self.items: dict[str, FakeNetwork] = {}

    def get(self, name: str) -> FakeNetwork:
        if name not in self.items:
            raise NotFound(name)
        return self.items[name]

    def create(self, name: str, **kw) -> FakeNetwork:
        assert name not in self.items, "同名的网还在"
        net = FakeNetwork(self.docker, name, **kw)
        if any(net.subnet.overlaps(o.subnet) for o in self.items.values()) or \
                any(net.subnet.overlaps(ipaddress.ip_network(x)) for x in self.docker.host_routes):
            raise Overlap("Pool overlaps with other one on this address space")
        self.items[name] = net
        return net

    def list(self, filters: dict | None = None):  # noqa: A002
        nets = list(self.items.values())
        if filters:
            assert filters == {"label": "rtqen.goose=1"}
            nets = [n for n in nets if (n.kw.get("labels") or {}).get("rtqen.goose") == "1"]
        return nets


class FakeVolumes:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def get(self, name: str):
        if name not in self.items:
            raise NotFound(name)
        return self.items[name]

    def create(self, name: str, labels: dict | None = None):
        self.items[name] = {"labels": labels}
        return self.items[name]


class FakeDocker:
    def __init__(self) -> None:
        self.created: list[FakeContainer] = []
        self.image_missing = False
        self.engine = "28.3.2"
        self.start_status = ""
        self.host_routes: list[str] = []      # 服务器上 Docker 管不到、但不能撞的网段
        self.networks = FakeNetworks(self)
        self.containers = FakeContainers(self)
        self.volumes = FakeVolumes()
        # 后端自己的容器（不带我们的标签）
        self.backend = self.containers.run(name=BACKEND, image="rtqen-server", labels={}, network="rtqen_default")
        self.created.clear()

    def ping(self) -> bool:
        return True

    def version(self) -> dict:
        return {"Version": self.engine}


class FakeStatus:
    """假的「探 /status」：记下问过哪些地址；ok=False 时一直不通。"""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.urls: list[str] = []

    async def get(self, url: str):
        self.urls.append(url)
        if not self.ok:
            raise httpx.ConnectError("refused")
        return httpx.Response(200)


@pytest.fixture()
def model(monkeypatch):
    monkeypatch.setattr(goose_settings, "openai_host", "http://model.internal:8000")
    monkeypatch.setattr(goose_settings, "openai_api_key", "sk-company-real")
    monkeypatch.setattr(goose_settings, "goose_model", "company-model")
    monkeypatch.setattr(goose_settings, "steward_mcp_url", "http://server:8080/mcp")


def make(docker: FakeDocker | None = None, *, ok: bool = True, **kw) -> tuple[DockerRunner, FakeDocker, FakeStatus]:
    docker = docker or FakeDocker()
    status = FakeStatus(ok)
    conf = kw.pop("conf", None) or DockerGooseSettings(_env_file=None)
    if not conf.goose_docker_backend:
        conf.goose_docker_backend = BACKEND
    runner = DockerRunner(client=docker, http=status, conf=conf, start_timeout=kw.pop("start_timeout", 2), **kw)
    return runner, docker, status


async def test_container_is_locked_down(model):
    runner, docker, status = make()
    inst = await runner.ensure("u-1")
    (c,) = docker.created
    o = c.opts
    assert o["name"] == "rtqen-goose-u-1" and o["image"] == "rtqen-goose-user" and o["detach"] is True
    # 网：这个人自己的那张（出不去），不是宿主机的网，也不往外开端口
    assert o["network"] == "rtqen-goose-u-1" and "ports" not in o and o.get("network_mode") is None
    net = docker.networks.items["rtqen-goose-u-1"]
    assert net.kw["internal"] is True and net.kw["driver"] == "bridge"
    assert net.kw["labels"] == {"rtqen.goose": "1", "rtqen.goose.user": "u-1"}
    assert str(net.subnet) == "10.213.0.0/28"
    # 这张网上只有两样：后端（goose 按 server 这个名字找它）和这个人的容器
    assert set(net.members) == {docker.backend.id, c.id} and net.aliases[docker.backend.id] == ["server"]
    # 只挂这个人自己的卷，别的什么都不挂（尤其不能挂 Docker 的 sock、宿主机的目录）
    assert o["volumes"] == {"rtqen-goose-u-1": {"bind": "/work", "mode": "rw"}}
    assert "rtqen-goose-u-1" in docker.volumes.items
    # 只读、没特权、不许提权、有上限
    assert o["read_only"] is True and o["cap_drop"] == ["ALL"] and o["privileged"] is False
    assert o["security_opt"] == ["no-new-privileges:true"]
    assert o["mem_limit"] == "2g" and o["memswap_limit"] == "2g"
    assert o["nano_cpus"] == 1_500_000_000 and o["pids_limit"] == 256
    assert "/tmp" in o["tmpfs"] and o["restart_policy"] == {"Name": "no"}
    assert o["labels"] == {"rtqen.goose": "1", "rtqen.goose.user": "u-1"}
    assert o["environment"]["TZ"] == "CST-8"                       # 助手说的「今天」按北京时间
    # 连它用容器在那张网上的地址，带着这个容器自己的密钥
    secret = o["environment"]["GOOSE_SERVER__SECRET_KEY"]
    assert len(secret) >= 24
    assert inst.ws_url == f"ws://10.213.0.3:3284/acp?token={secret}"
    assert status.urls[-1] == "http://10.213.0.3:3284/status"
    assert str(inst.work_dir) == "/work" and str(inst.root_dir) == "/work/.goose"
    await runner.shutdown()
    assert "rtqen-goose-u-1" not in docker.networks.items          # 容器关了，网也删了（后端先摘下来）


async def test_users_cannot_reach_each_other(model):
    """每人一张网：两个人的容器不在同一张网上，网段也不重；后端在每张网上。"""
    runner, docker, _ = make()
    await runner.ensure("u-1")
    await runner.ensure("u-2")
    c1, c2 = docker.created
    n1, n2 = docker.networks.items["rtqen-goose-u-1"], docker.networks.items["rtqen-goose-u-2"]
    assert c1.opts["network"] != c2.opts["network"]
    assert set(n1.members) == {docker.backend.id, c1.id} and set(n2.members) == {docker.backend.id, c2.id}
    assert not n1.subnet.overlaps(n2.subnet)
    pool = runner.goose_subnet()
    assert str(pool) == "10.213.0.0/16" and n1.subnet.subnet_of(pool) and n2.subnet.subnet_of(pool)
    # 后端挡请求按整个大段认：两个人的容器来的都只放行两处
    for ip in (c1.attrs["NetworkSettings"]["Networks"]["rtqen-goose-u-1"]["IPAddress"],
               c2.attrs["NetworkSettings"]["Networks"]["rtqen-goose-u-2"]["IPAddress"]):
        gate = TestClient(GooseNetGate(gated_app().app, runner.goose_subnet), client=(ip, 5000))
        assert gate.get("/api/auth/me").status_code == 403 and gate.get("/mcp").status_code == 200
    # 一个人走了，他那块网段空出来，下一个人接着用；另一个人的网不动
    await runner.stop("u-1")
    assert "rtqen-goose-u-1" not in docker.networks.items and "rtqen-goose-u-2" in docker.networks.items
    await runner.ensure("u-3")
    assert str(docker.networks.items["rtqen-goose-u-3"].subnet) == "10.213.0.0/28"
    await runner.shutdown()
    assert [n for n in docker.networks.items if n.startswith("rtqen-goose")] == []
    assert not docker.backend.removed


async def test_network_block_skips_whatever_is_taken(model):
    docker = FakeDocker()
    docker.networks.create("someone-else", ipam={"Config": [{"Subnet": "10.213.0.0/24"}]})   # Docker 里别的网占着
    docker.host_routes.append("10.213.1.0/28")                                              # 服务器自己的路由占着
    runner, _, _ = make(docker)
    await runner.ensure("u-1")
    assert str(docker.networks.items["rtqen-goose-u-1"].subnet) == "10.213.1.16/28"
    await runner.shutdown()
    # 切不出来：说清楚
    conf = DockerGooseSettings(_env_file=None, goose_docker_pool="10.213.0.0/27", goose_docker_pool_prefix=28)
    docker = FakeDocker()
    runner, _, _ = make(docker, conf=conf)
    await runner.ensure("u-1")
    await runner.ensure("u-2")
    with pytest.raises(GooseUnavailable, match="GOOSE_DOCKER_POOL"):
        await runner.ensure("u-3")
    assert len(docker.created) == 2
    await runner.shutdown()


async def test_backend_container_must_be_found(model):
    conf = DockerGooseSettings(_env_file=None, goose_docker_backend="no-such-container")
    runner, docker, _ = make(conf=conf)
    with pytest.raises(GooseUnavailable, match="GOOSE_DOCKER_BACKEND"):
        await runner.ensure("u-1")
    assert docker.created == [] and "rtqen-goose-u-1" not in docker.networks.items     # 建到一半的网不留着


async def test_shared_network_is_the_fallback(model):
    """GOOSE_DOCKER_ISOLATION=shared：所有人接同一张网（互相连得通，只在每人一张跑不通时用）。"""
    conf = DockerGooseSettings(_env_file=None, goose_docker_isolation="shared", goose_docker_subnet="172.31.91.0/24")
    runner, docker, _ = make(conf=conf)
    a, b = await runner.ensure("u-1"), await runner.ensure("u-2")
    net = docker.networks.items["rtqen-goose"]
    assert [c.opts["network"] for c in docker.created] == ["rtqen-goose", "rtqen-goose"]
    assert net.kw["internal"] is True and set(net.members) == {docker.backend.id, *(c.id for c in docker.created)}
    assert a.ws_url.startswith("ws://172.31.91.") and b.ws_url.startswith("ws://172.31.91.")
    assert str(runner.goose_subnet()) == "172.31.91.0/24"
    await runner.shutdown()
    assert "rtqen-goose" in docker.networks.items             # 共用的那张不删


async def test_model_goes_through_the_backend_and_real_key_stays_out(model, monkeypatch):
    monkeypatch.setenv("JWT_SIGNING_KEY", "x" * 40)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/x")
    runner, docker, _ = make()
    await runner.ensure("u-1")
    env = docker.created[0].opts["environment"]
    assert env["OPENAI_HOST"] == "http://server:8080"
    assert env["OPENAI_BASE_PATH"] == "internal/model/v1/chat/completions"
    assert env["OPENAI_API_KEY"].startswith("rtqen-") and env["OPENAI_API_KEY"] != "sk-company-real"
    assert env["GOOSE_MODEL"] == "company-model" and env["GOOSE_PATH_ROOT"] == "/work/.goose"
    assert env["GOOSE_DISABLE_KEYRING"] == "1"
    joined = " ".join(f"{k}={v}" for k, v in env.items())
    assert "sk-company-real" not in joined and "model.internal" not in joined
    assert "JWT_SIGNING_KEY" not in env and "DATABASE_URL" not in env
    assert "extra_hosts" not in docker.created[0].opts          # 那张网上没有通往服务器本机的路
    assert runner.user_for_model_token(env["OPENAI_API_KEY"]) == "u-1"
    assert runner.user_for_model_token("rtqen-guess") is None
    await runner.stop("u-1")
    assert runner.user_for_model_token(env["OPENAI_API_KEY"]) is None      # 容器没了令牌就作废
    await runner.shutdown()


async def test_direct_mode_gives_the_real_address(model):
    conf = DockerGooseSettings(_env_file=None, goose_docker_model="direct", goose_docker_memory="512m",
                               goose_docker_cpus=0.5, goose_docker_pids=64)
    runner, docker, _ = make(conf=conf)
    await runner.ensure("u-1")
    o = docker.created[0].opts
    assert o["environment"]["OPENAI_HOST"] == "http://model.internal:8000"
    assert o["environment"]["OPENAI_API_KEY"] == "sk-company-real"
    assert o["extra_hosts"] == {"host.docker.internal": "host-gateway"}
    assert docker.networks.items["rtqen-goose-u-1"].kw["internal"] is False
    assert o["mem_limit"] == "512m" and o["nano_cpus"] == 500_000_000 and o["pids_limit"] == 64
    await runner.shutdown()


async def test_each_user_gets_own_container_and_secret(model):
    runner, docker, _ = make()
    a, b = await runner.ensure("u-1"), await runner.ensure("u-2")
    assert await runner.ensure("u-1") is a and len(docker.created) == 2          # 再要一次还是原来那个
    sa, sb = (c.opts["environment"]["GOOSE_SERVER__SECRET_KEY"] for c in docker.created)
    assert sa != sb and a.ws_url != b.ws_url
    assert docker.created[0].opts["volumes"].keys() != docker.created[1].opts["volumes"].keys()
    assert runner.get("u-1") is a and runner.get("nobody") is None
    await runner.shutdown()
    assert all(c.removed for c in docker.created)
    assert set(docker.volumes.items) == {"rtqen-goose-u-1", "rtqen-goose-u-2"}   # 卷留着


async def test_session_folder_is_made_inside_the_container(model):
    runner, docker, _ = make()
    inst = await runner.ensure("u-1")
    assert str(inst.session_dir("abc-123")) == "/work/sessions/abc-123"
    inst.session_dir("abc-123")
    assert docker.created[0].execs == [["mkdir", "-p", "/work/sessions/abc-123"]]   # 同一个只建一次
    with pytest.raises(GooseUnavailable):
        inst.session_dir("../etc")
    await runner.shutdown()


async def test_clear_errors(model, monkeypatch):
    runner, docker, _ = make()
    monkeypatch.setattr(goose_settings, "steward_mcp_url", "http://127.0.0.1:8290/mcp")
    with pytest.raises(GooseUnavailable, match="STEWARD_MCP_URL"):
        await runner.ensure("u-1")
    monkeypatch.setattr(goose_settings, "steward_mcp_url", "http://10.0.0.5:8080/mcp")
    with pytest.raises(GooseUnavailable, match="要写成名字"):       # 后端在每张网上的地址都不一样
        await runner.ensure("u-1")
    monkeypatch.setattr(goose_settings, "steward_mcp_url", "http://server:8080/mcp")
    monkeypatch.setattr(goose_settings, "openai_host", "")
    with pytest.raises(GooseUnavailable, match="OPENAI_HOST"):
        await runner.ensure("u-1")
    monkeypatch.setattr(goose_settings, "openai_host", "http://model.internal:8000")
    docker.image_missing = True
    with pytest.raises(GooseUnavailable, match="docker build"):
        await runner.ensure("u-1")
    with pytest.raises(GooseUnavailable, match="账号编号"):
        await runner.ensure("u 1; rm -rf /")
    assert docker.created == []
    assert [n for n in docker.networks.items if n.startswith("rtqen-goose")] == []     # 没起成的不留网


async def test_unhealthy_container_is_removed_and_reported(model):
    runner, docker, _ = make(ok=False, start_timeout=0.5)
    with pytest.raises(GooseUnavailable, match="缺少系统库"):
        await runner.ensure("u-1")
    assert docker.created[0].removed and runner.get("u-1") is None
    assert "rtqen-goose-u-1" not in docker.networks.items
    # 一起来就退出的也一样
    runner, docker, _ = make()
    docker.start_status = "exited"
    with pytest.raises(GooseUnavailable, match="没能起来"):
        await runner.ensure("u-1")
    assert docker.created[0].removed


async def test_idle_containers_are_stopped_but_busy_ones_are_not(model):
    runner, docker, _ = make(idle_minutes=0)
    a, b = await runner.ensure("u-1"), await runner.ensure("u-2")
    with b.using():
        assert await runner.reap_idle() == ["u-1"]
        assert docker.created[0].removed and not docker.created[1].removed
        assert not a.alive and b.alive
    assert await runner.reap_idle() == ["u-2"]
    await runner.shutdown()


async def test_container_that_died_is_replaced(model):
    runner, docker, _ = make()
    first = await runner.ensure("u-1")
    docker.created[0].status = "exited"                 # 被人停了、内存超了被杀
    second = await runner.ensure("u-1")
    assert second is not first and not first.alive and len(docker.created) == 2
    assert docker.created[0].removed and not docker.created[1].removed
    await runner.shutdown()


async def test_reattach_after_backend_restart(model):
    docker = FakeDocker()
    old, _, _ = make(docker)
    inst = await old.ensure("u-1")
    token = docker.created[0].opts["environment"]["OPENAI_API_KEY"]
    # 后端被杀掉：没走到 shutdown，容器还在。另外放一个停着的、一个不是我们的
    stopped = docker.containers.run(name="rtqen-goose-u-9", labels={"rtqen.goose": "1", "rtqen.goose.user": "u-9"},
                                    network="rtqen-goose", environment={"GOOSE_SERVER__SECRET_KEY": "s"}, image="x")
    stopped.status = "exited"
    other = docker.containers.run(name="someone-else", labels={}, network="bridge", environment={}, image="x")
    # 还留着一张没人用的网（那个人的容器自己死了），和一张不是我们的网
    docker.networks.create("rtqen-goose-u-7", labels={"rtqen.goose": "1", "rtqen.goose.user": "u-7"},
                           ipam={"Config": [{"Subnet": "10.213.9.0/28"}]}).join(docker.backend.id)
    docker.networks.create("not-ours", ipam={"Config": [{"Subnet": "192.168.77.0/24"}]})
    # 后端是新起的容器：原来接在那张网上的那一头没了
    net = docker.networks.items["rtqen-goose-u-1"]
    net.members.pop(docker.backend.id)

    new, _, _ = make(docker, idle_minutes=0)
    assert await new.adopt() == ["u-1"]
    assert docker.backend.id in net.members                             # 后端重新接上了这个人的网
    assert "rtqen-goose-u-7" not in docker.networks.items and "not-ours" in docker.networks.items
    again = new.get("u-1")
    assert again is not None and again.ws_url == inst.ws_url            # 密钥从容器的环境变量里读回来了
    assert new.user_for_model_token(token) == "u-1"
    assert stopped.removed and not other.removed
    assert await new.ensure("u-1") is again and len(docker.created) == 3   # 没有再起新的
    assert await new.reap_idle() == ["u-1"]                             # 认回来的照常算闲置
    assert not other.removed
    await new.shutdown()


async def test_shutdown_can_leave_containers_running(model):
    conf = DockerGooseSettings(_env_file=None, goose_docker_stop_on_shutdown=False)
    runner, docker, _ = make(conf=conf)
    await runner.ensure("u-1")
    await runner.shutdown()
    assert not docker.created[0].removed and runner.get("u-1") is None
    assert set(docker.networks.items["rtqen-goose-u-1"].members) == {docker.backend.id, docker.created[0].id}


async def test_stale_container_with_same_name_is_replaced(model):
    docker = FakeDocker()
    stale = docker.containers.run(name="rtqen-goose-u-1", labels={}, network="x", environment={}, image="x")
    runner, _, _ = make(docker)
    runner._adopted = True
    await runner.ensure("u-1")
    assert stale.removed and len(docker.created) == 2
    await runner.shutdown()


def test_runner_choice(monkeypatch):
    set_runner(None)
    monkeypatch.setattr(goose_settings, "goose_runner", "docker")
    try:
        assert isinstance(get_runner(), DockerRunner)
        set_runner(None)
        monkeypatch.setattr(goose_settings, "goose_runner", "k8s")
        with pytest.raises(GooseUnavailable, match="local 或 docker"):
            get_runner()
    finally:
        set_runner(None)
    assert container_name("abc") == "rtqen-goose-abc"


# ── 模型转发 ──────────────────────────────────────────────

@pytest.fixture()
def proxy(model):
    """一个只挂了模型转发的小应用、一个假模型、一个登记了 u-1 容器令牌的 DockerRunner。"""
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "company-model"}]})
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n')

    runner = DockerRunner(client=FakeDocker(), http=FakeStatus(), conf=DockerGooseSettings(_env_file=None))
    runner._tokens["rtqen-tok-1"] = "u-1"
    set_runner(runner)
    set_model_client(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    app = FastAPI()
    app.include_router(model_router)
    yield TestClient(app), seen
    set_model_client(None)
    set_runner(None)


def test_model_proxy_swaps_in_the_real_key(proxy):
    client, seen = proxy
    r = client.post("/internal/model/v1/chat/completions", json={"model": "company-model", "stream": True},
                    headers={"Authorization": "Bearer rtqen-tok-1", "X-Real-IP": "1.2.3.4", "Cookie": "a=b"})
    assert r.status_code == 200 and "[DONE]" in r.text and r.headers["content-type"].startswith("text/event-stream")
    (req,) = seen
    assert str(req.url) == "http://model.internal:8000/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-company-real"
    assert "x-real-ip" not in req.headers and "cookie" not in req.headers
    assert b"company-model" in req.content
    assert client.get("/internal/model/v1/models", headers={"Authorization": "Bearer rtqen-tok-1"}).json()["data"]


def test_model_proxy_refuses_everyone_else(proxy):
    client, seen = proxy
    assert client.post("/internal/model/v1/chat/completions", json={}).status_code == 401
    r = client.post("/internal/model/v1/chat/completions", json={}, headers={"Authorization": "Bearer sk-company-real"})
    assert r.status_code == 401 and r.json()["code"] == "MODEL_TOKEN_INVALID"
    # 只转 v1/ 下面的
    assert client.get("/internal/model/admin/keys", headers={"Authorization": "Bearer rtqen-tok-1"}).status_code == 404
    assert seen == []


def test_model_proxy_only_works_with_docker_runner(proxy):
    client, seen = proxy
    set_runner(None)                                        # 换回本机进程那种
    r = client.post("/internal/model/v1/chat/completions", json={}, headers={"Authorization": "Bearer rtqen-tok-1"})
    assert r.status_code == 401 and seen == []


# ── 从容器那张网来的只许碰两处 ─────────────────────────────

def gated_app(subnet="172.31.91.0/24"):
    inner = FastAPI()

    @inner.get("/mcp")
    @inner.post("/mcp/x")
    @inner.get("/internal/model/v1/models")
    @inner.get("/api/auth/me")
    @inner.post("/api/remote/lan-proof")
    @inner.get("/mcpx")
    def ok():
        return {"ok": True}

    return GooseNetGate(inner, subnet)


@pytest.mark.parametrize("path,method,status", [
    ("/mcp", "GET", 200), ("/mcp/x", "POST", 200), ("/internal/model/v1/models", "GET", 200),
    ("/api/auth/me", "GET", 403), ("/api/remote/lan-proof", "POST", 403), ("/mcpx", "GET", 403),
])
def test_gate_limits_requests_from_goose_network(path, method, status):
    inside = TestClient(gated_app(), client=("172.31.91.7", 5000))
    r = inside.request(method, path, headers={"X-Real-IP": "192.168.1.5", "X-Forwarded-For": "192.168.1.5"})
    assert r.status_code == status
    if status == 403:
        assert r.json()["code"] == "GOOSE_NET_ONLY_TOOLS"
    # 别的来源不受影响
    assert TestClient(gated_app(), client=("172.31.90.3", 5000)).request(method, path).status_code == 200


def test_gate_is_open_when_subnet_unknown_and_accepts_a_callable():
    assert TestClient(GooseNetGate(gated_app().app, None), client=("172.31.91.7", 1)).get("/api/auth/me").status_code == 200
    net = ipaddress.ip_network("10.9.0.0/16")
    assert TestClient(GooseNetGate(gated_app().app, lambda: net), client=("10.9.3.4", 1)).get("/api/auth/me").status_code == 403


async def test_install_gate_only_for_docker_runner(model, monkeypatch):
    def gates(app) -> int:
        return sum(1 for m in app.user_middleware if m.cls is GooseNetGate)

    set_runner(None)
    try:
        monkeypatch.setattr(goose_settings, "goose_runner", "local")
        app = FastAPI()
        assert dr.install_gate(app) is False and gates(app) == 0
        runner, _, _ = make()                                            # 每人一张网：挡的是切网用的那一大段
        set_runner(runner)
        monkeypatch.setattr(goose_settings, "goose_runner", "docker")
        assert dr.install_gate(app) is True and gates(app) == 1
        assert dr.install_gate(app) is True and gates(app) == 1          # 不重复加

        @app.get("/api/x")
        @app.get("/mcp")
        def ok():
            return {"ok": True}

        inside = TestClient(app, client=(str(runner.goose_subnet()[7]), 5000))
        assert inside.get("/api/x").status_code == 403 and inside.get("/mcp").status_code == 200
        assert TestClient(app, client=("172.31.90.3", 5000)).get("/api/x").status_code == 200
        # 换成本机进程那种管理：不挡了（网段是每个请求现问的）
        set_runner(None)
        monkeypatch.setattr(goose_settings, "goose_runner", "local")
        assert inside.get("/api/x").status_code == 200
    finally:
        set_runner(None)


def test_create_app_adds_the_gate_through_the_middleware_hook(app, monkeypatch):   # app：先把测试用的库备好
    from app.main import create_app

    monkeypatch.setattr(goose_settings, "goose_runner", "docker")
    app = create_app()
    names = [m.cls.__name__ for m in app.user_middleware]
    # 后加的在前面（更外面）：先看是不是从 goose 容器来的，再轮到桌面端的通道把关
    assert names.index("GooseNetGate") < names.index("RemoteGateMiddleware")
    monkeypatch.setattr(goose_settings, "goose_runner", "local")
    assert "GooseNetGate" not in [m.cls.__name__ for m in create_app().user_middleware]


# ── 网要连服务器自己那一头也隔开 ──────────────────────────

GATEWAY = "com.docker.network.bridge.gateway_mode_ipv4"


@pytest.mark.parametrize("isolation", ["per-user", "shared"])
def test_networks_have_no_address_on_the_host(model, isolation):
    docker = FakeDocker()
    r = DockerRunner(client=docker, conf=DockerGooseSettings(_env_file=None, goose_docker_isolation=isolation,
                                                             goose_docker_backend=BACKEND))
    net = docker.networks.get(r._ensure_network("u-1"))
    assert net.kw["internal"] is True and net.kw["options"] == {GATEWAY: "isolated"}


@pytest.mark.parametrize("engine", ["27.5.1", "24.0.7", ""])
def test_old_docker_is_refused_not_silently_accepted(model, engine):
    docker = FakeDocker()
    docker.engine = engine
    r = DockerRunner(client=docker, conf=DockerGooseSettings(_env_file=None, goose_docker_backend=BACKEND))
    with pytest.raises(GooseUnavailable, match="28 以上"):
        r._ensure_network("u-1")
    # 管理员加好防火墙、明说用老样子的，才照老样子建
    r = DockerRunner(client=docker, conf=DockerGooseSettings(_env_file=None, goose_docker_backend=BACKEND, goose_docker_gateway="nat"))
    net = docker.networks.get(r._ensure_network("u-1"))
    assert net.kw["internal"] is True and "options" not in net.kw
