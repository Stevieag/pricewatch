# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""Sign-in sessions: a random id per sign-in (stored only as a hash), Log out, signed-in
devices, a changed token signing everyone out, the wrong-token limit and request-size checks."""
from __future__ import annotations

import http.client
import re
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlencode

from pricewatch.agent import PriceAgent
from pricewatch.config import Secret, load_settings
from pricewatch.db import DB
from pricewatch.web import device_label, serve
try:
    from tests.support import tmpdir
except ImportError:   # run as `discover -s tests`
    from support import tmpdir

TOKEN = "S" * 32  # gitleaks:allow (test value)
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1"


class Sessions(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_settings({"PW_PORT": "0", "PW_DATA_DIR": self.tmp.name, "PW_ACCESS_TOKEN": TOKEN})
        self.db = DB(self.s.db_path)
        self.httpd = serve(self.s, self.db, PriceAgent(self.s, self.db))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.app = self.httpd.app
        self.port = self.httpd.server_address[1]

    def req(self, method, path, form=None, cookie=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": "127.0.0.1", **(headers or {})}
        if cookie:
            h["Cookie"] = cookie
        body = None
        if form is not None:
            body = urlencode({"csrf": self.app.csrf_token(), **form})
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        out = (r.status, r.read().decode(), dict(r.getheaders()))
        c.close()
        return out

    def login(self, token=TOKEN, ua=IPHONE, proto=None):
        h = {"User-Agent": ua}
        if proto:
            h["X-Forwarded-Proto"] = proto
        return self.req("POST", "/login", {"token": token}, headers=h)

    @staticmethod
    def cookie_of(headers) -> str:
        return re.match(r"(pw_auth=[^;]*)", headers["Set-Cookie"]).group(1)

    def test_each_sign_in_gets_its_own_random_session(self):
        s1, _, h1 = self.login()
        s2, _, h2 = self.login()
        self.assertEqual((s1, s2), (303, 303))
        c1, c2 = self.cookie_of(h1), self.cookie_of(h2)
        self.assertNotEqual(c1, c2)
        self.assertNotIn(TOKEN, c1)
        with self.db.tx() as c:   # only hashes are stored
            stored = [r[0] for r in c.execute("SELECT id_hash FROM sessions")]
        self.assertNotIn(c1.split("=", 1)[1], stored)
        self.assertEqual(self.req("GET", "/", cookie=c1)[0], 200)

    def test_cookie_flags(self):
        _, _, h = self.login()
        self.assertIn("HttpOnly", h["Set-Cookie"])
        self.assertIn("SameSite=Strict", h["Set-Cookie"])
        self.assertNotIn("Secure", h["Set-Cookie"])
        _, _, h = self.login(proto="https")   # e.g. through `tailscale serve`
        self.assertIn("; Secure", h["Set-Cookie"])

    def test_log_out_ends_only_that_session(self):
        a = self.cookie_of(self.login()[2])
        b = self.cookie_of(self.login()[2])
        self.assertEqual(self.req("POST", "/logout", {}, cookie=a)[0], 303)
        self.assertEqual(self.req("GET", "/", cookie=a)[0], 303)   # back to sign-in
        self.assertEqual(self.req("GET", "/", cookie=b)[0], 200)

    def test_devices_listed_and_signed_out_all(self):
        a = self.cookie_of(self.login()[2])
        self.cookie_of(self.login(ua="Mozilla/5.0 (Macintosh) Firefox/140.0")[2])
        page = self.req("GET", "/share", cookie=a)[1]
        self.assertIn("iPhone · Safari <b>(this device)</b>", page)
        self.assertIn("Mac · Firefox", page)
        self.req("POST", "/sessions/end-all", {}, cookie=a)
        self.assertEqual(self.req("GET", "/", cookie=a)[0], 303)

    def test_changed_token_signs_everyone_out(self):
        a = self.cookie_of(self.login()[2])
        self.app.s.access_token = Secret("N" * 32)
        self.assertEqual(self.req("GET", "/", cookie=a)[0], 303)

    def test_expired_session_refused(self):
        a = self.cookie_of(self.login()[2])
        with mock.patch("pricewatch.db.now", return_value=int(time.time()) + self.app.SESSION_TTL + 5):
            self.assertEqual(self.req("GET", "/", cookie=a)[0], 303)

    def test_wrong_token_limit_says_when_to_try_again(self):
        with mock.patch("pricewatch.web.time.sleep"):
            for _ in range(5):
                self.assertEqual(self.login(token="wrong" * 6)[0], 401)
            status, body, _ = self.login()   # even the right token waits while locked
        self.assertEqual(status, 429)
        self.assertIn("You can try again in 5 minutes", body)

    def test_bad_content_length_rejected(self):
        for value in ("-1", "abc", str(10 ** 9)):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.putrequest("POST", "/login")
            c.putheader("Host", "127.0.0.1")
            c.putheader("Content-Length", value)
            c.endheaders()
            self.assertEqual(c.getresponse().status, 400, value)
            c.close()

    def test_security_txt(self):
        status, body, _ = self.req("GET", "/.well-known/security.txt")
        self.assertEqual(status, 200)
        self.assertIn("Contact:", body)
        self.assertIn("Expires:", body)

    def test_server_start_skips_the_reverse_dns_lookup(self):
        from unittest import mock as m
        from pricewatch.web import Server
        with m.patch("socket.getfqdn", side_effect=AssertionError("slow reverse lookup")):
            srv = Server(("127.0.0.1", 0), lambda *a: None)
        self.assertEqual(srv.server_name, "127.0.0.1")
        srv.server_close()

    def test_device_labels(self):
        self.assertEqual(device_label(IPHONE), "iPhone · Safari")
        self.assertEqual(device_label("Mozilla/5.0 (Linux; Android 15) Chrome/140.0 Mobile Safari/537.36"),
                         "Android · Chrome")
        self.assertEqual(device_label(None), "Device · browser")


if __name__ == "__main__":
    unittest.main()
