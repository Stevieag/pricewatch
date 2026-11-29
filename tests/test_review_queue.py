# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""The review queue: shops the AI finds are "suggested" and don't count as cheaper or trigger
alerts until you accept them. Products and shops are made up."""
from __future__ import annotations

import http.client
import threading
import unittest
from urllib.parse import urlencode

from pricewatch.agent import PriceAgent
from pricewatch.config import load_settings
from pricewatch.db import DB
from pricewatch.web import serve

try:
    from tests.support import tmpdir
except ImportError:  # run from inside tests/
    from support import tmpdir


class ReviewQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir()
        self.addCleanup(self.tmp.cleanup)
        s = load_settings({"PW_PORT": "0", "PW_DATA_DIR": self.tmp.name})
        self.db = DB(s.db_path)
        self.pid = self.db.add_item(url="https://shop-a.example/acme-kettle", title="Acme Kettle", price="49.99",
                                    currency="GBP", interval_minutes=1440, target_price="45.00")
        self.aid = self.db.add_item(url="https://shop-b.example/acme-kettle", title="Acme Kettle 1.7L", price="44.00",
                                    currency="GBP", interval_minutes=1440, parent_id=self.pid, source="agent",
                                    method="jsonld", review="suggested")
        self.httpd = serve(s, self.db, PriceAgent(s, self.db))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)

    def req(self, method, path, form=None):
        c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        h = {"Host": "127.0.0.1"}
        body = None
        if form is not None:
            body = urlencode({"csrf": self.httpd.app.csrf_token(), **form})
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        out = (r.status, r.read().decode(), dict(r.getheaders()))
        c.close()
        return out

    def test_suggested_shop_does_not_count_until_accepted(self):
        home = self.req("GET", "/")[1]
        self.assertNotIn("cheaper (", home)
        self.assertNotIn("prices at or below your alert", home)   # no alert from an unreviewed shop
        self.assertIn('Review <span class="count" aria-label="1 waiting">1</span>', home)
        page = self.req("GET", "/review")[1]
        self.assertIn("shop-b.example", page)
        self.assertIn("read from shop data", page)
        self.assertIn("£5.99 less", page)
        status, _, h = self.req("POST", f"/items/{self.aid}/feedback", {"kind": "correct", "back": "/review"})
        self.assertEqual((status, h["Location"].split("?")[0]), (303, "/review"))
        home = self.req("GET", "/")[1]
        self.assertIn("cheaper (", home)
        self.assertIn("prices at or below your alert", home.replace("1 price", "prices"))
        self.assertNotIn('class="count"', home)

    def test_not_the_same_product_removes_it(self):
        self.req("POST", f"/items/{self.aid}/feedback", {"kind": "not_same", "back": "/review"})
        self.assertEqual(self.db.review_count(), 0)
        self.assertIn("Nothing to review", self.req("GET", "/review")[1])

    def test_quick_buttons_on_the_product_page(self):
        page = self.req("GET", f"/items/{self.pid}")[1]
        self.assertIn("suggested: not counted yet", page)
        self.assertIn('<button class="small">Accept</button>', page)
        self.assertIn("Not the same product</button>", page)


if __name__ == "__main__":
    unittest.main()
