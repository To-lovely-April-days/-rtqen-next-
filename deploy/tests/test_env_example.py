"""核对 deploy/.env.example 没漏设置、docker-compose.yml 能读。

跑法（在 server 文件夹里）：
    ~/.local/bin/uv run pytest ../deploy/tests -q -p no:cacheprovider

查这几件事（另有 test_migrate.py 测老数据搬迁的脚本）：
1. 后端认的每一项设置（core/config.py 的 Settings、goose/settings.py 的 GooseSettings、
   以及各模块直接从环境变量读的），.env.example 里都有一行（启用的或带 # 的都算）。
   以后谁在后端加了新设置而没补到 .env.example，这里就会不过。
2. docker-compose.yml 里用到的 ${变量}，.env.example 里都有。
3. README 里没有再说「模型的设置以后补」。
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[1]
REPO = DEPLOY.parent
SERVER = REPO / "server"
APP = SERVER / "app"

if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

# 后端代码里从环境变量读、但不该出现在 .env.example 里的（要写明为什么）
NOT_DEPLOY_SETTINGS: dict[str, str] = {}

# 原样转给 goose 进程的系统环境变量（runner.py 的 _PASS_ENV），不是我们的设置
SYSTEM_ENV = {
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "USER", "LOGNAME", "SHELL",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
}


def env_example_keys() -> dict[str, tuple[bool, str]]:
    """.env.example 里的每一项：名字 → (是不是启用的, 值)。带 # 的「# NAME=值」也算。"""
    out: dict[str, tuple[bool, str]] = {}
    for line in (DEPLOY / ".env.example").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(#\s?)?([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            active = m.group(1) is None
            # 同名出现两次时，启用的那一行说了算
            if m.group(2) not in out or active:
                out[m.group(2)] = (active, m.group(3))
    return out


def settings_class_names() -> set[str]:
    """所有 pydantic 设置类的字段名（大写）。按源码找 BaseSettings 的子类，新加的设置文件也能找到。"""
    names: set[str] = set()
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "BaseSettings" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.ClassDef) and any(
                (isinstance(b, ast.Name) and b.id == "BaseSettings")
                or (isinstance(b, ast.Attribute) and b.attr == "BaseSettings")
                for b in node.bases
            ):
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                        if stmt.target.id != "model_config":
                            names.add(stmt.target.id.upper())
    return names


def direct_env_names() -> set[str]:
    """各模块直接从环境变量读的名字：os.environ.get("X") / os.environ["X"] / os.getenv("X")，
    以及「先看 settings 上有没有、没有再读环境变量」的写法：getattr(settings, "x", ...) 和 org/env.py 的 _get("x")。"""
    names: set[str] = set()
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        names.update(re.findall(r"""environ\.get\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""", text))
        names.update(re.findall(r"""environ\[\s*["']([A-Za-z_][A-Za-z0-9_]*)["']\s*\]""", text))
        names.update(re.findall(r"""getenv\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""", text))
        names.update(n.upper() for n in re.findall(r"""getattr\(\s*settings\s*,\s*["']([a-z_][a-z0-9_]*)["']""", text))
        if "os.environ.get(name.upper()" in text:
            names.update(n.upper() for n in re.findall(r"""\b_get\(\s*["']([a-z_][a-z0-9_]*)["']""", text))
    return {n for n in names if n.upper() not in SYSTEM_ENV}


def test_找得到后端的设置():
    """上面两个找法要是因为代码改了写法而一项都找不到，下面的检查就成了摆设，所以先验它们自己。"""
    cls = settings_class_names()
    assert {"DATABASE_URL", "JWT_SIGNING_KEY", "RAGFLOW_URL"} <= cls
    assert {"OPENAI_HOST", "GOOSE_MODEL", "STEWARD_MCP_URL", "CHAT_MAX_RUNNING"} <= cls
    direct = direct_env_names()
    assert {"FILES_ROOT", "NODE_IS_HEADQUARTERS"} <= direct


