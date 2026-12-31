"""配置：全部从环境变量读（也认 server/.env）。

用法：``from app.core.config import settings``。

部署配置都在这一份里；只有接 goose 的那一组（GOOSE_*、OPENAI_*、STEWARD_MCP_URL、CHAT_*）在
``app/goose/settings.py``（``from app.goose.settings import goose_settings``），变量表见 server/README.md。

新代码请这样取，不要自己读 ``os.environ``（那样 server/.env 里写的就不认了）：
- 存文件的根目录：``settings.files_dir``（Path）
- 是不是总部那一套：``settings.is_headquarters``
- 多久对一次知识库进度：``settings.kb_sync_seconds``
- SearXNG 地址：``settings.searxng_url``（空着按系统设置 assistant.searx_url）
- 流程模拟（DWSIM）的口令：``settings.dwsim_token_value``
- 钉钉：``settings.dingtalk_app_key`` / ``settings.dingtalk_app_secret``
"""
from __future__ import annotations

import ipaddress
import os
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 老系统的开发默认密钥：人人都知道，带着它上线等于令牌可以伪造
DEV_SIGNING_KEY = "dev-only-signing-key-change-in-deployment!"
# 系统管理员的开发默认口令：写在公开的说明里，带着它启动等于谁都能当管理员
DEV_ADMIN_PASSWORD = "Admin@12345"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ── 数据库 ──
    # 正式：postgresql+psycopg://用户:口令@主机:5432/库名（写成 postgresql:// 也认）
    database_url: str = "sqlite+pysqlite:///./data/rtqen.db"
    db_auto_create: bool = True
    db_echo: bool = False

    # ── 登录令牌（JWT）──
    jwt_signing_key: str = DEV_SIGNING_KEY
    # 本机开发的总开关（部署时 compose 写死成 false）。true 才许用上面的默认密钥和系统管理员的默认口令、
    # 才许不隔离就开 goose 自带的跑命令（GOOSE_DEVELOPER_TOOLS），也才有 /docs、/redoc、/openapi.json
    jwt_allow_insecure_dev_key: bool = False
    jwt_issuer: str = "ht-agent"
    jwt_audience: str = "ht-agent"
    jwt_lifetime_minutes: int = 480  # sys_config 里的 auth.jwt_lifetime_minutes 有值就盖过它

    # 口令哈希的迭代数（只管新算的；核对时按库里那条自己记的迭代数）。测试里调小跑得快
    password_iterations: int = 210_000

    # ── 第一次启动时放进库里的东西（和老系统 Seed:* 同名同默认值）──
    seed_admin_username: str = "admin"
    seed_admin_password: str = DEV_ADMIN_PASSWORD
    seed_company_code: str = "HT"
    seed_company_name: str = "上海霍桐实验仪器有限公司"
    seed_company_short_name: str = "上海霍桐"
    # 第一次启动时直接写进 sys_config 的配置，JSON：{"app.drive_only": "off"}
    seed_config: dict[str, str] = {}

    # ── 给 goose 调工具用的身份令牌 ──
    tool_token_key: str = ""  # 空着就从 JWT 密钥派生
    tool_token_minutes: int = 720

    # ── 不许来的网段 ──
    # 从这些网段来的请求一律拒绝，逗号分开。写跑代码的容器、内置浏览器各自那张网的网段：后端要连它们，
    # 所以和它们在同一张网上，但它们没有理由反过来找后端（compose 里已经填好）
    blocked_client_nets: str = ""

    # ── 知识库（RAGFlow）。地址空着就用内存里的假知识库 ──
    ragflow_url: str = ""
    ragflow_api_key: str = ""
    # 重排模型：模型名@实例名@厂家，和 RAGFlow「模型」页上建的对得上（docs/RAGFlow安装.md）。空着 = 不重排
    ragflow_rerank_id: str = "BAAI/bge-reranker-v2-m3@rerank@VLLM"
    # 排名时意思相近占多大比重（0～1），剩下的是字面重合
    ragflow_vector_weight: float = 0.8

    # ── 存文件 ──
    # 原件、头像等存在本机磁盘的哪个目录。空着 = ./data/files（取的时候用 files_dir）。
    # 留空而不是直接写默认值，是因为资料、组织两块在这里空着时还会再看一眼环境变量 FILES_ROOT（测试里临时改它）。
    files_root: str = ""

    # ── 资料 ──
    # 是不是「总部」那一套（老系统 Node:IsHeadquarters）。不是总部的不能往共享库里写。没配 = 不是。
    node_is_headquarters: bool | None = None
    # 后台每隔几秒去知识库问一遍进度；0 = 不跑
    kb_sync_seconds: float = 15.0

    # ── 联网搜索 ──
    # SearXNG 的地址。这里填了就盖过系统设置里的 assistant.searx_url；都没有时工具那块用 http://searxng:8080
    searxng_url: str = ""

    # ── 流程模拟（DWSIM）──
    # 调 DWSIM 服务时带的口令（X-MCP-Token），和那边的 --token 要一致。空着就不带（取的时候用 dwsim_token_value）
    dwsim_token: str = ""

    # ── 钉钉（同步组织架构用）。不进数据库、不进日志 ──
    dingtalk_app_key: str = ""
    dingtalk_app_secret: str = ""

    # 审计写不进去时：false = 只记日志不影响业务（正式）；true = 直接报错（测试里开着，免得悄悄丢）
    audit_strict: bool = False

    @field_validator("database_url")
    @classmethod
    def _pg_driver(cls, v: str) -> str:
        # 只装了 psycopg 3，裸的 postgresql:// 会去找 psycopg2
        if v.startswith("postgresql://"):
            return "postgresql+psycopg://" + v[len("postgresql://"):]
        if v.startswith("postgres://"):
            return "postgresql+psycopg://" + v[len("postgres://"):]
        return v

    @field_validator("node_is_headquarters", mode="before")
    @classmethod
    def _blank_is_unset(cls, v):  # noqa: ANN001
        # NODE_IS_HEADQUARTERS= （空）当没配
        return None if isinstance(v, str) and not v.strip() else v

    @property
    def blocked_nets(self) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        """BLOCKED_CLIENT_NETS 里写的网段。写错了当场抛 ValueError（``check`` 在启动时就会查）。"""
        return [ipaddress.ip_network(x.strip(), strict=False) for x in self.blocked_client_nets.split(",") if x.strip()]

    @property
    def files_dir(self) -> Path:
        """存文件的根目录：FILES_ROOT，没配就是 ./data/files。"""
        return Path(self.files_root.strip() or os.environ.get("FILES_ROOT", "").strip() or "./data/files")

    @property
    def is_headquarters(self) -> bool:
        """是不是总部那一套。"""
        if self.node_is_headquarters is not None:
            return self.node_is_headquarters
        return os.environ.get("NODE_IS_HEADQUARTERS", "").strip().lower() in ("1", "true", "yes", "on")

    @property
    def dwsim_token_value(self) -> str:
        """调流程模拟服务带的口令：DWSIM_TOKEN，没配就是空（不带）。"""
        return self.dwsim_token.strip() or os.environ.get("DWSIM_TOKEN", "").strip()

    def check(self) -> None:
        """启动前的兜底检查（和老系统 Program.cs 一样）：默认密钥不许上线，密钥至少 32 字节。"""
        if self.jwt_signing_key == DEV_SIGNING_KEY and not self.jwt_allow_insecure_dev_key:
            raise RuntimeError(
                "JWT_SIGNING_KEY 仍是开发默认值。部署时必须配置专属密钥；确属本机开发请设 JWT_ALLOW_INSECURE_DEV_KEY=true。"
            )
        if len(self.jwt_signing_key.encode("utf-8")) < 32:
            raise RuntimeError("JWT_SIGNING_KEY 长度不足 32 字节。")
        try:
            _ = self.blocked_nets
        except ValueError as e:
            raise RuntimeError(f"BLOCKED_CLIENT_NETS 写得不对（要是网段，如 172.31.92.0/24，逗号分开）：{e}") from e
        # 空口令的系统管理员谁都能登录；只在第一次建库时用，但那一次就够出事了
        if not self.seed_admin_password.strip():
            raise RuntimeError("SEED_ADMIN_PASSWORD 不能为空。请给系统管理员定一个初始口令。")
        if self.seed_admin_password.strip() == DEV_ADMIN_PASSWORD and not self.jwt_allow_insecure_dev_key:
            raise RuntimeError(
                "SEED_ADMIN_PASSWORD 仍是公开的默认口令。请给系统管理员另定一个初始口令；确属本机开发请设 JWT_ALLOW_INSECURE_DEV_KEY=true。"
            )
        if not self.seed_admin_username.strip():
            raise RuntimeError("SEED_ADMIN_USERNAME 不能为空。")


settings = Settings()
