"""组织这块没有要放进库里的初始数据。借「每次启动都跑一遍」这个时机，把两样接线补上（反复跑没关系）：
登录时认「自己注册的」、老系统的默认运行参数。引入 router.py 时也接过一次；这里再接是防别处把它摘掉了。"""
from __future__ import annotations

from sqlalchemy.orm import Session

ORDER = 50


def wire() -> None:
    from app.modules.accounts import service as accounts
    from app.modules.org import config_keys, signup_service

    accounts.register_signup_lookup(signup_service.state_for_login)
    config_keys.install_defaults()


def seed(db: Session) -> None:  # noqa: ARG001
    wire()
