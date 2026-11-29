# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""SQLite storage (stdlib only). One file, lives in the data dir, never in the repo."""
from __future__ import annotations

import logging
import os
import random
import sqlite3
import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id               INTEGER PRIMARY KEY,
    parent_id        INTEGER REFERENCES items(id) ON DELETE CASCADE,
    url              TEXT NOT NULL,
    title            TEXT,
    currency         TEXT,
    current_price    TEXT,
    target_price     TEXT,
    interval_minutes INTEGER NOT NULL,
    next_check_at    INTEGER NOT NULL,
    last_checked_at  INTEGER,
    last_error       TEXT,
    extract_method   TEXT,
    in_stock         INTEGER,
    active           INTEGER NOT NULL DEFAULT 1,
    source           TEXT NOT NULL DEFAULT 'user',   -- user | agent
    created_at       INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS items_url_parent ON items(url, IFNULL(parent_id, 0));
CREATE INDEX IF NOT EXISTS items_due ON items(active, next_check_at);

CREATE TABLE IF NOT EXISTS prices (
    id         INTEGER PRIMARY KEY,
    item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    price      TEXT NOT NULL,
    currency   TEXT,
    checked_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS prices_item ON prices(item_id, checked_at);

CREATE TABLE IF NOT EXISTS agent_runs (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    started_at  INTEGER NOT NULL,
    finished_at INTEGER,
    status      TEXT NOT NULL,      -- running | done | error
    summary     TEXT
);

-- v4 fair price: one row per persona fetch, plus 'you' rows for prices the user saw
CREATE TABLE IF NOT EXISTS fair_checks (
    id         INTEGER PRIMARY KEY,
    item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    persona    TEXT NOT NULL,
    price      TEXT,
    currency   TEXT,
    error      TEXT,
    checked_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS fair_item ON fair_checks(item_id, checked_at);

-- user feedback on shops the agent found, and what PriceWatch learns from it
CREATE TABLE IF NOT EXISTS feedback (
    id         INTEGER PRIMARY KEY,
    item_id    INTEGER,             -- the alternative the feedback was about (may be deleted later)
    parent_id  INTEGER,
    domain     TEXT NOT NULL,
    kind       TEXT NOT NULL,       -- correct | not_same | wrong_price
    note       TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS shop_advice (
    domain     TEXT PRIMARY KEY,
    add_params TEXT,                -- query string to add to this shop's links, e.g. paymentTab=pay-in-full
    advice     TEXT,                -- the user's notes, passed to the AI when judging this shop
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS skipped (       -- shops the agent checked but did not add
    parent_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    url        TEXT NOT NULL,
    title      TEXT,
    price      TEXT,
    currency   TEXT,
    reason     TEXT NOT NULL,
    checked_at INTEGER NOT NULL,
    PRIMARY KEY (parent_id, url)
);
CREATE TABLE IF NOT EXISTS rejected (
    parent_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    url        TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (parent_id, url)
);
CREATE TABLE IF NOT EXISTS meta (          -- schema_version and similar
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (      -- sign-ins when an access token is set
    id_hash    TEXT PRIMARY KEY,           -- sha256 of the random cookie value; never the value
    token_fp   TEXT NOT NULL,              -- which access token it was made with
    label      TEXT NOT NULL,              -- e.g. "iPhone · Safari"
    created_at INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
"""

# columns added after 0.1.0; applied automatically to existing databases
MIGRATIONS = [
    ("items", "etag", "TEXT"),             # "has it changed?" validators for the next check
    ("items", "last_modified", "TEXT"),
    ("items", "review", "TEXT NOT NULL DEFAULT 'ok'"),   # ok | suspect | wrong | confirmed
    ("items", "review_note", "TEXT"),
    ("fair_checks", "method", "TEXT"),     # how the price was read (jsonld, price-element, ...)
    ("fair_checks", "context", "TEXT"),    # words around the price, as evidence
    ("items", "pending_price", "TEXT"),    # a doubtful new price awaiting your OK (own products)
    ("items", "manual", "INTEGER NOT NULL DEFAULT 0"),  # 1 = price typed by you, never fetched
]
log = logging.getLogger("pricewatch.db")

COUNTS_AS_PRICE = ("ok", "confirmed")  # review states whose price is trusted
TO_REVIEW = ("suggested", "suspect")    # found by the AI or doubtful: waiting for you


SCHEMA_VERSION = 2   # 1: version numbers start; 2: sessions table + etag/last_modified columns
KEEP_BACKUPS = 5


def _schema_tables() -> list[str]:
    import re as _re
    return _re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA)


def backup_dir(db_path: Path) -> Path:
    return Path(db_path).parent / "backups"


def backup_path(db_path: Path, label: str) -> Path:
    return backup_dir(db_path) / f"pricewatch-{time.strftime('%Y%m%d-%H%M%S')}-{label}.db"


def prune_backups(db_path: Path, keep: int = KEEP_BACKUPS) -> None:
    """Keep the newest `keep` automatic backups (manual ones are yours to manage)."""
    auto = sorted(backup_dir(db_path).glob("pricewatch-*-before-*.db"), key=lambda p: p.stat().st_mtime)
    for old in auto[:-keep] if keep else auto:
        try:
            old.unlink()
        except OSError:
            pass


def now() -> int:
    return int(time.time())


def next_delay(interval_minutes: int) -> int:
    """Seconds to the next check: the interval plus a little random jitter (up to 10% of
    it, at most 10 minutes), so checks of many products don't all hit at the same moment."""
    base = interval_minutes * 60
    return base + random.randint(0, min(600, base // 10))


class DB:
    def __init__(self, path: Path | str):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(path.parent, 0o700)
            except OSError:
                pass
        existed = str(path) != ":memory:" and path.exists() and path.stat().st_size > 0
        self.path = path
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._upgrade(existed)
        if str(path) != ":memory:":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    # -------------------------------------------------------------- schema version + backups
    def schema_version(self) -> int:
        row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else 0

    def _upgrade(self, existed: bool) -> None:
        """Bring the database up to SCHEMA_VERSION. A database that needs changes is backed up
        first (backups/ next to it, last 5 kept). Databases from before version numbers had
        their columns added one by one; those are recognised by looking at the columns."""
        c = self._conn
        has_meta = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        version = self.schema_version() if has_meta else 0
        if version > SCHEMA_VERSION:
            log.warning("database is from a newer PriceWatch (schema %s > %s)", version, SCHEMA_VERSION)
        pending = []
        if existed:
            for table, col, decl in MIGRATIONS:
                exists_t = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")} if exists_t else set()
                if exists_t and col not in cols:
                    pending.append((table, col, decl))
            new_tables = [t for t in _schema_tables() if not c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()]
            if pending or new_tables or version < SCHEMA_VERSION:
                self.backup_to(backup_path(self.path, f"before-upgrade-v{SCHEMA_VERSION}"))
                prune_backups(self.path)
        c.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        c.execute("INSERT INTO meta(key, value) VALUES('schema_version', ?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(max(version, SCHEMA_VERSION)),))

    def backup_to(self, dest: Path | str) -> Path:
        """A consistent copy (SQLite's backup API: safe while PriceWatch is running), readable
        only by you."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(dest.parent, 0o700)
        except OSError:
            pass
        out = sqlite3.connect(str(dest))
        try:
            with self._lock:
                self._conn.backup(out)
        finally:
            out.close()
        os.chmod(dest, 0o600)
        return dest

    @contextmanager
    def tx(self):
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def one(self, sql: str, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    # ---------------------------------------------------------------- items

    def add_item(self, *, url, title, price, currency, interval_minutes, target_price=None,
                 parent_id=None, source="user", method=None, in_stock=None,
                 review="ok", review_note=None) -> int:
        t = now()
        with self.tx() as c:
            existing = c.execute(
                "SELECT id FROM items WHERE url=? AND IFNULL(parent_id,0)=IFNULL(?,0)",
                (url, parent_id)).fetchone()
            if existing:
                return existing["id"]
            cur = c.execute(
                """INSERT INTO items(parent_id,url,title,currency,current_price,target_price,
                   interval_minutes,next_check_at,last_checked_at,extract_method,in_stock,
                   source,created_at,review,review_note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (parent_id, url, title, currency, _s(price), _s(target_price), interval_minutes,
                 t + interval_minutes * 60, t if price is not None else None, method,
                 _b(in_stock), source, t, review, review_note))
            iid = cur.lastrowid
            if price is not None:
                c.execute("INSERT INTO prices(item_id,price,currency,checked_at) VALUES(?,?,?,?)",
                          (iid, _s(price), currency, t))
            return iid

    def record_check(self, item_id: int, *, price=None, currency=None, title=None,
                     error=None, method=None, in_stock=None) -> None:
        t = now()
        with self.tx() as c:
            row = c.execute("SELECT interval_minutes FROM items WHERE id=?", (item_id,)).fetchone()
            if not row:
                return
            nxt = t + next_delay(row["interval_minutes"])
            if error:
                c.execute("UPDATE items SET last_error=?, last_checked_at=?, next_check_at=? WHERE id=?",
                          (error[:500], t, nxt, item_id))
                return
            c.execute(
                """UPDATE items SET current_price=?, currency=COALESCE(?,currency),
                   title=COALESCE(title,?), last_error=NULL, last_checked_at=?, next_check_at=?,
                   extract_method=?, in_stock=? WHERE id=?""",
                (_s(price), currency, title, t, nxt, method, _b(in_stock), item_id))
            c.execute("INSERT INTO prices(item_id,price,currency,checked_at) VALUES(?,?,?,?)",
                      (item_id, _s(price), currency, t))

    def set_validators(self, item_id: int, validators: tuple[str, str] | None) -> None:
        etag, modified = validators or ("", "")
        with self.tx() as c:
            c.execute("UPDATE items SET etag=?, last_modified=? WHERE id=?",
                      (etag or None, modified or None, item_id))

    def record_unchanged(self, item_id: int, validators: tuple[str, str]) -> None:
        """The shop said the page hasn't changed: same price as last time, noted as a check."""
        t = now()
        with self.tx() as c:
            row = c.execute("SELECT interval_minutes, current_price, currency FROM items WHERE id=?",
                            (item_id,)).fetchone()
            if not row:
                return
            c.execute("UPDATE items SET last_error=NULL, last_checked_at=?, next_check_at=? WHERE id=?",
                      (t, t + next_delay(row["interval_minutes"]), item_id))
            if row["current_price"] is not None:
                c.execute("INSERT INTO prices(item_id,price,currency,checked_at) VALUES(?,?,?,?)",
                          (item_id, row["current_price"], row["currency"], t))
        self.set_validators(item_id, validators)

    def due_items(self, limit=20):
        return self.q("SELECT * FROM items WHERE active=1 AND manual=0 AND next_check_at<=? "
                      "ORDER BY next_check_at LIMIT ?", (now(), limit))

    def get_item(self, item_id: int):
        return self.one("SELECT * FROM items WHERE id=?", (item_id,))

    def top_items(self):
        return self.q("""
            SELECT i.*,
              (SELECT MIN(CAST(a.current_price AS REAL)) FROM items a
                 WHERE a.parent_id=i.id AND a.active=1 AND a.current_price IS NOT NULL
                   AND a.review IN ('ok','confirmed')
                   AND IFNULL(a.currency,'')=IFNULL(i.currency,'')) AS best_alt_price,
              (SELECT a.url FROM items a
                 WHERE a.parent_id=i.id AND a.active=1 AND a.current_price IS NOT NULL
                   AND a.review IN ('ok','confirmed')
                   AND IFNULL(a.currency,'')=IFNULL(i.currency,'')
                 ORDER BY CAST(a.current_price AS REAL) LIMIT 1) AS best_alt_url,
              (SELECT COUNT(*) FROM items a WHERE a.parent_id=i.id AND a.active=1
                 AND a.review IN ('suggested','suspect','wrong')) AS review_count,
              (SELECT COUNT(*) FROM items a WHERE a.parent_id=i.id) AS alt_count,
              (SELECT p.price FROM prices p WHERE p.item_id=i.id ORDER BY checked_at ASC LIMIT 1) AS first_price
            FROM items i WHERE i.parent_id IS NULL ORDER BY i.created_at DESC""")

    def alternatives(self, item_id: int):
        return self.q("SELECT * FROM items WHERE parent_id=? ORDER BY CAST(current_price AS REAL)",
                      (item_id,))

    def history(self, item_id: int, since: int = 0):
        return self.q("SELECT price, currency, checked_at FROM prices WHERE item_id=? AND checked_at>=? "
                      "ORDER BY checked_at", (item_id, since))

    def update_item(self, item_id: int, **fields):
        allowed = {"interval_minutes", "target_price", "active", "title"}
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return
        if "interval_minutes" in sets:
            sets["next_check_at"] = now() + sets["interval_minutes"] * 60
        cols = ", ".join(f"{k}=?" for k in sets)
        with self.tx() as c:
            c.execute(f"UPDATE items SET {cols} WHERE id=?", (*sets.values(), item_id))

    def force_due(self, item_id: int):
        with self.tx() as c:
            c.execute("UPDATE items SET next_check_at=0 WHERE id=?", (item_id,))

    # ---------------------------------------------------------------- feedback / learning

    def set_review(self, item_id: int, review: str, note: str | None = None):
        with self.tx() as c:
            c.execute("UPDATE items SET review=?, review_note=? WHERE id=?", (review, note, item_id))

    def set_manual_price(self, item_id: int, price, currency=None) -> None:
        """A price you typed in yourself (for shops that block automatic checks)."""
        with self.tx() as c:
            c.execute("UPDATE items SET manual=1, pending_price=NULL WHERE id=?", (item_id,))
        self.record_check(item_id, price=price, currency=currency, method="typed by you")

    def hold_price(self, item_id: int, price, note: str) -> None:
        """Keep the current price; park a doubtful new reading until the user decides."""
        t = now()
        with self.tx() as c:
            row = c.execute("SELECT interval_minutes FROM items WHERE id=?", (item_id,)).fetchone()
            c.execute("""UPDATE items SET pending_price=?, review='suspect', review_note=?, last_error=NULL,
                         last_checked_at=?, next_check_at=? WHERE id=?""",
                      (_s(price), note[:400], t, t + (row["interval_minutes"] if row else 60) * 60, item_id))

    def resolve_pending(self, item_id: int, accept: bool) -> None:
        item = self.get_item(item_id)
        if not item or item["pending_price"] is None:
            return
        if accept:
            self.record_check(item_id, price=item["pending_price"], currency=item["currency"],
                              method="accepted by you")
        with self.tx() as c:
            c.execute("UPDATE items SET pending_price=NULL, review='ok', review_note=NULL WHERE id=?", (item_id,))

    def set_url(self, item_id: int, url: str):
        with self.tx() as c:
            c.execute("UPDATE items SET url=?, next_check_at=0 WHERE id=?", (url, item_id))

    def record_feedback(self, item, kind: str, note: str | None, domain: str):
        with self.tx() as c:
            c.execute("INSERT INTO feedback(item_id,parent_id,domain,kind,note,created_at) VALUES(?,?,?,?,?,?)",
                      (item["id"], item["parent_id"], domain, kind, note, now()))

    def reject_alternative(self, item) -> None:
        """'Not the same product': remove it and never let the agent add that link again."""
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO rejected(parent_id,url,created_at) VALUES(?,?,?)",
                      (item["parent_id"], item["url"], now()))
            c.execute("DELETE FROM skipped WHERE parent_id=? AND url=?", (item["parent_id"], item["url"]))
            c.execute("DELETE FROM items WHERE id=?", (item["id"],))

    def record_skipped(self, parent_id, url, title, price, currency, reason):
        with self.tx() as c:
            c.execute("""INSERT INTO skipped(parent_id,url,title,price,currency,reason,checked_at)
                         VALUES(?,?,?,?,?,?,?) ON CONFLICT(parent_id,url) DO UPDATE SET
                         title=excluded.title, price=excluded.price, currency=excluded.currency,
                         reason=excluded.reason, checked_at=excluded.checked_at""",
                      (parent_id, url, title, _s(price), currency, reason[:200], now()))

    def skipped_for(self, parent_id: int):
        """Skipped shops that had a price (the ones worth offering 'Add anyway' for), cheapest first."""
        return self.q("""SELECT * FROM skipped WHERE parent_id=? AND price IS NOT NULL
                         AND url NOT IN (SELECT url FROM items WHERE parent_id=?)
                         ORDER BY CAST(price AS REAL)""", (parent_id, parent_id))

    def pop_skipped(self, parent_id: int, url: str):
        row = self.one("SELECT * FROM skipped WHERE parent_id=? AND url=?", (parent_id, url))
        with self.tx() as c:
            c.execute("DELETE FROM skipped WHERE parent_id=? AND url=?", (parent_id, url))
        return row

    def rejected_urls(self, parent_id: int) -> set[str]:
        return {r["url"] for r in self.q("SELECT url FROM rejected WHERE parent_id=?", (parent_id,))}

    def advice_for(self, domain: str):
        return self.one("SELECT * FROM shop_advice WHERE domain=?", (domain,))

    def all_advice(self):
        return self.q("SELECT * FROM shop_advice ORDER BY domain")

    def add_advice(self, domain: str, note: str) -> None:
        """Append a note to a shop's advice (newest last, capped so prompts stay small)."""
        note = " ".join(note.split())[:300]
        if not note:
            return
        row = self.advice_for(domain)
        notes = [n for n in ((row["advice"] or "").split("\n") if row else []) if n and n != note]
        merged = "\n".join((notes + [note])[-5:])
        with self.tx() as c:
            c.execute("""INSERT INTO shop_advice(domain,advice,updated_at) VALUES(?,?,?)
                         ON CONFLICT(domain) DO UPDATE SET advice=excluded.advice, updated_at=excluded.updated_at""",
                      (domain, merged, now()))

    def set_param_rule(self, domain: str, params: str) -> None:
        with self.tx() as c:
            c.execute("""INSERT INTO shop_advice(domain,add_params,updated_at) VALUES(?,?,?)
                         ON CONFLICT(domain) DO UPDATE SET add_params=excluded.add_params, updated_at=excluded.updated_at""",
                      (domain, params, now()))

    # ------------------------------------------------------------------ sessions
    def add_session(self, id_hash: str, token_fp: str, label: str, ttl: int) -> None:
        t = now()
        with self.tx() as c:
            c.execute("DELETE FROM sessions WHERE expires_at < ?", (t,))
            c.execute("INSERT INTO sessions(id_hash, token_fp, label, created_at, last_seen, expires_at) "
                      "VALUES (?,?,?,?,?,?)", (id_hash, token_fp, label[:80], t, t, t + ttl))

    def session_valid(self, id_hash: str, token_fp: str) -> bool:
        t = now()
        with self.tx() as c:
            row = c.execute("SELECT token_fp, last_seen FROM sessions WHERE id_hash=? AND expires_at > ?",
                            (id_hash, t)).fetchone()
            if not row or row["token_fp"] != token_fp:
                return False
            if t - row["last_seen"] > 300:   # don't write on every request
                c.execute("UPDATE sessions SET last_seen=? WHERE id_hash=?", (t, id_hash))
        return True

    def sessions(self, token_fp: str) -> list:
        with self.tx() as c:
            return c.execute("SELECT id_hash, label, created_at, last_seen FROM sessions "
                             "WHERE token_fp=? AND expires_at > ? ORDER BY last_seen DESC",
                             (token_fp, now())).fetchall()

    def end_session(self, id_hash: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM sessions WHERE id_hash=?", (id_hash,))

    def end_all_sessions(self) -> int:
        with self.tx() as c:
            return c.execute("DELETE FROM sessions").rowcount

    # ------------------------------------------------------------------ review queue
    def to_review(self) -> list:
        """Other shops waiting for your decision, with the product they were found for."""
        return self.q("""SELECT a.*, p.title AS parent_title, p.url AS parent_url,
                                p.current_price AS parent_price, p.currency AS parent_currency
                         FROM items a JOIN items p ON p.id = a.parent_id
                         WHERE a.active=1 AND a.review IN ('suggested','suspect')
                         ORDER BY a.created_at DESC""")

    def review_count(self) -> int:
        return self.q("SELECT COUNT(*) FROM items WHERE active=1 AND parent_id IS NOT NULL "
                      "AND review IN ('suggested','suspect')")[0][0]

    def clear_advice(self, domain: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM shop_advice WHERE domain=?", (domain,))

    def refresh_all(self) -> int:
        """Make every active listing (products and alternatives) due now."""
        with self.tx() as c:
            return c.execute("UPDATE items SET next_check_at=0 WHERE active=1 AND manual=0").rowcount

    def pending_count(self) -> int:
        row = self.one("SELECT COUNT(*) AS n FROM items WHERE active=1 AND manual=0 AND next_check_at<=?", (now(),))
        return row["n"] if row else 0

    def delete_item(self, item_id: int):
        with self.tx() as c:
            c.execute("DELETE FROM items WHERE id=?", (item_id,))

    # ---------------------------------------------------------------- agent runs

    def start_run(self, item_id: int) -> int:
        with self.tx() as c:
            return c.execute("INSERT INTO agent_runs(item_id,started_at,status) VALUES(?,?,'running')",
                             (item_id, now())).lastrowid

    def finish_run(self, run_id: int, status: str, summary: str):
        with self.tx() as c:
            c.execute("UPDATE agent_runs SET finished_at=?, status=?, summary=? WHERE id=?",
                      (now(), status, summary[:2000], run_id))

    def last_run(self, item_id: int):
        return self.one("SELECT * FROM agent_runs WHERE item_id=? ORDER BY id DESC LIMIT 1", (item_id,))


def _s(v):
    return None if v is None else str(Decimal(str(v)))


def _b(v):
    return None if v is None else int(bool(v))
