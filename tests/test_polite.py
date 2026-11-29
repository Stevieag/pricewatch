# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""Being polite to shops: one request at a time per shop with a gap, backing off when a shop
says "too many requests", "has this changed?" requests, remembering shops that need the
browser, robots.txt for shops the agent finds, jitter, the Shopify cache and the deadline.
Shops and prices are made up."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from pricewatch import fetcher, monitor
from pricewatch.config import load_settings
from pricewatch.db import DB, next_delay
from pricewatch.extract import Extracted
from pricewatch.fetcher import FetchError, FetchResult, ShopLimiter, robots_allows, safe_get
try:
    from tests.support import tmpdir
except ImportError:   # run as `discover -s tests`
    from support import tmpdir

PAGE = (b'<html><head><title>Acme Kettle</title><script type="application/ld+json">'
        b'{"@type":"Product","name":"Acme Kettle","offers":{"@type":"Offer","price":"49.99",'
        b'"priceCurrency":"GBP"}}</script></head><body>Acme Kettle</body></html>')


class Shop(BaseHTTPRequestHandler):
    seen: list = []
    mode = "ok"

    def do_GET(self):
        Shop.seen.append((self.path, self.headers.get("If-None-Match")))
        if self.path == "/robots.txt":
            body = b"User-agent: *\nDisallow: /private/\n"
            return self._send(200, body, "text/plain")
        if Shop.mode == "busy":
            self.send_response(429)
            self.send_header("Retry-After", "120")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if Shop.mode == "slow":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            try:
                for _ in range(8):
                    self.wfile.write(b"<p>" + b"x" * 100 + b"</p>")
                    self.wfile.flush()
                    time.sleep(0.4)
            except OSError:   # the client gave up first: that's the point of the test
                pass
            return
        if self.headers.get("If-None-Match") == '"v1"':
            self.send_response(304)
            self.send_header("ETag", '"v1"')
            self.end_headers()
            return
        self._send(200, PAGE, "text/html", {"ETag": '"v1"'})

    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(round(s, 3))
        self.t += s


