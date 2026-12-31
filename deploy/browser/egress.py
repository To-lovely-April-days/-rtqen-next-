"""内置浏览器出门的唯一一道门：一个只在本容器里听的 SOCKS5 转发，Chromium 的每一个连接都从这里走。

为什么不只在页面请求上拦：Playwright 的 route 只看得到一串跳转里的第一个网址，也看不到 WebSocket；而且那时候查一次域名、
Chromium 连的时候又查一次，两次可以查出不同的地址。这里是连接那一刻：域名由这里查（Chromium 自己不查）、
查出来的地址全是公网的才放行、连的就是刚查过的那个地址。跳转、WebSocket、页面里的图片和脚本，都是一个个连接，一个也绕不过去。

每个对话的浏览器环境一个 ``Gate``（各自一个端口），带着这个对话的白名单（管理员在后台填的 browser.allow_hosts）。
"""
import ipaddress
import socket
import struct
import threading

CONNECT_TIMEOUT = 15
LINGER = 10                         # 网站那头关了以后，最多再等浏览器这么久
MAX_CONNECTIONS = 256               # 每个对话最多同时多少个连接

# 能把内网地址裹在里面的 IPv6 写法：看着是公网地址，出去以后又变回里面那个
_WRAPPERS = tuple(ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "::/96"))


def is_public(ip):
    """是不是真正的公网地址。本机、内网、链路本地、运营商 NAT、测试网段、组播、保留地址都不算；认不出的也不算。"""
    try:
        addr = ipaddress.ip_address(str(ip).split("%")[0])
    except ValueError:
        return False
    if addr.version == 6:
        if addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        elif any(addr in net for net in _WRAPPERS):
            return False
    return addr.is_global and not (addr.is_multicast or addr.is_reserved or addr.is_unspecified or addr.is_loopback
                                   or addr.is_link_local or addr.is_private)


def host_allowed(host, allow):
    host = (host or "").lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in allow)


def resolve(host, port=None):
    """域名（或直接写的地址）→ 地址列表。查不到返回空的。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    out = []
    for info in infos:
        ip = info[4][0].split("%")[0]
        if ip not in out:
            out.append(ip)
    return out


def addresses_for(host, port, allow, resolver=resolve):
    """这个主机能连的地址。空列表 = 不让连（查不到、或者查出来有一个不是公网的）。白名单里的主机查出什么连什么。"""
    ips = resolver(host, port)
    if host_allowed(host, allow) or all(is_public(ip) for ip in ips):
        return ips
    return []


def _read(conn, n):
    buf = b""
    while len(buf) < n:
        part = conn.recv(n - len(buf))
        if not part:
            raise ConnectionError("断了")
        buf += part
    return buf


class Gate:
    """一个 SOCKS5 转发（RFC 1928，只做 CONNECT、不要口令），只听 127.0.0.1。``allow`` 随时可以换。"""

    def __init__(self, allow=(), resolver=resolve):
        self.allow = list(allow)
        self.resolver = resolver
        self.refused = []                   # 最近拦下的几个主机（查问题用）
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._closed = False
        self._srv = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self):
        return f"socks5://127.0.0.1:{self.port}"

    def close(self):
        self._closed = True
        try:
            self._srv.shutdown(socket.SHUT_RDWR)      # 光 close 叫不醒正在等连接的那条线程
        except OSError:
            pass
        self._srv.close()

    def _accept(self):
        while not self._closed:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            if not self._slots.acquire(blocking=False):
                conn.close()
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            with conn:
                conn.settimeout(CONNECT_TIMEOUT)
                far = self._handshake(conn)
                if far is not None:
                    with far:
                        self._relay(conn, far)
        except (OSError, struct.error, UnicodeError):
            pass
        finally:
            self._slots.release()

    def _handshake(self, conn):
        version, n = _read(conn, 2)
        methods = _read(conn, n)
        if version != 5 or 0 not in methods:
            conn.sendall(b"\x05\xff")
            return None
        conn.sendall(b"\x05\x00")
        version, command, _, kind = _read(conn, 4)
        if kind == 1:
            host = socket.inet_ntop(socket.AF_INET, _read(conn, 4))
        elif kind == 4:
            host = socket.inet_ntop(socket.AF_INET6, _read(conn, 16))
        elif kind == 3:
            host = _read(conn, _read(conn, 1)[0]).decode("ascii")
        else:
            return self._reply(conn, 8)
        port = struct.unpack("!H", _read(conn, 2))[0]
        if version != 5 or command != 1:              # 只做「连出去」；不给听端口，也不转 UDP
            return self._reply(conn, 7)
        ips = addresses_for(host, port, self.allow, self.resolver)
        if not ips:
            self.refused = [*self.refused[-19:], host]
            return self._reply(conn, 2)               # 2 = 规矩不许
        for ip in ips:
            try:
                far = socket.create_connection((ip, port), timeout=CONNECT_TIMEOUT)      # 连的就是刚核过的地址，不再查域名
            except OSError:
                continue
            self._reply(conn, 0)
            return far
        return self._reply(conn, 5)

    @staticmethod
    def _reply(conn, code):
        conn.sendall(bytes([5, code, 0, 1]) + b"\x00" * 6)

    def _relay(self, near, far):
        """两头来回传，一个方向一条线程（放在一条里，两头同时猛发时会互相等住）。"""
        for s in (near, far):
            s.settimeout(None)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)      # 对方悄悄没了也发现得了
        up = threading.Thread(target=self._pump, args=(near, far, socket.SHUT_RDWR), daemon=True)
        up.start()
        self._pump(far, near, socket.SHUT_WR)          # 网站说完了：剩下的让浏览器读完，它自己会关
        up.join(LINGER)
        for s in (near, far):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        up.join()

    @staticmethod
    def _pump(source, target, when_done):
        try:
            while data := source.recv(65536):
                target.sendall(data)
        except OSError:
            pass
        try:
            target.shutdown(when_done)
        except OSError:
            pass
