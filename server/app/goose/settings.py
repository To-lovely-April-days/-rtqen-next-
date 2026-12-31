"""接 goose 这块自己的配置，全部从环境变量读（也认 server/.env）。

用法：``from app.goose.settings import goose_settings``。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| ``GOOSE_BIN`` | 自动找 | goose 程序的路径。不给就依次找：PATH 里的 goose、仓库里 spike/goose 装的那份 |
| ``GOOSE_ROOT`` | ``./data/goose`` | 每人一份的数据放哪：``<这里>/<账号编号>/root``（goose 自己的数据）和 ``/work``（工作文件夹） |
| ``GOOSE_RUNNER`` | ``local`` | ``local`` = 本机进程；``docker`` = 每人一个容器（``docker_runner.py``，设置是 ``GOOSE_DOCKER_*``；没在真的 Docker 上跑过） |
| ``GOOSE_PROVIDER`` | ``openai`` | 公司模型按 OpenAI 兼容接口接。下面三项是默认值：系统设置页「对话模型」填过的盖过它们（见 ``model.py``） |
| ``OPENAI_HOST`` | 空 | 公司模型的地址，如 ``http://10.0.0.5:8000`` |
| ``OPENAI_API_KEY`` | 空 | 公司模型的密钥 |
| ``GOOSE_MODEL`` | 空 | 模型名 |
| ``GOOSE_CONTEXT_LIMIT`` | ``1000000`` | 模型一次能装多少（goose 默认当 12.8 万） |
| ``GOOSE_MODE`` | ``auto`` | ``auto`` 工具不用问；``approve`` 每个工具都问用户；``smart_approve`` 只问敏感的 |
| ``GOOSE_IDLE_MINUTES`` | ``30`` | 一个人这么久没用，他那份 goose 就关掉 |
| ``GOOSE_START_TIMEOUT`` | ``30`` | 等 goose 起来最多几秒 |
| ``GOOSE_DEVELOPER_TOOLS`` | 空 | goose 自带的「跑命令、写文件」开哪几个，逗号隔开（如 ``shell,write``）。空着就不开。**要 ``GOOSE_RUNNER=docker``**，不然不让启动（本机开发开了 ``JWT_ALLOW_INSECURE_DEV_KEY`` 的除外） |
| ``GOOSE_TOOL_TIMEOUT`` | ``3600`` | 我们自己的工具一次最多跑几秒（goose 默认 300 秒一到就掐断，做 PPT、翻译文件不够用） |
| ``STEWARD_MCP_URL`` | ``http://127.0.0.1:8290/mcp`` | 我们自己的工具（app/tools）对 goose 的地址。默认按本机开发的 8290 端口；后端听在别的端口（容器里是 8080）就必须配 |
| ``SKILLS_DIR`` | 仓库根的 ``skills/`` | 系统自带的技能（``<代号>/SKILL.md``）和每条对话都要守的规矩（``_system/规矩.md``）放哪。镜像里是 ``/app/skills`` |
| ``LOCAL_GOOSE_DIR`` | ``/app/goose-client`` | 给同事电脑下载的 goose 程序包放哪（``deploy/goose-client`` 里的脚本取来的） |
| ``CHAT_MAX_RUNNING`` | ``6`` | 同时在答的对话最多几路（多的排队），免得把模型打满 |
| ``CHAT_ASK_MINUTES`` | ``30`` | 助手停下来问「让不让用这个工具」，这么久没人答就当不同意、这一轮结束 |
"""
from __future__ import annotations

import shutil
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class GooseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    goose_bin: str = ""
    goose_root: str = "./data/goose"
    goose_runner: str = "local"

    goose_provider: str = "openai"
    openai_host: str = ""
    openai_api_key: str = ""
    goose_model: str = ""
    goose_context_limit: int = 1_000_000
    goose_mode: str = "auto"

    goose_idle_minutes: float = 30
    goose_start_timeout: float = 30
    goose_developer_tools: list[str] | str = []

    goose_tool_timeout: int = 3600
    steward_mcp_url: str = "http://127.0.0.1:8290/mcp"
    skills_dir: str = ""
    local_goose_dir: str = "/app/goose-client"

    chat_max_running: int = 6
    chat_ask_minutes: float = 30

    @field_validator("goose_developer_tools", mode="before")
    @classmethod
    def _split(cls, v):  # noqa: ANN001
        if isinstance(v, str):
            v = v.strip()
            if v.startswith("["):
                return v          # JSON 写法交给 pydantic
            return [x.strip() for x in v.split(",") if x.strip()]
        return v

    @property
    def developer_tools(self) -> list[str]:
        v = self.goose_developer_tools
        return [x for x in v if x] if isinstance(v, list) else []

    def check(self, *, dev: bool) -> None:
        """启动前的检查。``dev`` = 本机开发的开关开着（JWT_ALLOW_INSECURE_DEV_KEY）。"""
        # 不隔离时 goose 和后端在同一台机器（同一个容器）里：谁都能让助手跑命令，读到数据库口令、别人的文件
        if self.developer_tools and (self.goose_runner or "local").strip().lower() != "docker" and not dev:
            raise RuntimeError(
                "GOOSE_DEVELOPER_TOOLS 开了 goose 自带的跑命令、写文件，但 GOOSE_RUNNER 不是 docker：命令会直接跑在后端这台机器上。"
                "请改成 GOOSE_RUNNER=docker（每人一个容器），或者把 GOOSE_DEVELOPER_TOOLS 空着；"
                "确属本机开发请设 JWT_ALLOW_INSECURE_DEV_KEY=true。")
        if self.goose_tool_timeout < 1:
            raise RuntimeError("GOOSE_TOOL_TIMEOUT 要大于 0（秒）。")

    @property
    def skills_path(self) -> Path:
        """系统自带的技能和规矩放哪：SKILLS_DIR，没配就是仓库根的 skills/。"""
        return Path(self.skills_dir).expanduser() if self.skills_dir.strip() else _REPO / "skills"


_REPO = Path(__file__).resolve().parents[3]

goose_settings = GooseSettings()

# 仓库里试验时装的那份（开发机上用）
_SPIKE = Path(__file__).resolve().parents[3] / "spike" / "goose" / "node_modules"


def _native_beside(path: Path) -> Path | None:
    """npm 装的 goose 是个要 node 才能跑的壳，真程序在旁边的 @aaif/goose-binary-*/bin/goose。直接用真的：
    不依赖 node，关的时候也不会只关掉壳。"""
    try:
        real = path.resolve()
    except OSError:
        return None
    for up in real.parents:
        if up.name == "@aaif":
            for d in sorted(up.glob("goose-binary-*")):
                cand = d / "bin" / "goose"
                if cand.is_file():
                    return cand
            return None
    return None


def resolve_goose_bin(configured: str | None = None) -> str | None:
    """找 goose 程序；找不到返回 None。"""
    configured = goose_settings.goose_bin if configured is None else configured
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured).expanduser())
    else:
        found = shutil.which("goose")
        if found:
            candidates.append(Path(found))
        candidates.append(_SPIKE / ".bin" / "goose")
    for c in candidates:
        if not c.exists():
            continue
        if c.is_symlink() or c.suffix in (".mjs", ".js"):
            native = _native_beside(c)
            if native is not None:
                return str(native)
        return str(c)
    return None
