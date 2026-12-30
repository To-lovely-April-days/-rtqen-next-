"""核对 deploy/.env.example 没漏设置、docker-compose.yml 能读。

跑法（在 server 文件夹里）：
    ~/.local/bin/uv run pytest ../deploy/tests -q -p no:cacheprovider

查三件事：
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
    assert {"FILES_ROOT", "DINGTALK_APP_KEY", "DINGTALK_APP_SECRET"} <= direct


def test_设置类和实际的类对得上():
    """按源码找出来的字段，和真的把类导进来看到的字段要一样。"""
    from app.core.config import Settings
    from app.goose.settings import GooseSettings

    real = {n.upper() for n in Settings.model_fields} | {n.upper() for n in GooseSettings.model_fields}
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
    # 跑命令、写文件：现在 goose 和后端同一个容器，不能开
    assert keys["GOOSE_DEVELOPER_TOOLS"] == (False, "")
    # 这几项默认值就是对的，启用了反而容易填错
    for name in ("GOOSE_BIN", "GOOSE_ROOT", "GOOSE_RUNNER", "STEWARD_MCP_URL", "FILES_ROOT", "DATABASE_URL"):
        assert keys[name][0] is False, f"{name} 不该启用"


def test_带井号的默认值和后端的默认值一样():
    """.env.example 里「# NAME=默认值」写的默认值，要和后端代码里的一样，免得说明骗人。"""
    from app.core.config import Settings
    from app.goose.settings import GooseSettings

    keys = env_example_keys()
    for cls in (Settings, GooseSettings):
        for field, info in cls.model_fields.items():
            name = field.upper()
            active, shown = keys[name]
            default = info.default
            if active or shown == "" or isinstance(default, (dict, list)):
                continue
            if name == "DATABASE_URL" or default == "":      # 默认是空的那些，写的是填法的例子，不是默认值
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


def test_默认的工具地址对得上容器里的端口():
    """goose 找我们的工具默认走 127.0.0.1:8080；后端在容器里就得听 8080，不然默认值就不对了。"""
    from app.goose.settings import GooseSettings

    assert GooseSettings.model_fields["steward_mcp_url"].default == "http://127.0.0.1:8080/mcp"
    dockerfile = (SERVER / "Dockerfile").read_text(encoding="utf-8")
    assert '"--port", "8080"' in dockerfile
    doc = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text(encoding="utf-8"))
    assert doc["services"]["server"]["ports"][0].endswith(":8080")
    assert doc["services"]["web"]["environment"]["API_TARGET"] == "http://server:8080"


def test_readme_讲了模型怎么配():
    text = (DEPLOY / "README.md").read_text(encoding="utf-8")
    assert "还在写" not in text and "等它写完" not in text
    for word in ("OPENAI_HOST", "GOOSE_MODEL", "DINGTALK_APP_KEY", "GOOSE_DEVELOPER_TOOLS"):
        assert word in text, f"README 里没提 {word}"


def test_readme_一个代码块只有一条命令():
    text = (DEPLOY / "README.md").read_text(encoding="utf-8")
    for block in re.findall(r"```bash\n(.*?)```", text, flags=re.S):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        assert len(lines) == 1, f"这个代码块不止一条命令：{block!r}"
