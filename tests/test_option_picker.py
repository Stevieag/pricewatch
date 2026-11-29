# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""Adding a product: the option picker (built from the shop's own data, one fake shop per
platform type) and "Is this the price you see?". Products and prices are made up."""
from __future__ import annotations

import html
import http.client
import json
import threading
import unittest
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlencode

from pricewatch.agent import PriceAgent
from pricewatch.config import load_settings
from pricewatch.db import DB
from pricewatch.monitor import list_options, selects_an_option
from pricewatch.web import confirm_review, serve

try:
    from tests.support import tmpdir
except ImportError:  # run from inside tests/
    from support import tmpdir

SHOPIFY = ('<title>Acme Tent T4</title><link href="https://cdn.shopify.com/x.css">'
           '<meta property="og:price:amount" content="199.00"><meta property="og:price:currency" content="GBP">'
           '<script>var meta = {"product":{"variants":['
           '{"id":11,"price":19900,"public_title":"2 person / Green","available":true},'
           '{"id":12,"price":24900,"public_title":"4 person / Green","available":true},'
           '{"id":13,"price":26900,"public_title":"4 person / Sand","available":false}]}};</script>')
WOO_VARS = [{"attributes": {"attribute_pa_size": "small-120-150cm"}, "display_price": 89, "is_in_stock": True},
            {"attributes": {"attribute_pa_size": "large-180-210cm"}, "display_price": 129, "is_in_stock": True}]
WOO = ('<title>Acme Windbreak W2</title><script type="application/ld+json">{"@type":"Product",'
       '"name":"Acme Windbreak W2","offers":{"price":"89.00","priceCurrency":"GBP"}}</script>'
       f'<form class="variations_form" data-product_variations="{html.escape(json.dumps(WOO_VARS))}"></form>')
PLAIN = ('<title>Acme Mug</title><script type="application/ld+json">{"@type":"Product","name":"Acme Mug",'
         '"offers":{"price":"12.00","priceCurrency":"GBP"}}</script>')
PAGES = {"/products/acme-tent-t4": SHOPIFY, "/product/acme-windbreak-w2/": WOO, "/mug": PLAIN}


class Shop(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = PAGES.get(self.path.split("?")[0])
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ListOptions(unittest.TestCase):
    def test_shopify_variants_with_their_own_links_and_prices(self):
        opts = list_options("https://shop.example/products/acme-tent-t4", SHOPIFY)
        self.assertEqual([o["label"] for o in opts], ["2 person / Green", "4 person / Green", "4 person / Sand"])
        self.assertEqual(opts[1]["price"], Decimal("249.00"))
        self.assertEqual(opts[1]["url"], "https://shop.example/products/acme-tent-t4?variant=12")
        self.assertIs(opts[2]["in_stock"], False)

    def test_woocommerce_variations_keep_the_size_range(self):
        opts = list_options("https://shop.example/product/acme-windbreak-w2/", WOO)
        self.assertEqual([o["label"] for o in opts], ["small 120-150cm", "large 180-210cm"])
        self.assertTrue(opts[1]["url"].endswith("?attribute_pa_size=large-180-210cm"))

    def test_no_choice_means_no_picker(self):
        self.assertEqual(list_options("https://shop.example/mug", PLAIN), [])

    def test_a_link_that_already_selects_an_option(self):
        self.assertTrue(selects_an_option("https://s.example/products/x?variant=12"))
        self.assertTrue(selects_an_option("https://s.example/p/x/?attribute_pa_size=large"))
        self.assertFalse(selects_an_option("https://s.example/products/x?colour=red"))


class ConfirmAnswer(unittest.TestCase):
    def test_answers(self):
        p = Decimal("10.00")
        self.assertEqual(confirm_review("yes", p, None, "GBP"), ("confirmed", None))
        state, note = confirm_review("no", p, Decimal("8.00"), "GBP")
        self.assertEqual(state, "suspect")
        self.assertIn("You see £8.00", note)
        self.assertEqual(confirm_review("no", p, None, "GBP"), ("ok", None))   # no price given: nothing to go on
        self.assertEqual(confirm_review("", p, None, "GBP"), ("ok", None))
        self.assertEqual(confirm_review("yes", None, None, "GBP"), ("ok", None))


class AddPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shop = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
        threading.Thread(target=cls.shop.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.shop.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.shop.shutdown()
        cls.shop.server_close()

    def setUp(self):
        self.tmp = tmpdir()
        self.addCleanup(self.tmp.cleanup)
        s = load_settings({"PW_PORT": "0", "PW_DATA_DIR": self.tmp.name, "PW_ALLOW_PRIVATE_HOSTS": "true",
                           "PW_BROWSER_FETCH": "never"})
        self.db = DB(s.db_path)
        self.httpd = serve(s, self.db, PriceAgent(s, self.db))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)

    def req(self, method, path, form=None):
        c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=15)
        h, body = {"Host": "127.0.0.1"}, None
        if form is not None:
            body = urlencode({"csrf": self.httpd.app.csrf_token(), **form})
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        out = (r.status, r.read().decode(), dict(r.getheaders()))
        c.close()
        return out

    def add(self, path):
        return self.req("GET", "/add?url=" + quote(self.base + path, safe=""))[1]

    def test_picker_lists_each_option_and_choosing_one_reads_its_price(self):
        page = self.add("/products/acme-tent-t4")
        self.assertIn("Which one do you want?", page)
        self.assertIn("comes in 3 options", page)
        self.assertIn("4 person / Green", page)
        self.assertIn("£249.00", page)
        self.assertIn("out of stock", page)
        self.assertIn("(the default option)", page)
        chosen = self.req("GET", "/add?url=" + quote(self.base + "/products/acme-tent-t4?variant=12", safe=""))[1]
        self.assertNotIn("Which one do you want?", chosen)   # already chosen: no picker
        self.assertIn('<p class="big">£249.00</p>', chosen)
        self.assertIn("Is <b>£249.00</b> the price you see", chosen)

    def test_woocommerce_picker(self):
        page = self.add("/product/acme-windbreak-w2/")
        self.assertIn("large 180-210cm", page)
        self.assertIn(quote("attribute_pa_size=large-180-210cm", safe="="), page.replace("%3D", "="))
        chosen = self.req("GET", "/add?url=" + quote(
            self.base + "/product/acme-windbreak-w2/?attribute_pa_size=large-180-210cm", safe=""))[1]
        self.assertNotIn("Which one do you want?", chosen)
        self.assertIn('<p class="big">£129.00</p>', chosen)

    def test_no_picker_for_a_product_without_options(self):
        page = self.add("/mug")
        self.assertNotIn("Which one do you want?", page)
        self.assertIn("Watch it</h2>", page)

    def _create(self, **extra):
        form = {"url": self.base + "/mug", "title": "Acme Mug", "price": "12.00", "currency": "GBP",
                "method": "jsonld", "every": "1", "unit": "1440", **extra}
        status, _, h = self.req("POST", "/items", form)
        self.assertEqual(status, 303)
        row = self.db.q("SELECT review, review_note FROM items ORDER BY id DESC LIMIT 1")[0]
        return row, h["Location"]

    def test_yes_confirms_the_price(self):
        row, _ = self._create(matches="yes")
        self.assertEqual(row["review"], "confirmed")

    def test_no_with_a_different_price_marks_it_to_check(self):
        row, where = self._create(matches="no", seen="10.50")
        self.assertEqual(row["review"], "suspect")
        self.assertIn("You see £10.50", row["review_note"])
        self.assertIn("marked+to+check", where)

    def test_no_answer_changes_nothing(self):
        row, _ = self._create()
        self.assertEqual(row["review"], "ok")


if __name__ == "__main__":
    unittest.main()
