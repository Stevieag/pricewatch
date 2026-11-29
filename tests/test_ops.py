# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""Running PriceWatch: database versions and automatic backups, backup / restore, daily log
files, one-line check events and the Diagnostics page (which must never show product names,
links or prices). Products and shops are made up."""
from __future__ import annotations

import contextlib
import io
import logging
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pricewatch import __main__ as cli
from pricewatch import diagnostics
from pricewatch.agent import PriceAgent
from pricewatch.config import load_settings
from pricewatch.db import DB, SCHEMA_VERSION, backup_dir, prune_backups
from pricewatch.web import serve
try:
    from tests.support import tmpdir
except ImportError:   # run as `discover -s tests`
    from support import tmpdir

OLD_SCHEMA = """
CREATE TABLE items (id INTEGER PRIMARY KEY, parent_id INTEGER, url TEXT NOT NULL, title TEXT,
  currency TEXT, current_price TEXT, target_price TEXT, interval_minutes INTEGER NOT NULL,
  next_check_at INTEGER NOT NULL, last_checked_at INTEGER, extract_method TEXT, in_stock INTEGER,
  last_error TEXT, active INTEGER NOT NULL DEFAULT 1, created_at INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL DEFAULT 'you');
INSERT INTO items(url, title, current_price, interval_minutes, next_check_at)
  VALUES ('https://shop-a.example/acme-kettle', 'Acme Kettle', '49.99', 60, 0);
