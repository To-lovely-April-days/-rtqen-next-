"""内置浏览器出门的那道门（deploy/browser/egress.py）：每个连接都在这里查域名、核地址。

真的 Chromium 经它跳转到内网、连内网的 WebSocket 都连不通，是在本机另外试过的（见 deploy/README.md 的「没验过的」）；
这里用一个小的 SOCKS5 客户端测规矩本身。
"""
from __future__ import annotations

import importlib.util
import socket
import struct
import threading
from pathlib import Path

import pytest

BROWSER = Path(__file__).resolve().parents[1] / "browser"
_spec = importlib.util.spec_from_file_location("rtqen_browser_egress", BROWSER / "egress.py")
egress = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(egress)


@pytest.mark.parametrize("ip, ok", [
    ("8.8.8.8", True), ("2001:4860:4860::8888", True), ("127.0.0.1", False), ("10.0.0.5", False), ("172.31.90.2", False),
    ("192.168.1.1", False), ("169.254.169.254", False), ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False),
    ("::1", False), ("fd00::1", False), ("fe80::1%eth0", False), ("::ffff:10.0.0.5", False), ("64:ff9b::a00:5", False),
    ("2002:a00:5::1", False), ("nonsense", False),
])
def test_只有公网地址算公网(ip, ok):
    assert egress.is_public(ip) is ok


def test_查出来有一个内网地址就整个不让连():
    names = {"ok.example": ["93.184.216.34"], "mixed.example": ["93.184.216.34", "10.0.0.5"], "server": ["172.31.90.2"]}

    def addresses(host, allow=()):
        return egress.addresses_for(host, 80, allow, lambda h, p: names.get(h, []))

    assert addresses("ok.example") == ["93.184.216.34"]
    assert addresses("mixed.example") == [] and addresses("server") == [] and addresses("no-such") == []
    assert addresses("server", ["server"]) == ["172.31.90.2"]            # 管理员放进白名单的


@pytest.fixture()
def inside():
    """一个「内网服务」：记下有没有人连上来，回一句话。"""
    srv = socket.create_server(("127.0.0.1", 0))
    hits: list[bytes] = []

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with conn:
                hits.append(conn.recv(100))
                conn.sendall(b"INTERNAL SECRET")

    threading.Thread(target=loop, daemon=True).start()
    yield srv.getsockname()[1], hits
    srv.close()


def ask(gate, host: str, port: int, command: int = 1) -> tuple[int, bytes]:
    """连一下，返回（回的代码, 对面说的话）。"""
    with socket.create_connection(("127.0.0.1", gate.port), timeout=5) as s:
        s.sendall(b"\x05\x01\x00")
        assert s.recv(2) == b"\x05\x00"
        name = host.encode()
        s.sendall(bytes([5, command, 0, 3, len(name)]) + name + struct.pack("!H", port))
        reply = s.recv(10)
        if reply[1] != 0:
            return reply[1], b""
        s.sendall(b"hello")
        out = b""
        while part := s.recv(100):
            out += part
        return 0, out


def test_内网连不上_白名单里的连得上_一个对话的白名单不管别的对话(inside):
    port, hits = inside
    local = lambda h, p: ["127.0.0.1"]                                    # noqa: E731 都指到本机
    mine, other = egress.Gate(["erp.example"], resolver=local), egress.Gate([], resolver=local)
    try:
        assert ask(mine, "evil.example", port) == (2, b"") and ask(other, "erp.example", port) == (2, b"")
        assert hits == [] and other.refused == ["erp.example"]
        assert ask(mine, "erp.example", port) == (0, b"INTERNAL SECRET") and hits == [b"hello"]
        mine.allow = []                                                   # 管理员拿掉了：马上不让连
        assert ask(mine, "erp.example", port)[0] == 2
        assert ask(mine, "erp.example", port, command=3)[0] == 7          # 不转 UDP
    finally:
        mine.close()
        other.close()


def test_连的就是核过的那个地址_域名只查一次(inside, monkeypatch):
    port, hits = inside
    answers = iter([["93.184.216.34"], ["127.0.0.1"]])                    # 第二次再查就变成内网
    dialed = []

    def dial(address, timeout=None):
        dialed.append(address)
        raise OSError("不真的连外网")

    gate = egress.Gate([], resolver=lambda h, p: next(answers))
    real = socket.create_connection
    monkeypatch.setattr(egress.socket, "create_connection",
                        lambda a, timeout=None, **k: real(a, timeout) if a[1] == gate.port else dial(a, timeout))
    try:
        assert ask(gate, "rebind.example", port)[0] == 5
        assert dialed == [("93.184.216.34", port)] and hits == []
    finally:
        gate.close()


def test_浏览器一定从这道门出去():
    text = (BROWSER / "server.py").read_text(encoding="utf-8")
    assert 'NO_BYPASS = "<-loopback>"' in text                             # 本机地址也不许绕过
    assert text.count('"bypass": NO_BYPASS') == 2                          # 启动时、每个对话各一处
    assert "disable_non_proxied_udp" in text and "--disable-quic" in text
    assert "server.py egress.py" in (BROWSER / "Dockerfile").read_text(encoding="utf-8")
