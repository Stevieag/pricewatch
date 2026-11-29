# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""The address guard every outbound connection goes through.

Two jobs, one rule ("only public internet addresses"):

* ``resolve_public`` looks a host up ONCE and refuses private, loopback, link-local,
  multicast, reserved and unspecified addresses. The pinned connections below then connect
  to exactly those addresses, so a shop's DNS can't answer "public" to the check and
  "127.0.0.1" to the connection (DNS rebinding). Each address is tried in turn, so a broken
  IPv6 route falls back to IPv4.
* ``GuardProxy`` is a tiny HTTP proxy, run for one headless-browser fetch on 127.0.0.1. The
  browser is forced through it for every request - images, scripts, the page's own
  JavaScript requests, WebSockets and local addresses included - so a shop's page can't
  reach Ollama, SearXNG, the router or PriceWatch itself.

``allow_hosts`` ("host:port" strings) exists for tests only and is never read from config.
"""
from __future__ import annotations

import functools
import http.client
import ipaddress
import logging
import selectors
import socket
import socketserver
import threading
import urllib.request
from urllib.parse import urlsplit

sec_log = logging.getLogger("pricewatch.security")
sec_log.addHandler(logging.NullHandler())


class GuardError(OSError):
    """A connection the guard refused. Subclasses OSError so callers' network-error
    handling also covers it."""


def _ip_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                or ip.is_reserved or ip.is_unspecified)


def resolve_public(host: str, port: int, allow_private: bool = False,
                   allow_hosts: tuple = ()) -> list[tuple]:
    """[(family, sockaddr), ...] for `host`, every one checked. Raises GuardError."""
    if not host:
        raise GuardError("No host.")
    host = host.strip("[]")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise GuardError(f"Can't resolve {host}: {e}") from None
    exempt = allow_private or f"{host.lower()}:{port}" in allow_hosts
    out, seen = [], set()
    for family, _type, _proto, _canon, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%")[0])
        if not exempt and not _ip_public(ip):
            sec_log.warning("event=blocked_address host=%s", host)
            raise GuardError(f"Refusing to connect to {host}: it resolves to a private/local address.")
        if sockaddr not in seen:
            seen.add(sockaddr)
            out.append((family, sockaddr))
    if not out:
        raise GuardError(f"Can't resolve {host}.")
    return out


def connect_pinned(addrs: list[tuple], timeout: float | None) -> socket.socket:
    """Connect to the first address that answers (all were checked by resolve_public)."""
    last: OSError | None = None
    for family, sockaddr in addrs:
        s = socket.socket(family, socket.SOCK_STREAM)
        try:
            if timeout is not None:
                s.settimeout(timeout)
            s.connect(sockaddr)
            return s
        except OSError as e:
            last = e
            s.close()
    raise last or GuardError("No address to connect to.")


# ------------------------------------------------------------------ pinned urllib handlers

class PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port=None, *, guard_allow_private=False, guard_allow_hosts=(), **kw):
        super().__init__(host, port, **kw)
        self._guard = (guard_allow_private, tuple(guard_allow_hosts))

    def connect(self):
        addrs = resolve_public(self.host, self.port, *self._guard)
        self.sock = connect_pinned(addrs, self.timeout)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, *, guard_allow_private=False, guard_allow_hosts=(), **kw):
        super().__init__(host, port, **kw)
        self._guard = (guard_allow_private, tuple(guard_allow_hosts))

    def connect(self):
        addrs = resolve_public(self.host, self.port, *self._guard)
        sock = connect_pinned(addrs, self.timeout)
        # SNI and certificate checks still use the name, not the pinned address
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, allow_private=False, allow_hosts=()):
        super().__init__()
        self._kw = {"guard_allow_private": allow_private, "guard_allow_hosts": tuple(allow_hosts)}

    def http_open(self, req):
        return self.do_open(functools.partial(PinnedHTTPConnection, **self._kw), req)


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, context, allow_private=False, allow_hosts=()):
        super().__init__(context=context)
        self._ctx = context
        self._kw = {"guard_allow_private": allow_private, "guard_allow_hosts": tuple(allow_hosts)}

    def https_open(self, req):
        return self.do_open(functools.partial(PinnedHTTPSConnection, **self._kw), req, context=self._ctx)


# ---------------------------------------------------------------------- browser proxy

MAX_HEAD = 64 * 1024
IDLE_SECONDS = 30


class GuardProxy:
    """`with GuardProxy() as proxy:` then point the browser at 127.0.0.1:proxy.port.
    Accepts only 127.0.0.1 clients; every target is checked; always shut down on exit."""

    def __init__(self, allow_private: bool = False, allow_hosts: tuple = ()):
        self.allow_private = allow_private
        self.allow_hosts = tuple(allow_hosts)
        self.refused: list[str] = []
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def __enter__(self) -> "GuardProxy":
        proxy = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                proxy._handle(self.request, self.client_address)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1},
                                        daemon=True, name="pricewatch-guard-proxy")
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)
        self._server = self._thread = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    # -- one client connection
    def _handle(self, client: socket.socket, addr) -> None:
        if addr[0] != "127.0.0.1":
            return
        client.settimeout(IDLE_SECONDS)
        head = b""
        try:
            while b"\r\n\r\n" not in head:
                chunk = client.recv(8192)
                if not chunk:
                    return
                head += chunk
                if len(head) > MAX_HEAD:
                    return self._reply(client, 431, "Request header too large")
        except OSError:
            return
        header, _, rest = head.partition(b"\r\n\r\n")
        lines = header.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            return self._reply(client, 400, "Bad request")
        try:
            if method.upper() == "CONNECT":
                host, _, port = target.rpartition(":")
                upstream = self._open(host, int(port))
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            else:
                p = urlsplit(target)
                if p.scheme != "http" or not p.hostname:
                    return self._reply(client, 400, "Only http:// through this proxy")
                upstream = self._open(p.hostname, p.port or 80)
                path = (p.path or "/") + (f"?{p.query}" if p.query else "")
                kept = [ln for ln in lines[1:] if ln and not ln.lower().startswith(("proxy-", "connection:"))]
                upstream.sendall(f"{method} {path} {version}\r\n".encode("latin-1")
                                 + "\r\n".join(kept + ["Connection: close"]).encode("latin-1")
                                 + b"\r\n\r\n" + rest)
        except GuardError:
            self.refused.append(target)
            return self._reply(client, 403, "Blocked by PriceWatch: private or local address")
        except (OSError, ValueError):
            return self._reply(client, 502, "Couldn't connect")
        self._pipe(client, upstream)

    def _open(self, host: str, port: int) -> socket.socket:
        addrs = resolve_public(host, port, self.allow_private, self.allow_hosts)
        return connect_pinned(addrs, IDLE_SECONDS)

    @staticmethod
    def _reply(client: socket.socket, status: int, text: str) -> None:
        body = text.encode()
        try:
            client.sendall(f"HTTP/1.1 {status} {text}\r\nContent-Type: text/plain\r\n"
                           f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        except OSError:
            pass

    @staticmethod
    def _pipe(a: socket.socket, b: socket.socket) -> None:
        sel = selectors.DefaultSelector()
        try:
            sel.register(a, selectors.EVENT_READ, b)
            sel.register(b, selectors.EVENT_READ, a)
            while True:
                events = sel.select(timeout=IDLE_SECONDS)
                if not events:
                    return
                for key, _ in events:
                    try:
                        data = key.fileobj.recv(65536)
                    except OSError:
                        return
                    if not data:
                        return
                    key.data.sendall(data)
        except OSError:
            return
        finally:
            sel.close()
            b.close()