class Limiter(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.lim = ShopLimiter(5, clock=self.clock, sleep=self.clock.sleep)

    def test_gap_between_requests_to_one_shop(self):
        with self.lim.slot("https://www.shop-a.example/p/1"):
            pass
        self.clock.t += 1
        with self.lim.slot("https://shop-a.example/p/2"):   # same shop, www. ignored
            pass
        self.assertEqual(self.clock.slept, [4.0])
        with self.lim.slot("https://shop-b.example/p/1"):    # another shop: no wait
            pass
        self.assertEqual(self.clock.slept, [4.0])

    def test_this_computer_is_not_rate_limited(self):
        for _ in range(3):
            with self.lim.slot("http://127.0.0.1:8000/p"):
                pass
        self.assertEqual(self.clock.slept, [])

    def test_retry_after_then_fail_fast_then_recover(self):
        self.lim.slow_down("https://shop-a.example/p", "120")
        with self.assertRaises(FetchError) as cm:
            with self.lim.slot("https://shop-a.example/p"):
                pass
        self.assertIn("try again in about 2 minutes", str(cm.exception))
        self.clock.t += 121
        with self.lim.slot("https://shop-a.example/p"):
            pass
        self.lim.ok("https://shop-a.example/p")
        self.assertEqual(self.lim.busy_for("https://shop-a.example/p"), 0)

    def test_exponential_backoff_without_retry_after(self):
        self.lim.slow_down("https://shop-a.example/p")
        self.assertEqual(self.lim.busy_for("https://shop-a.example/p"), 60)
        self.lim.slow_down("https://shop-a.example/p")
        self.assertEqual(self.lim.busy_for("https://shop-a.example/p"), 120)
        for _ in range(10):
            self.lim.slow_down("https://shop-a.example/p")
        self.assertEqual(self.lim.busy_for("https://shop-a.example/p"), 3600)   # capped at an hour

    def test_retry_after_as_a_date(self):
        from email.utils import formatdate
        self.assertAlmostEqual(fetcher._retry_after(formatdate(time.time() + 300, usegmt=True)), 300, delta=3)
        self.assertIsNone(fetcher._retry_after("soon"))


class WithShop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        Shop.seen, Shop.mode = [], "ok"
        self.tmp = tmpdir()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_settings({"PW_DATA_DIR": self.tmp.name, "PW_ALLOW_PRIVATE_HOSTS": "true",
                                "PW_BROWSER_FETCH": "never"})
        self.db = DB(self.s.db_path)

    def test_429_tells_the_limiter_to_slow_down(self):
        Shop.mode = "busy"
        with mock.patch.object(fetcher.LIMITER, "slow_down") as slow:
            with self.assertRaises(FetchError):
                safe_get(self.base + "/p", user_agent="t", allow_private=True)
        self.assertEqual(slow.call_args[0][1], "120")

    def test_unchanged_page_records_the_same_price(self):
        iid = self.db.add_item(url=self.base + "/kettle", title=None, price=None, currency=None,
                               interval_minutes=60)
        monitor.check_item(self.s, self.db, self.db.get_item(iid))
        it = self.db.get_item(iid)
        self.assertEqual((it["current_price"], it["etag"]), ("49.99", '"v1"'))
        monitor.check_item(self.s, self.db, self.db.get_item(iid))       # second check: 304
        self.assertEqual(Shop.seen[-1], ("/kettle", '"v1"'))
        it = self.db.get_item(iid)
        self.assertIsNone(it["last_error"])
        self.assertEqual([r["price"] for r in self.db.history(iid, 0)], ["49.99", "49.99"])

    def test_options_never_trust_an_unchanged_page(self):
        """A size or frame picked by a second lookup can change while the page doesn't."""
        self.assertFalse(monitor._cacheable("jsonld", "3 (300-325) / Steel 28 mm"))
        self.assertFalse(monitor._cacheable("shopify", None))
        self.assertFalse(monitor._cacheable("price-element+browser", None))
        self.assertTrue(monitor._cacheable("jsonld", None))

    def test_robots_txt(self):
        fetcher._robots.clear()
        self.assertFalse(robots_allows(self.base + "/private/item", user_agent="t", allow_private=True))
        self.assertTrue(robots_allows(self.base + "/products/kettle", user_agent="t", allow_private=True))
        robots_calls = [p for p, _ in Shop.seen if p == "/robots.txt"]
        self.assertEqual(len(robots_calls), 1)   # cached per shop

    def test_one_deadline_for_the_whole_fetch(self):
        Shop.mode = "slow"   # each piece arrives quickly, but the whole page takes ~3 s
        t = time.monotonic()
        with self.assertRaises(FetchError) as cm:
            safe_get(self.base + "/slow", user_agent="t", timeout=1, allow_private=True)
        self.assertIn("too long", str(cm.exception))
        self.assertLess(time.monotonic() - t, 2.5)


class BrowserMemory(unittest.TestCase):
    def test_shops_that_need_the_browser_go_straight_to_it(self):
        s = load_settings({"PW_BROWSER_FETCH": "auto"})
        url = "https://blocked-shop.example/p"
        fetcher.remember_needs_browser(url, False)
        page = FetchResult(url, 200, "text/html", PAGE.decode())
        with mock.patch.object(monitor, "find_browser", return_value="/usr/bin/chrome"), \
                mock.patch.object(monitor, "safe_get", side_effect=FetchError("blocked (HTTP 403)")) as plain, \
                mock.patch.object(monitor, "browser_get", return_value=page):
            ex, _ = monitor.fetch_price(s, url)
            self.assertEqual(ex.price, Decimal("49.99"))
            self.assertEqual(plain.call_count, 1)
            self.assertTrue(fetcher.needs_browser(url))
            monitor.fetch_price(s, url)
            self.assertEqual(plain.call_count, 1)     # no doomed plain request the second time
        fetcher.remember_needs_browser(url, False)


class Misc(unittest.TestCase):
    def test_jitter_spreads_checks_a_little(self):
        for minutes in (60, 1440):
            base = minutes * 60
            vals = {next_delay(minutes) for _ in range(200)}
            self.assertTrue(all(base <= v <= base + min(600, base // 10) for v in vals))
            self.assertGreater(len(vals), 1)

    def test_shopify_js_is_cached_briefly(self):
        s = load_settings({})
        monitor._js_cache.clear()
        res = FetchResult("https://shop-a.example/products/x.js", 200, "application/json", '{"variants": []}')
        with mock.patch.object(monitor, "safe_get", return_value=res) as get:
            monitor._shopify_js(s, res.url)
            monitor._shopify_js(s, res.url)
        self.assertEqual(get.call_count, 1)

    def test_stats_count_fetches(self):
        before = dict(fetcher.STATS.get(time.strftime("%Y-%m-%d"), {}))
        fetcher.count("fetches")
        after = fetcher.STATS[time.strftime("%Y-%m-%d")]
        self.assertEqual(after["fetches"], before.get("fetches", 0) + 1)


if __name__ == "__main__":
    unittest.main()
