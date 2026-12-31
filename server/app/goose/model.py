"""goose 用哪个模型：系统设置页「对话模型」填过的，盖过部署配置（环境变量）里的。

每一项各看各的：``model.chat.url`` / ``name`` / ``api_key`` 在系统设置里 **真的填过** 就用填的，没填过用环境变量
OPENAI_HOST / GOOSE_MODEL / OPENAI_API_KEY（登记的默认值不算填过，那是给页面显示的）。工具自己问模型、判断采购线索、
思考档位和规矩里的模型名，也都从 ``current_model`` 取，和聊天用的总是同一个。

``model.chat.max_tokens`` **不传给 goose**：老系统里它只管直接问一句的那种调用（HttpModelClients.cs），助手的回答不看它
（看思考档位的，默认不另设上限）。拿它去限 goose，长回答和做 PPT、写代码的工具参数会被截断。

``model.chat.provider`` 只是页面上选的是哪张卡：老系统里除了「内置演示」（stub）都是按 OpenAI 兼容接口接的。
goose 没有内置演示的回答，选了 stub 就当没在页面上选过模型：用环境变量那一组。

什么时候生效：每次要用这个人的 goose 之前比一下（``runner.ensure``），和它起来时用的不一样、又没有正在答的，就关掉重起。
正在答的那一份不动，答完以后下一问再换。goose 把模型名记在每个会话里，老对话重开以后要再设一遍
（``chat/turns.py`` 的 ``use_model``）。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.goose.settings import goose_settings

log = logging.getLogger("rtqen.goose.model")

KEY_PROVIDER = "model.chat.provider"
KEY_URL = "model.chat.url"
KEY_NAME = "model.chat.name"
KEY_API_KEY = "model.chat.api_key"

NOT_CONFIGURED = "还没有配置公司模型的地址（OPENAI_HOST，或者系统设置里的对话模型）。"


@dataclass(frozen=True)
class ModelConfig:
    provider: str                                  # goose 的 provider
    base_url: str                                  # OpenAI 兼容接口的地址，带 /v1；没配是空串
    name: str
    api_key: str = field(default="", repr=False)   # 不进日志

    @property
    def ready(self) -> bool:
        return bool(self.base_url) or self.provider != "openai"

    def name_env(self) -> dict[str, str]:
        """哪种接口、模型名：两种跑法都直接给 goose。"""
        env = {"GOOSE_PROVIDER": self.provider}
        if self.name:
            env["GOOSE_MODEL"] = self.name
        return env

    def endpoint_env(self) -> dict[str, str]:
        """真的地址和密钥。每人一个容器时不能给容器（见 docker_runner.py）。"""
        env: dict[str, str] = {}
        if self.base_url.endswith("/v1"):
            env["OPENAI_HOST"] = self.base_url[:-len("/v1")]      # goose 自己会接上 /v1/chat/completions
        elif self.base_url:
            u = urlsplit(self.base_url)
            env["OPENAI_HOST"] = f"{u.scheme}://{u.netloc}"
            env["OPENAI_BASE_PATH"] = f"{u.path.strip('/')}/chat/completions".lstrip("/")
        if self.api_key:
            env["OPENAI_API_KEY"] = self.api_key
        return env


def env_model() -> ModelConfig:
    """部署配置（环境变量）里的那一组。"""
    s = goose_settings
    host = (s.openai_host or "").strip().rstrip("/")
    if host and not host.endswith("/v1"):
        host += "/v1"
    return ModelConfig(provider=(s.goose_provider or "openai").strip(), base_url=host,
                       name=(s.goose_model or "").strip(), api_key=(s.openai_api_key or "").strip())


def current_model(db: Session) -> ModelConfig:
    """现在该用的：系统设置里填过的，没填的用环境变量。"""
    from app.modules.accounts.models import SysConfig

    def stored(key: str) -> str:
        row = db.get(SysConfig, key)
        return "" if row is None or row.value is None else str(row.value).strip()

    base = env_model()
    if stored(KEY_PROVIDER) == "stub":
        return base
    url = stored(KEY_URL).rstrip("/")
    return ModelConfig(provider="openai" if url else base.provider, base_url=url or base.base_url,
                       name=stored(KEY_NAME) or base.name, api_key=stored(KEY_API_KEY) or base.api_key)


def _read() -> ModelConfig:
    from app.core.db import session_scope

    with session_scope() as db:
        return current_model(db)


async def read_model() -> ModelConfig | None:
    """给 goose 的管理用：去库里看一眼。一时读不到返回 None（已经起着的不动，要新起的用环境变量那一组）。"""
    try:
        return await asyncio.to_thread(_read)
    except Exception as e:  # noqa: BLE001
        log.warning("读不到系统设置里的对话模型：%s", type(e).__name__)
        return None