def test_设置类和实际的类对得上():
    """按源码找出来的字段，和真的把类导进来看到的字段要一样。"""
    from app.core.config import Settings
    from app.goose.docker_runner import DockerGooseSettings
    from app.goose.settings import GooseSettings

    real = set()
    for cls in (Settings, GooseSettings, DockerGooseSettings):
        real |= {n.upper() for n in cls.model_fields}
    assert real <= settings_class_names()


def test_后端认的设置_env_example_里都有():
    keys = env_example_keys()
    wanted = (settings_class_names() | direct_env_names()) - set(NOT_DEPLOY_SETTINGS)
    missing = sorted(wanted - set(keys))
    assert not missing, f".env.example 里漏了这些设置：{missing}"


@pytest.mark.parametrize("name", [
    # 审查时点名漏掉的那一批
    "OPENAI_HOST", "OPENAI_API_KEY", "GOOSE_MODEL", "GOOSE_PROVIDER", "GOOSE_CONTEXT_LIMIT", "GOOSE_MODE",
    "GOOSE_ROOT", "GOOSE_BIN", "GOOSE_RUNNER", "GOOSE_IDLE_MINUTES", "GOOSE_START_TIMEOUT",
    "GOOSE_DEVELOPER_TOOLS", "STEWARD_MCP_URL", "CHAT_MAX_RUNNING", "CHAT_ASK_MINUTES",
    "FILES_ROOT", "DINGTALK_APP_KEY", "DINGTALK_APP_SECRET",
])
def test_点名的设置都在(name: str):
    assert name in env_example_keys()


def test_模型三项是填好的():
    """照着 README 走到底就能对话：模型地址、模型名、密钥三项在 .env.example 里是启用的、有值的。"""
    keys = env_example_keys()
    for name in ("OPENAI_HOST", "GOOSE_MODEL", "OPENAI_API_KEY"):
        active, value = keys[name]
        assert active and value.strip(), f"{name} 要启用并且有值"
    host = keys["OPENAI_HOST"][1]
    # 从容器里连服务器本机，不能写 127.0.0.1；也不能带 /v1（goose 自己接）
    assert "host.docker.internal" in host
    assert "127.0.0.1" not in host and "localhost" not in host
    assert not host.rstrip("/").endswith("/v1")


def test_危险和不用填的设置没有启用():
    keys = env_example_keys()
    # 跑命令、写文件：平时 goose 和后端同一个容器，不能开
    assert keys["GOOSE_DEVELOPER_TOOLS"] == (False, "")
    # 这几项默认值就是对的，启用了反而容易填错
    for name in ("GOOSE_BIN", "GOOSE_ROOT", "GOOSE_RUNNER", "STEWARD_MCP_URL", "FILES_ROOT", "DATABASE_URL"):
        assert keys[name][0] is False, f"{name} 不该启用"


def test_带井号的默认值和后端的默认值一样():
    """.env.example 里「# NAME=默认值」写的默认值，要和后端代码里的一样，免得说明骗人。"""
    from app.core.config import Settings
    from app.goose.docker_runner import DockerGooseSettings
    from app.goose.settings import GooseSettings

    keys = env_example_keys()
    for cls in (Settings, GooseSettings, DockerGooseSettings):
        for field, info in cls.model_fields.items():
            name = field.upper()
            active, shown = keys[name]
            default = info.default
            if active or shown == "" or isinstance(default, (dict, list)):
                continue
            # 默认是空的、没配的那些，写的是填法的例子，不是默认值
            if name == "DATABASE_URL" or default == "" or default is None:
                continue
            if isinstance(default, bool):
                assert shown == str(default).lower(), name
            elif isinstance(default, (int, float)):
                assert float(shown) == float(default), name
            else:
                assert shown == str(default), name


