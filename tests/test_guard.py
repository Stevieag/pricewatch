# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""The address guard: one lookup per connection, pinned connects, and the browser proxy that
keeps a shop page's own JavaScript away from this computer and the home network."""
from __future__ import annotations

import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from pricewatch import guard
from pricewatch.fetcher import FetchError, browser_get, find_browser, safe_get
from pricewatch.guard import GuardError, GuardProxy, connect_pinned, resolve_public

PUBLIC = "93.184.216.34"


def _info(ip, port=80):
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sa = (ip, port, 0, 0) if fam == socket.AF_INET6 else (ip, port)
    return [(fam, socket.SOCK_STREAM, 6, "", sa)]


class Server:
    """A local HTTP server that records every request path."""

    def __init__(self, body=b"<html><head><title>ok</title></head><body>hello world</body></html>"):
        hits = self.hits = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                out = body if callable(body) is False else body(self)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_POST = do_GET

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class ResolveTest(unittest.TestCase):
    def test_refuses_private_and_local(self):
        for ip in ("127.0.0.1", "10.1.2.3", "192.168.1.1", "169.254.169.254", "::1", "::ffff:127.0.0.1", "0.0.0.0"):
            with mock.patch.object(guard.socket, "getaddrinfo", return_value=_info(ip)):
                with self.assertRaises(GuardError, msg=ip):
                    resolve_public("shop.example", 80)

    def test_allows_public_and_test_exemptions(self):
        with mock.patch.object(guard.socket, "getaddrinfo", return_value=_info(PUBLIC)):
            self.assertEqual(resolve_public("shop.example", 80)[0][1][0], PUBLIC)
        self.assertTrue(resolve_public("127.0.0.1", 80, allow_private=True))
        self.assertTrue(resolve_public("127.0.0.1", 81, allow_hosts=("127.0.0.1:81",)))
        with self.assertRaises(GuardError):   # exemption is per host AND port
            resolve_public("127.0.0.1", 82, allow_hosts=("127.0.0.1:81",))

    def test_rebinding_cannot_switch_the_address(self):
        """The check says public, a second lookup would say 127.0.0.1: the connection must
        either use the checked address or refuse - never reach the local one."""
        answers = iter([_info(PUBLIC), _info("127.0.0.1")])
        with mock.patch.object(guard.socket, "getaddrinfo", side_effect=lambda *a, **k: next(answers)):
            with self.assertRaises(FetchError) as cm:
                safe_get("http://rebind.example/p", user_agent="t", timeout=2)
        self.assertIn("private", str(cm.exception))

    def test_one_lookup_per_connection_and_pinned_target(self):
        conn = guard.PinnedHTTPConnection("shop.example", 80)
        with mock.patch.object(guard.socket, "getaddrinfo", return_value=_info(PUBLIC)) as gai, \
                mock.patch.object(guard, "connect_pinned", return_value=mock.Mock()) as cp:
            conn.connect()
        self.assertEqual(gai.call_count, 1)
        self.assertEqual(cp.call_args[0][0][0][1][0], PUBLIC)

    def test_falls_back_to_the_next_address(self):
        live = Server()
        try:
            dead = socket.socket()
            dead.bind(("127.0.0.1", 0))
            dead_port = dead.getsockname()[1]
            dead.close()   # nothing listens there now
            s = connect_pinned([(socket.AF_INET, ("127.0.0.1", dead_port)),
                                (socket.AF_INET, ("127.0.0.1", live.port))], 2)
            self.assertEqual(s.getpeername()[1], live.port)
            s.close()
        finally:
            live.close()


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.local = Server()
        self.addCleanup(self.local.close)

    def _raw(self, port, data: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            c.sendall(data)
            out = b""
            while True:
                chunk = c.recv(65536)
                if not chunk:
                    return out
                out += chunk

    def test_refuses_local_targets(self):
        with GuardProxy() as p:
            r1 = self._raw(p.port, f"CONNECT 127.0.0.1:{self.local.port} HTTP/1.1\r\n\r\n".encode())
            r2 = self._raw(p.port, f"GET http://127.0.0.1:{self.local.port}/x HTTP/1.1\r\nHost: a\r\n\r\n".encode())
            r3 = self._raw(p.port, b"GET http://localhost:11434/api/tags HTTP/1.1\r\nHost: a\r\n\r\n")
        for r in (r1, r2, r3):
            self.assertTrue(r.startswith(b"HTTP/1.1 403"), r[:60])
        self.assertEqual(self.local.hits, [])
        self.assertEqual(len(p.refused), 3)

    def test_forwards_allowed_targets_and_strips_proxy_headers(self):
        allow = (f"127.0.0.1:{self.local.port}",)
        with GuardProxy(allow_hosts=allow) as p:
            r = self._raw(p.port, (f"GET http://127.0.0.1:{self.local.port}/page?a=1 HTTP/1.1\r\n"
                                   f"Host: 127.0.0.1\r\nProxy-Authorization: x\r\n\r\n").encode())
            t = self._raw(p.port, b"GET ftp://example.com/ HTTP/1.1\r\n\r\n")
        self.assertIn(b"hello world", r)
        self.assertEqual(self.local.hits, ["/page?a=1"])
        self.assertTrue(t.startswith(b"HTTP/1.1 400"))

    def test_connect_tunnel_when_allowed(self):
        with GuardProxy(allow_hosts=(f"127.0.0.1:{self.local.port}",)) as p:
            with socket.create_connection(("127.0.0.1", p.port), timeout=5) as c:
                c.sendall(f"CONNECT 127.0.0.1:{self.local.port} HTTP/1.1\r\n\r\n".encode())
                self.assertTrue(c.recv(100).startswith(b"HTTP/1.1 200"))
                c.sendall(b"GET /tunnel HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                got = b""
                while b"hello world" not in got:
                    chunk = c.recv(65536)
                    if not chunk:
                        break
                    got += chunk
        self.assertIn(b"hello world", got)

    def test_shuts_down_after_use(self):
        with GuardProxy() as p:
            port = p.port
        time.sleep(0.2)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1).close()


class _LocalServicePage(unittest.TestCase):
    """A shop page whose script calls a local 'Ollama': the call must never arrive."""

    def setUp(self):
        self.ollama = Server(b'{"models":[]}')
        self.addCleanup(self.ollama.close)
        o = self.ollama.port
        page = (f"<html><head><title>Acme Gazebo</title></head><body><p>Price £579.00</p>"
                f"<img src='http://127.0.0.1:{o}/img.png'>"
                f"<script>fetch('http://127.0.0.1:{o}/api/delete',{{method:'POST',mode:'no-cors',body:'x'}});"
                f"fetch('http://localhost:{o}/api/pull',{{mode:'no-cors'}});</script>"
                + "<p>" + "padding " * 40 + "</p></body></html>").encode()
        self.shop = Server(page)
        self.addCleanup(self.shop.close)


@unittest.skipUnless(find_browser() and "firefox" not in (find_browser() or ""), "needs Chrome/Edge/Brave/Chromium")
class BrowserCantReachLocalServicesTest(_LocalServicePage):
    def test_blocked_through_the_proxy(self):
        res = browser_get(f"http://127.0.0.1:{self.shop.port}/product", browser=find_browser(),
                          user_agent="Mozilla/5.0", timeout=40,
                          allow_hosts=(f"127.0.0.1:{self.shop.port}",))
        self.assertIn("579", res.text)
        time.sleep(0.5)
        self.assertEqual(self.ollama.hits, [], "the shop page reached a local service")

    def test_control_the_script_does_run(self):
        """Positive control: with local addresses allowed, the same page does reach it - so the
        test above fails if the browser stops going through the guard."""
        browser_get(f"http://127.0.0.1:{self.shop.port}/product", browser=find_browser(),
                    user_agent="Mozilla/5.0", timeout=40, allow_private=True)
        time.sleep(0.5)
        self.assertTrue(self.ollama.hits)


def _firefox() -> str | None:
    import os
    import shutil

    from pricewatch.fetcher import FIREFOX_CANDIDATES
    for c in FIREFOX_CANDIDATES:
        c = os.path.expanduser(c)
        path = c if os.path.isabs(c) and os.path.isfile(c) else shutil.which(c)
        if path:
            return path
    return None


@unittest.skipUnless(_firefox(), "needs Firefox (runs in the macOS CI job)")
class FirefoxCantReachLocalServicesTest(_LocalServicePage):
    """The same check through Firefox (Marionette) and its proxy settings."""

    def _get(self, **kw):
        return browser_get(f"http://127.0.0.1:{self.shop.port}/product", browser=_firefox(),
                           user_agent="Mozilla/5.0", timeout=90, **kw)

    def test_blocked_through_the_proxy(self):
        res = self._get(allow_hosts=(f"127.0.0.1:{self.shop.port}",))
        self.assertIn("579", res.text)
        time.sleep(0.5)
        self.assertEqual(self.ollama.hits, [], "the shop page reached a local service")

    def test_control_the_script_does_run(self):
        self._get(allow_private=True)
        time.sleep(0.5)
        self.assertTrue(self.ollama.hits)


if __name__ == "__main__":
    unittest.main()
