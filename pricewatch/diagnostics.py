# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""Diagnostics: how PriceWatch itself is doing, safe to paste into a bug report.

It shows versions, counts, which shops are erroring or being waited on, security events,
fetch counters and backups. It never shows product names, links, prices, tokens or
settings values: shops appear by domain only, and links inside error text are replaced.
"""
from __future__ import annotations

import logging
import platform
import re
import threading
import time
from collections import Counter
from urllib.parse import urlsplit

from . import __version__, fetcher
from .db import DB, SCHEMA_VERSION, backup_dir, now

STARTED = time.time()
_LINK = re.compile(r"https?://\S+")


class _SecurityCounter(logging.Handler):
    """Counts `event=...` lines on the pricewatch.security logger since start-up."""

    def __init__(self):
        super().__init__(level=logging.INFO)
        self.counts: Counter = Counter()
        self._lock2 = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        m = re.search(r"event=(\w+)", record.getMessage())
        if m:
            with self._lock2:
                self.counts[m.group(1)] += 1


SECURITY = _SecurityCounter()


def install() -> None:
    lg = logging.getLogger("pricewatch.security")
    if SECURITY not in lg.handlers:
        lg.addHandler(SECURITY)
        lg.setLevel(min(lg.level or logging.INFO, logging.INFO))


def _domain(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _clean(error: str | None) -> str:
    return _LINK.sub("[link]", (error or "").strip())[:140]


def collect(db: DB) -> dict:
    one = lambda sql, a=(): db.q(sql, a)[0][0]  # noqa: E731
    shops: dict[str, dict] = {}
    for r in db.q("SELECT url, last_error, last_checked_at FROM items WHERE active=1 AND last_error IS NOT NULL"):
        d = shops.setdefault(_domain(r["url"]), {"errors": 0, "latest": "", "at": 0})
        d["errors"] += 1
        if (r["last_checked_at"] or 0) >= d["at"]:
            d["latest"], d["at"] = _clean(r["last_error"]), r["last_checked_at"] or 0
    waiting = sorted(((k, int(v - fetcher.LIMITER.clock()) // 60 + 1) for k, v in fetcher.LIMITER._until.items()
                      if v > fetcher.LIMITER.clock()), key=lambda x: -x[1])
    bdir = backup_dir(db.path) if getattr(db, "path", None) else None
    backups = sorted(bdir.glob("*.db"), key=lambda p: p.stat().st_mtime) if bdir and bdir.exists() else []
    days = sorted(fetcher.STATS)[-7:]
    return {
        "version": __version__, "schema": SCHEMA_VERSION, "python": platform.python_version(),
        "system": f"{platform.system()} {platform.release()}", "uptime_h": round((time.time() - STARTED) / 3600, 1),
        "products": one("SELECT COUNT(*) FROM items WHERE parent_id IS NULL AND active=1"),
        "other_shops": one("SELECT COUNT(*) FROM items WHERE parent_id IS NOT NULL AND active=1"),
        "typed_in": one("SELECT COUNT(*) FROM items WHERE manual=1"),
        "held": one("SELECT COUNT(*) FROM items WHERE pending_price IS NOT NULL"),
        "with_errors": one("SELECT COUNT(*) FROM items WHERE active=1 AND last_error IS NOT NULL"),
        "sessions": one("SELECT COUNT(*) FROM sessions WHERE expires_at > ?", (now(),)),
        "shop_errors": sorted(shops.items(), key=lambda kv: -kv[1]["errors"])[:15],
        "waiting": waiting,
        "browser_shops": sum(1 for v in fetcher._needs_browser.values() if v > time.time()),
        "fetch_days": [(d, fetcher.STATS[d]) for d in days],
        "security": dict(SECURITY.counts),
        "backups": len(backups),
        "last_backup": time.strftime("%Y-%m-%d %H:%M", time.localtime(backups[-1].stat().st_mtime)) if backups else None,
    }


def as_text(d: dict) -> str:
    """The copy-and-paste version for a bug report."""
    lines = [f"PriceWatch {d['version']} (schema {d['schema']}), Python {d['python']}, {d['system']}, "
             f"up {d['uptime_h']} h",
             f"products {d['products']}, other shops {d['other_shops']}, typed in {d['typed_in']}, "
             f"held {d['held']}, with errors {d['with_errors']}, signed-in devices {d['sessions']}"]
    for shop, info in d["shop_errors"]:
        lines.append(f"error x{info['errors']} {shop}: {info['latest']}")
    for shop, mins in d["waiting"]:
        lines.append(f"waiting ~{mins} min for {shop}")
    for day, c in d["fetch_days"]:
        lines.append(f"{day}: fetches {c.get('fetches', 0)}, browser {c.get('browser_launches', 0)}, "
                     f"unchanged {c.get('not_modified', 0)}")
    if d["security"]:
        lines.append("security events: " + ", ".join(f"{k} {v}" for k, v in sorted(d["security"].items())))
    lines.append(f"backups {d['backups']}" + (f", newest {d['last_backup']}" if d["last_backup"] else ""))
    return "\n".join(lines)
