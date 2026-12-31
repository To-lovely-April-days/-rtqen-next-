"""``public(fn)``：出外网的请求接到一个函数上，不真的解析域名、不真的连。``inner(fn)``：内网那几个服务。"""
import httpx
import pytest

from app.modules.webpanel import fetch
from app.tools import outbound, services


@pytest.fixture()
def public():
    def use(handler, resolver=lambda host, port: ["93.184.216.34"]):
        outbound.set_fetcher(outbound.WebFetcher(transport=httpx.MockTransport(handler), resolver=resolver))
    yield use
    outbound.set_fetcher(None)
    fetch.icons.clear()


@pytest.fixture()
def inner():
    def use(handler):
        services.http_transport = httpx.MockTransport(handler)
    yield use
    services.http_transport = None