"""


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_settings({"PW_DATA_DIR": self.tmp.name})

    def quiet(self, fn, *a, **k):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return fn(*a, **k), out.getvalue()


class SchemaAndBackups(Tmp):
    def test_new_database_gets_the_current_version_and_no_backup(self):
        db = DB(self.s.db_path)
        self.assertEqual(db.schema_version(), SCHEMA_VERSION)
        self.assertFalse(backup_dir(self.s.db_path).exists())

    def test_old_database_is_backed_up_then_upgraded(self):
        con = sqlite3.connect(str(self.s.db_path))
        con.executescript(OLD_SCHEMA)
        con.close()
        db = DB(self.s.db_path)
        self.assertEqual(db.schema_version(), SCHEMA_VERSION)
        self.assertIn("etag", {r[1] for r in db.q("PRAGMA table_info(items)")})
        backups = list(backup_dir(self.s.db_path).glob("*-before-upgrade-*.db"))
        self.assertEqual(len(backups), 1)
        if os.name != "nt":   # Windows keeps files private through the user profile, not modes
            self.assertEqual(oct(os.stat(backups[0]).st_mode & 0o777), "0o600")
        old = sqlite3.connect(str(backups[0]))   # the backup is the database as it was
        self.assertNotIn("etag", {r[1] for r in old.execute("PRAGMA table_info(items)")})
        old.close()
        DB(self.s.db_path)                       # already current: no second backup
        self.assertEqual(len(list(backup_dir(self.s.db_path).glob("*.db"))), 1)

    def test_only_the_newest_five_automatic_backups_are_kept(self):
        d = backup_dir(self.s.db_path)
        d.mkdir(parents=True)
        for i in range(8):
            p = d / f"pricewatch-2026010{i}-000000-before-upgrade-v2.db"
            p.write_text("x")
            os.utime(p, (1_000_000 + i, 1_000_000 + i))
        (d / "pricewatch-20260101-000000-manual.db").write_text("x")   # yours: never pruned
        prune_backups(self.s.db_path)
        names = sorted(p.name for p in d.glob("*.db"))
        self.assertEqual(len([n for n in names if "before" in n]), 5)
        self.assertIn("pricewatch-20260101-000000-manual.db", names)


class BackupRestore(Tmp):
    def test_backup_then_restore(self):
        db = DB(self.s.db_path)
        db.add_item(url="https://shop-a.example/acme-kettle", title="Acme Kettle", price="49.99",
                    currency="GBP", interval_minutes=60)
        dest = Path(self.tmp.name) / "copy.db"
        code, out = self.quiet(cli.backup, self.s, str(dest))
        self.assertEqual(code, 0, out)
        if os.name != "nt":   # Windows keeps files private through the user profile, not modes
            self.assertEqual(oct(os.stat(dest).st_mode & 0o777), "0o600")
        with db.tx() as c:
            c.execute("DELETE FROM items")
        with mock.patch("pricewatch.service.stop_server") as stop:
            code, out = self.quiet(cli.restore, self.s, str(dest), True)
        self.assertEqual(code, 0, out)
        stop.assert_called_once()
        self.assertEqual(len(DB(self.s.db_path).q("SELECT * FROM items")), 1)
        self.assertTrue(list(backup_dir(self.s.db_path).glob("*-before-restore.db")))

    def test_restore_refuses_a_file_that_is_not_a_backup(self):
        DB(self.s.db_path)
        bad = Path(self.tmp.name) / "notes.txt"
        bad.write_text("hello")
        with mock.patch("pricewatch.service.stop_server") as stop:
            code, out = self.quiet(cli.restore, self.s, str(bad), True)
        self.assertEqual(code, 1)
        self.assertIn("Nothing was changed", out)
        stop.assert_not_called()

    def test_restore_asks_first(self):
        db = DB(self.s.db_path)
        dest = db.backup_to(Path(self.tmp.name) / "b.db")
        with mock.patch("builtins.input", return_value="no"), \
                mock.patch("pricewatch.service.stop_server") as stop:
            code, out = self.quiet(cli.restore, self.s, str(dest))
        self.assertEqual(code, 1)
        stop.assert_not_called()


class Logs(Tmp):
    def test_daily_files_kept_fourteen_days_and_private(self):
        root = logging.getLogger()
        saved = (list(root.handlers), cli.sys.stdout, cli.sys.stderr)
        try:
            path = Path(self.tmp.name) / "pricewatch.log"
            cli.setup_file_logging(path)
            h = root.handlers[0]
            self.assertEqual((h.when, h.backupCount), ("MIDNIGHT", 14))
            print("PriceWatch running at http://127.0.0.1:1")
            logging.getLogger("pricewatch.monitor").info("event=check item=1 shop=shop-a.example result=ok ms=12")
            h.flush()
            text = path.read_text(encoding="utf-8")
            self.assertIn("PriceWatch running at", text)
            self.assertIn("event=check item=1 shop=shop-a.example", text)
            if os.name != "nt":   # Windows keeps files private through the user profile, not modes
                self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
        finally:
            for x in list(root.handlers):
                root.removeHandler(x)
                x.close()
            for x in saved[0]:
                root.addHandler(x)
            cli.sys.stdout, cli.sys.stderr = saved[1], saved[2]


class Diagnostics(Tmp):
    def test_page_shows_counts_but_no_product_details(self):
        s = load_settings({"PW_DATA_DIR": self.tmp.name, "PW_PORT": "0"})
        db = DB(s.db_path)
        iid = db.add_item(url="https://www.shop-a.example/acme-secret-kettle?ref=me", title="Acme Secret Kettle",
                          price="49.99", currency="GBP", interval_minutes=60)
        db.record_check(iid, error="HTTP 403 from https://www.shop-a.example/acme-secret-kettle?ref=me")
        httpd = serve(s, db, PriceAgent(s, db))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        logging.getLogger("pricewatch.security").warning("event=login_failed client=127.0.0.1")
        import urllib.request
        page = urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/diagnostics", timeout=10).read().decode()
        self.assertIn("Diagnostics", page)
        self.assertIn("shop-a.example", page)
        self.assertIn("login failed", page)
        for secret in ("Acme Secret Kettle", "acme-secret-kettle", "49.99", "ref=me"):
            self.assertNotIn(secret, page)
        self.assertIn("[link]", diagnostics.as_text(diagnostics.collect(db)))


if __name__ == "__main__":
    unittest.main()
