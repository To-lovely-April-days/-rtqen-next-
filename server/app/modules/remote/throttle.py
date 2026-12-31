"""「登录换钥匙」这个入口自己的总闸：所有账号加起来 1 分钟内错 60 次，整个入口停 1 分钟。

这个入口拿到客户端的人都碰得到。按账号、按来访地址的限制在 ``accounts.service.login`` 里（和平时的登录算在一起，
在哪边试都一样），这里只管总数。
"""
from __future__ import annotations

from app.modules.accounts.throttle import LoginThrottle

__all__ = ["LoginThrottle", "throttle"]

throttle = LoginThrottle(max_fails=10 ** 9)      # 单个账号的不在这里数
