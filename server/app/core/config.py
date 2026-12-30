"""配置：全部从环境变量读（也认 server/.env）。

用法：``from app.core.config import settings``。
"""
from __future__ import annotations

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 老系统的开发默认密钥：人人都知道，带着它上线等于令牌可以伪造
DEV_SIGNING_KEY = "dev-only-signing-key-change-in-deployment!"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ── 数据库 ──
    # 正式：postgresql+psycopg://用户:口令@主机:5432/库名（写成 postgresql:// 也认）
    database_url: str = "sqlite+pysqlite:///./data/rtqen.db"
    db_auto_create: bool = True
    db_echo: bool = False

    # ── 登录令牌（JWT）──
    jwt_signing_key: str = DEV_SIGNING_KEY
    jwt_allow_insecure_dev_key: bool = False
    jwt_issuer: str = "ht-agent"
    jwt_audience: str = "ht-agent"
    jwt_lifetime_minutes: int = 480  # sys_config 里的 auth.jwt_lifetime_minutes 有值就盖过它

    # 口令哈希的迭代数（只管新算的；核对时按库里那条自己记的迭代数）。测试里调小跑得快
    password_iterations: int = 210_000

    # ── 第一次启动时放进库里的东西（和老系统 Seed:* 同名同默认值）──
    seed_admin_username: str = "admin"
    seed_admin_password: str = "Admin@12345"
    seed_company_code: str = "HT"
    seed_company_name: str = "上海霍桐实验仪器有限公司"
    seed_company_short_name: str = "上海霍桐"
    # 第一次启动时直接写进 sys_config 的配置，JSON：{"app.drive_only": "off"}
    seed_config: dict[str, str] = {}

    # ── 给 goose 调工具用的身份令牌 ──
    tool_token_key: str = ""  # 空着就从 JWT 密钥派生
    tool_token_minutes: int = 720

    # ── 知识库（RAGFlow）。地址空着就用内存里的假知识库 ──
    ragflow_url: str = ""
    ragflow_api_key: str = ""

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

    def check(self) -> None:
        """启动前的兜底检查（和老系统 Program.cs 一样）：默认密钥不许上线，密钥至少 32 字节。"""
        if self.jwt_signing_key == DEV_SIGNING_KEY and not self.jwt_allow_insecure_dev_key:
            raise RuntimeError(
                "JWT_SIGNING_KEY 仍是开发默认值。部署时必须配置专属密钥；确属本机开发请设 JWT_ALLOW_INSECURE_DEV_KEY=true。"
            )
        if len(self.jwt_signing_key.encode("utf-8")) < 32:
            raise RuntimeError("JWT_SIGNING_KEY 长度不足 32 字节。")


settings = Settings()
