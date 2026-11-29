# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""The look and accessibility: display settings (theme, colour-blind friendly colours) kept in a
cookie and applied without JavaScript; landmarks, labels and words for every rise or drop; a
chart that works without colour; and colour contrast computed from the stylesheet itself.
Products are made up."""
from __future__ import annotations

import http.client
import re
import tempfile
import threading
import unittest
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode

from pricewatch import chart
from pricewatch.agent import PriceAgent
from pricewatch.config import load_settings
from pricewatch.db import DB
from pricewatch.web import parse_prefs, serve
try:
    from tests.support import tmpdir
except ImportError:   # run as `discover -s tests`
    from support import tmpdir

CSS = (Path(__file__).resolve().parent.parent / "pricewatch" / "static" / "app.css").read_text(encoding="utf-8")


def _block(selector: str) -> dict[str, str]:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    assert m, selector
    return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", m.group(1)))


def _lum(hex_: str) -> float:
    c = [int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def contrast(a: str, b: str) -> float:
    x, y = _lum(a), _lum(b)
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)


class Contrast(unittest.TestCase):
    def palettes(self):
        light = _block(":root")
        dark = {**light, **_block(':root[data-theme="dark"]')}
        return {"light": light, "light, colour-blind": {**light, **_block(':root[data-cvd="1"]')},
                "dark": dark, "dark, colour-blind": {**dark, **_block(':root[data-theme="dark"][data-cvd="1"]')}}

    def test_text_meets_wcag_aa(self):
        for name, p in self.palettes().items():
            pairs = [(t, bg) for t in ("text-primary", "text-secondary", "text-muted", "accent-ink", "good", "bad", "warn")
                     for bg in ("surface-0", "surface-1")]
            pairs += [("good", "good-bg"), ("bad", "bad-bg"), ("warn", "warn-bg"), ("on-accent", "accent"),
                      ("flag-fg", "flag-bg"), ("text-primary", "info-bg"), ("accent-ink", "tint")]
            for fg, bg in pairs:
                with self.subTest(palette=name, fg=fg, bg=bg):
                    self.assertGreaterEqual(contrast(p[fg], p[bg]), 4.5, f"{p[fg]} on {p[bg]}")

    def test_chart_lines_stand_out(self):
        for name, p in self.palettes().items():
            for i in (1, 2, 3):
                with self.subTest(palette=name, series=i):
                    self.assertGreaterEqual(contrast(p[f"series-{i}"], p["surface-1"]), 3.0)

    def test_colour_blind_mode_drops_red_and_green(self):
        light, cvd = self.palettes()["light"], self.palettes()["light, colour-blind"]
        self.assertNotEqual(light["good"], cvd["good"])
        self.assertNotEqual(light["bad"], cvd["bad"])
        self.assertIn('[data-cvd="1"] .pw-chart .line.s2 { stroke-dasharray', CSS)


class Chart(unittest.TestCase):
    def test_works_without_colour(self):
        svg, _ = chart.render([{"name": "shop-a.example", "points": [(1, 60.0), (2, 55.0)]},
                               {"name": "shop-b.example", "points": [(1, 62.0), (2, 64.0)]},
                               {"name": "shop-c.example", "points": [(1, 59.0), (2, 58.0)]}], "£")
        self.assertIn('aria-label="Price history. shop-a.example: £60', svg)
        self.assertIn("lowest", svg)
        self.assertIn('<circle class="dot s1"', svg)   # different marker shapes per line
        self.assertIn('<rect class="dot s2"', svg)
        self.assertIn('<path class="dot s3"', svg)


class _Inputs(HTMLParser):
    """Collects form controls and whether each has a label."""

    def __init__(self):
        super().__init__()
        self.labels_for, self.controls, self.depth_label = set(), [], 0
        self.tags = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags.append((tag, a))
        if tag == "label":
            self.depth_label += 1
            if a.get("for"):
                self.labels_for.add(a["for"])
        if tag in ("input", "select", "textarea") and a.get("type") not in ("hidden", "submit"):
            self.controls.append((a, self.depth_label > 0))

    def handle_endtag(self, tag):
        if tag == "label":
            self.depth_label -= 1

    def unlabelled(self):
        return [a for a, inside in self.controls
                if not inside and not a.get("aria-label") and a.get("id") not in self.labels_for]


class Pages(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_settings({"PW_PORT": "0", "PW_DATA_DIR": self.tmp.name})
        self.db = DB(self.s.db_path)
        iid = self.db.add_item(url="https://shop-a.example/acme-kettle", title="Acme Kettle", price="64.99",
                               currency="GBP", interval_minutes=1440)
        self.db.record_check(iid, price="59.99", currency="GBP")
        self.iid = iid
        self.httpd = serve(self.s, self.db, PriceAgent(self.s, self.db))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.app = self.httpd.app

    def req(self, method, path, form=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        h = {"Host": "127.0.0.1"}
        if cookie:
            h["Cookie"] = cookie
        body = None
        if form is not None:
            body = urlencode(form)
            h["Content-Type"] = "application/x-www-form-urlencoded"
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        out = (r.status, r.read().decode(), dict(r.getheaders()))
        c.close()
        return out

    def test_display_settings_are_remembered_without_javascript(self):
        status, _, h = self.req("POST", "/prefs", {"csrf": self.app.csrf_token(), "theme": "dark", "back": "/search"})
        self.assertEqual((status, h["Location"]), (303, "/search"))
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertEqual(cookie, "pw_prefs=theme-dark.cvd-0")
        status, _, h = self.req("POST", "/prefs", {"csrf": self.app.csrf_token(), "cvd": "1", "back": "/"}, cookie)
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertEqual(parse_prefs(cookie), {"theme": "dark", "cvd": True})
        page = self.req("GET", "/", cookie=cookie)[1]
        self.assertIn('<html lang="en-GB" data-theme="dark" data-cvd="1">', page)
        self.assertIn('aria-pressed="true"><svg', page)
        self.assertIn("Colour-blind friendly: On", page)
        self.assertIn('name="theme" value="dark" aria-pressed="true"', page)

    def test_display_settings_need_the_form_token_and_stay_on_this_site(self):
        self.assertEqual(self.req("POST", "/prefs", {"theme": "dark"})[0], 403)
        _, _, h = self.req("POST", "/prefs", {"csrf": self.app.csrf_token(), "theme": "light", "back": "//evil.example/x"})
        self.assertEqual(h["Location"], "/")

    def test_landmarks_labels_and_words(self):
        for path in ("/", "/search", f"/items/{self.iid}", "/share", "/add-manual?url=https%3A%2F%2Fshop-b.example%2Fp",
                     "/diagnostics", "/add?text=https%3A%2F%2Fshop-a.example%2Facme-kettle"):
            with self.subTest(page=path):
                status, page, _ = self.req("GET", path)
                self.assertEqual(status, 200)
                self.assertIn('<a class="skip" href="#main">Skip to content</a>', page)
                self.assertIn('<main id="main"', page)
                self.assertIn('<nav aria-label="Main">', page)
                p = _Inputs()
                p.feed(page)
                self.assertEqual(p.unlabelled(), [], "inputs without a label")
        page = self.req("GET", "/")[1]
        self.assertIn('<span aria-hidden="true">▼</span> £5.00 lower', page)   # never colour alone
        self.assertNotIn("<th>", page)                                        # headings have scope
        self.assertIn('data-label="Price"', page)                            # phone cards are labelled


if __name__ == "__main__":
    unittest.main()
