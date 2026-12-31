"""查论文、专利的入口（别的块按这个名字引；干活的在 ``lookups.py``）。

    from app.tools import literature
    literature.papers("nylon 66 polycondensation", 10, mailto)      -> [LitItem]
    literature.patents("hydrogenation reactor", 6, key, secret)      -> [LitItem]
    literature.check_patent_key(key, secret)                         -> 这对密钥能不能换到令牌（设置页「已连通」用）
"""
from __future__ import annotations

from app.tools.lookups import LitItem, LookupFailed, forget_epo_token, papers, patents
from app.tools.lookups import _epo_token as _token


def check_patent_key(key: str, secret: str) -> bool:
    """欧洲专利局的这对密钥能不能换到令牌。"""
    forget_epo_token()
    try:
        _token(key, secret)
        return True
    except LookupFailed:
        return False


__all__ = ["LitItem", "LookupFailed", "check_patent_key", "papers", "patents"]