def test_compose_能读_用到的变量都有说明():
    text = (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    assert {"pg", "server", "web"} <= set(doc["services"])
    keys = env_example_keys()
    used = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", text))
    missing = sorted(used - set(keys))
    assert not missing, f"docker-compose.yml 用到、但 .env.example 里没有的变量：{missing}"


def test_compose_把_env_整份交给后端():
    """模型、钉钉这些设置没有在 compose 里一项项列，靠的是 env_file 整份交过去；这条不能丢。"""
    doc = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text(encoding="utf-8"))
    server = doc["services"]["server"]
    assert ".env" in server["env_file"]
    assert "host.docker.internal:host-gateway" in server["extra_hosts"]
    # compose 里写死的项不能把模型的设置盖掉
    assert not {"OPENAI_HOST", "GOOSE_MODEL", "OPENAI_API_KEY"} & set(server.get("environment", {}))
    # 技能和规矩构建时装进镜像，不再另外挂（挂了会盖住镜像里的）
    dockerfile = (SERVER / "Dockerfile").read_text(encoding="utf-8")
    assert server["build"]["additional_contexts"]["skills"] == "../skills"
    assert (REPO / "skills" / "_system" / "规矩.md").is_file() and "COPY --from=skills" in dockerfile
    assert server["environment"]["SKILLS_DIR"] == "/app/skills" and "SKILLS_DIR=/app/skills" in dockerfile
    assert not any("/app/skills" in v for v in server["volumes"])
    # 平时 goose 在后端容器里起，不能默认就换成每人一个容器
    assert "GOOSE_RUNNER" not in server.get("environment", {})


def compose(name: str = "docker-compose.yml") -> dict:
    return yaml.safe_load((DEPLOY / name).read_text(encoding="utf-8"))


def test_工具地址对得上容器里的端口():
    """后端代码里 goose 找工具的默认地址是本机开发的 8290；容器里后端听 8080，所以 compose 必须把它换掉。"""
    from app.goose.settings import GooseSettings

    assert GooseSettings.model_fields["steward_mcp_url"].default == "http://127.0.0.1:8290/mcp"
    dockerfile = (SERVER / "Dockerfile").read_text(encoding="utf-8")
    assert '"--port", "8080"' in dockerfile
    doc = compose()
    server = doc["services"]["server"]
    assert server["environment"]["STEWARD_MCP_URL"] == "${STEWARD_MCP_URL:-http://127.0.0.1:8080/mcp}"
    assert server["ports"][0].endswith(":8080")
    assert doc["services"]["web"]["environment"]["API_TARGET"] == "http://server:8080"


def test_只信界面那张网传来的来访地址():
    """操作记录里的 IP、「从 goose 容器来的只放行两处」都靠来访地址；谁都信（*）的话跑代码的容器能冒充别人。"""
    import ipaddress

    from uvicorn.middleware.proxy_headers import _TrustedHosts

    # 只看会执行的行，说明里提到 * 不算
    lines = [ln for ln in (SERVER / "Dockerfile").read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#")]
    text = "\n".join(lines)
    assert "FORWARDED_ALLOW_IPS=127.0.0.1" in text and "STEWARD_MCP_URL=http://127.0.0.1:8080/mcp" in text
    assert "--proxy-headers" in text and "--forwarded-allow-ips" not in text      # 命令里写死了，环境变量就不管用了
    doc = compose()
    allow = doc["services"]["server"]["environment"]["FORWARDED_ALLOW_IPS"]
    assert allow == "${RTQEN_FRONT_SUBNET:-172.31.90.0/24}" == doc["networks"]["default"]["ipam"]["config"][0]["subnet"]
    trusted = _TrustedHosts("172.31.90.0/24")                                       # uvicorn 认得网段这种写法
    assert "172.31.90.3" in trusted and "10.213.0.2" not in trusted
    assert ipaddress.ip_network("172.31.90.0/24").is_private


def test_工具容器从搬来的文件夹构建():
    doc = compose()
    for name, port in (("sandbox", None), ("office", None), ("browser", None)):
        svc = doc["services"][name]
        ctx = DEPLOY / svc["build"]["context"]
        assert ctx.is_dir() and (ctx / "Dockerfile").is_file(), f"{name} 的构建文件夹不在"
        assert svc["image"] == f"rtqen-{name}" and svc["profiles"] == ["tools"]
        assert svc["cap_drop"] == ["ALL"] and "no-new-privileges:true" in svc["security_opt"]
        assert "ports" not in svc, f"{name} 不该往服务器上开端口"
    # 跑代码的：只接出不去的那张网、只读、有上限
    sandbox = doc["services"]["sandbox"]
    assert sandbox["networks"] == ["sandbox"] and doc["networks"]["sandbox"]["internal"] is True
    assert sandbox["read_only"] is True and sandbox["pids_limit"] and sandbox["mem_limit"]
    assert "sandbox" in doc["services"]["server"]["networks"]
    # 联网搜索：设置文件在
    searx = doc["services"]["searxng"]
    assert searx["profiles"] == ["tools"] and "ports" not in searx
    assert (DEPLOY / "searxng" / "settings.yml").is_file()
    assert any(v.startswith("./searxng/settings.yml:") and v.endswith(":ro") for v in searx["volumes"])
    # 画图：构建文件夹在（里面有没有 Dockerfile 见 compose 里的说明），自己一个开关，不跟着 tools 一起起
    imagegen = doc["services"]["imagegen"]
    assert (DEPLOY / imagegen["build"]["context"]).is_dir() and imagegen["profiles"] == ["imagegen"]
    assert doc["services"]["dwsim"]["profiles"] == ["dwsim"]
    # 平时起的三个不带开关
    for name in ("pg", "server", "web"):
        assert "profiles" not in doc["services"][name]


def test_每人一个容器的叠加文件():
    text = (DEPLOY / "docker-compose.docker-runner.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    keys = env_example_keys()
    missing = sorted(set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", text)) - set(keys))
    assert not missing, f"docker-compose.docker-runner.yml 用到、但 .env.example 里没有的变量：{missing}"
    server = doc["services"]["server"]
    env = server["environment"]
    assert env["GOOSE_RUNNER"] == "docker"
    # goose 容器靠这个地址找后端：不能是本机地址，要是那张网上后端的名字
    assert env["STEWARD_MCP_URL"] == "http://server:8080/mcp"
    # 每人一张网：网是后端在起容器时建的，这里不能再有一张大家共用的，后端也不预先接在哪张 goose 网上
    assert env["GOOSE_DOCKER_ISOLATION"] == "${GOOSE_DOCKER_ISOLATION:-per-user}"
    assert "networks" not in server
    assert "goose" not in compose()["services"]["server"]["networks"]
    from app.goose.docker_runner import DockerGooseSettings

    conf = DockerGooseSettings(_env_file=None)
    assert conf.goose_docker_isolation == "per-user"
    assert env["GOOSE_DOCKER_NETWORK"] == conf.goose_docker_network == "rtqen-goose"
    assert env["GOOSE_DOCKER_POOL"] == "${GOOSE_DOCKER_POOL:-%s}" % conf.goose_docker_pool
    # 后端要看得到来访的真地址：不能信所有人传来的 X-Forwarded-For
    # 这两项在平时那一份里（见 test_只信界面那张网传来的来访地址），这里不另外写、也不盖掉
    assert "command" not in server and "FORWARDED_ALLOW_IPS" not in env and "networks" not in doc
    # goose 用的那一大段和界面那张网不能重（后端按来源地址分是不是 goose 容器来的）
    import ipaddress

    assert not ipaddress.ip_network(conf.goose_docker_pool).overlaps(ipaddress.ip_network("172.31.90.0/24"))
    assert "/var/run/docker.sock:/var/run/docker.sock" in server["volumes"]
    # 平时那一份不挂 Docker 的 sock
    assert "docker.sock" not in (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
    # 构建镜像用的那一项不会被启动、也不挂任何东西
    gu = doc["services"]["goose-user"]
    assert gu["profiles"] == ["goose-image"] and "volumes" not in gu and gu["image"] == "rtqen-goose-user"
    assert (DEPLOY / gu["build"]["context"] / "Dockerfile").is_file()


def test_goose_用户镜像不带多余的东西():
    raw = (DEPLOY / "goose-user" / "Dockerfile").read_text(encoding="utf-8")
    text = "\n".join(ln for ln in raw.splitlines() if not ln.lstrip().startswith("#"))      # 说明不算
    assert "USER goose" in text and '"--host", "0.0.0.0"' in text and "3284" in text
    for word in ("apt-get install", "pip install", "curl", "sudo"):
        assert word not in text, f"每人一个容器的镜像里不该有 {word}"
    from app.goose import docker_runner

    assert docker_runner.GOOSE_PORT == 3284 and str(docker_runner.WORK) == "/work"
    assert f"GOOSE_PATH_ROOT={docker_runner.WORK}/.goose" in text


def test_readme_讲了模型怎么配():
    text = (DEPLOY / "README.md").read_text(encoding="utf-8")
    assert "还在写" not in text and "等它写完" not in text
    for word in ("OPENAI_HOST", "GOOSE_MODEL", "DINGTALK_APP_KEY", "GOOSE_DEVELOPER_TOOLS", "DOCKER_GID",
                 "docker-compose.docker-runner.yml", "pg_restore", "migrate_old.py", "--profile tools"):
        assert word in text, f"README 里没提 {word}"


def test_readme_一个代码块只有一条命令():
    text = (DEPLOY / "README.md").read_text(encoding="utf-8")
    for block in re.findall(r"```bash\n(.*?)```", text, flags=re.S):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        assert len(lines) == 1, f"这个代码块不止一条命令：{block!r}"


def test_readme_说清了桌面客户端认死的端口():
    """已经发出去的客户端连的是「公司服务器在通道里的地址:8080」，写死在客户端里；中转只是通道，转不了端口。"""
    text = (DEPLOY / "README.md").read_text(encoding="utf-8")
    part = text.split("## 桌面客户端", 1)[1].split("\n## ", 1)[0]
    assert "10.8.0.3:8080" in part and "WEB_PORT" in part and "RTQEN_TARGET" in part
    assert "中转那头要把请求转到" not in text                 # 以前写错的那句话不能回来
    assert "wg-lockdown.sh on 8080 8280" in part
    # .env.example 里 WEB_PORT 旁边也要提一句
    env_text = (DEPLOY / ".env.example").read_text(encoding="utf-8")
    assert "8080" in env_text.split("WEB_PORT=", 1)[0].rsplit("════", 1)[1]


def test_工具容器的网和数据库那张网分开():
    """跑代码的、内置浏览器的各自一张网，上面只有它和后端；从那两张网来的请求后端不接。"""
    import ipaddress

    doc = compose()
    nets, services = doc["networks"], doc["services"]
    assert services["browser"]["networks"] == ["browser"] and services["sandbox"]["networks"] == ["sandbox"]
    # 其余的工具共用一张：和数据库、界面不在一起（后端信界面那张网上传来的来访地址，它们在上面就能冒充别人）
    others = ("office", "searxng", "dwsim", "imagegen")
    assert all(services[n]["networks"] == ["tools"] for n in others)
    assert {"default", "sandbox", "browser", "tools"} == set(services["server"]["networks"])
    for name, svc in services.items():
        if name not in ("server", "browser", "sandbox", *others):
            assert not {"browser", "sandbox", "tools"} & set(svc.get("networks", [])), name
    # 留在界面那张网上的只有这几个
    on_default = {n for n, s in services.items() if "networks" not in s and s.get("network_mode") != "none"}
    assert on_default == {"pg", "web", "portal"}
    subnets = [nets[n]["ipam"]["config"][0]["subnet"] for n in ("default", "sandbox", "browser", "tools")]
    assert services["server"]["environment"]["BLOCKED_CLIENT_NETS"] == ",".join(subnets[1:])
    real = [ipaddress.ip_network(re.search(r":-([^}]+)}", s).group(1)) for s in subnets]
    from app.goose.docker_runner import DockerGooseSettings

    real.append(ipaddress.ip_network(DockerGooseSettings(_env_file=None).goose_docker_pool))
    assert not any(a.overlaps(b) for i, a in enumerate(real) for b in real[i + 1:])
    # 出不去的网，服务器自己这一头的地址也要去掉
    assert nets["sandbox"]["driver_opts"]["com.docker.network.bridge.gateway_mode_ipv4"] == "${SANDBOX_GATEWAY_MODE:-isolated}"
    readme = (DEPLOY / "README.md").read_text(encoding="utf-8")
    assert "Docker 版本" in readme and "GOOSE_DOCKER_GATEWAY" in readme and "SANDBOX_GATEWAY_MODE" in readme


@pytest.mark.parametrize("name,var,old", [
    ("searxng", "SEARXNG_SECRET", "rtqen-searxng-change-me"), ("dwsim", "DWSIM_TOKEN", "rtqen-dwsim-change-me"),
])
def test_工具容器的口令没有公开的默认值(name: str, var: str, old: str):
    """没填口令：平时那三个照样起（compose 里不能写 ${X:?}），开了这个工具的开关才拦下来。"""
    import os
    import subprocess

    text = (DEPLOY / "docker-compose.yml").read_text(encoding="utf-8")
    assert set(re.findall(r"\$\{%s[^}]*\}" % var, text)) == {"${%s:-}" % var}
    assert env_example_keys()[var] == (True, "")
    services = compose()["services"]
    svc, check = services[name], services[f"{name}-check"]
    assert svc["depends_on"] == {f"{name}-check": {"condition": "service_completed_successfully"}}
    assert check["profiles"] == svc["profiles"] and check["image"] == "rtqen-server" and "build" not in check
    assert check["restart"] == "no" and check["environment"] == {var: "${%s:-}" % var}
    # 真的跑一下那段检查
    assert check["command"][:2] == ["python", "-c"]
    for value, code in (("", 1), ("  ", 1), (old, 1), ("5f2c9a", 0)):
        r = subprocess.run([sys.executable, "-c", check["command"][2]], env={**os.environ, var: value},
                           capture_output=True, text=True, encoding="utf-8")
        assert r.returncode == code, value
        assert (var in r.stderr) is (code == 1)


def test_README_生成口令的那两条命令(tmp_path):
    """照着跑一遍：第 4 步把四项都填上；第 9 步给以前建的 .env 补上。"""
    import platform
    import shutil
    import subprocess

    if shutil.which("openssl") is None:
        pytest.skip("本机没有 openssl")
    text = (DEPLOY / "README.md").read_text(encoding="utf-8")
    cmds = [b.strip() for b in re.findall(r"```bash\n(.*?)```", text, flags=re.S) if "openssl rand" in b]
    assert len(cmds) == 2
    old = "POSTGRES_PASSWORD=a\nDWSIM_TOKEN=rtqen-dwsim-change-me\n# SEARXNG_SECRET=rtqen-searxng-change-me\nX=1"
    fresh = (DEPLOY / ".env.example").read_text(encoding="utf-8")
    for cmd, before, names in ((cmds[0], fresh, ("POSTGRES_PASSWORD", "JWT_SIGNING_KEY", "SEARXNG_SECRET", "DWSIM_TOKEN")),
                               (cmds[1], old, ("SEARXNG_SECRET", "DWSIM_TOKEN", "X"))):
        (tmp_path / ".env").write_text(before, encoding="utf-8")
        if platform.system() == "Darwin":                       # mac 的 sed 要多写一个空的后缀，服务器上是 GNU 的
            cmd = cmd.replace("sed -i ", "sed -i '' ")
        subprocess.run(["bash", "-c", cmd], cwd=tmp_path, check=True)
        lines = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
        for n in names:
            (hit,) = [ln for ln in lines if ln.startswith(n + "=")]
            assert len(hit) > len(n) + 1 and "change-me" not in hit, hit


def test_门户端口能改_PPT模板挂进后端():
    doc = compose()
    assert doc["services"]["portal"]["ports"] == ["${PORTAL_PORT:-8380}:80"]
    assert env_example_keys()["PORTAL_PORT"] == (True, "8380")
    from app.tools.ppt import DEFAULT_TEMPLATE_DIR

    assert f"./ppt-templates:{DEFAULT_TEMPLATE_DIR}:ro" in doc["services"]["server"]["volumes"]
    readme = (DEPLOY / "README.md").read_text(encoding="utf-8")
    assert "scp -r deploy/ppt-templates/*.pptx deploy/ppt-templates/previews" in readme and "vision.enabled" in readme
