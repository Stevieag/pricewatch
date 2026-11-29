# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""CLI:  python -m pricewatch [start | stop [--all] | status | autostart on|off | serve | check URL |
                             check-all [--no-fair] | doctor | find-better [ID] | config | gen-token]"""
from __future__ import annotations

import argparse
import json
import logging
import secrets
import sys
from pathlib import Path

from .agent import PriceAgent
from .config import load_settings, validate_settings
from .db import DB
from .fair import FairRunner
from .monitor import Scheduler, fetch_price


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pricewatch")
    sub = ap.add_subparsers(dest="cmd")
    st = sub.add_parser("start", help="start everything (SearXNG, Ollama, PriceWatch) in the background")
    st.add_argument("--no-browser", action="store_true", help="don't open the browser")
    rs = sub.add_parser("restart", help="stop and start PriceWatch (use after updating the code)")
    rs.add_argument("--no-browser", action="store_true", help="don't open the browser")
    rf = sub.add_parser("refresh", help="after an update: restart, re-check every price, Fair Price, "
                                        "then search other shops")
    rf.add_argument("id", nargs="?", type=int, help="one product id (default: everything)")
    rf.add_argument("--no-restart", action="store_true", help="don't restart PriceWatch first")
    rf.add_argument("--no-fair", action="store_true", help="skip the Fair Price check")
    rf.add_argument("--no-search", action="store_true", help="skip searching other shops (much faster)")
    sp = sub.add_parser("stop", help="stop PriceWatch and SearXNG")
    sp.add_argument("--all", action="store_true", help="also quit Ollama and Docker Desktop")
    sub.add_parser("status", help="show what's running")
    au = sub.add_parser("autostart", help="start everything automatically when you log in (macOS)")
    au.add_argument("action", choices=["on", "off", "status"])
    sv = sub.add_parser("serve", help="run the web UI + scheduler in this window (Ctrl+C to stop)")
    sv.add_argument("--log-file", help="write the log here, one file per day, kept 14 days")
    bk = sub.add_parser("backup", help="save a copy of your database (safe while running)")
    bk.add_argument("path", nargs="?", help="where to save it (default: the backups folder)")
    rt = sub.add_parser("restore", help="replace your database with a backup (asks first)")
    rt.add_argument("file", help="the backup file to restore")
    rt.add_argument("--yes", action="store_true", help="don't ask (for scripts)")
    sub.add_parser("gen-token", help="print a random access token for PW_ACCESS_TOKEN")
    sub.add_parser("set-token", help="create a new access token and save it in your env file")
    sub.add_parser("config", help="show effective config (secrets are never printed)")
    c = sub.add_parser("check", help="fetch one URL and print the extracted price")
    c.add_argument("url")
    c.add_argument("--as", dest="persona", metavar="DEVICE",
                   help="visit as a Fair Price profile: android, iphone, windows, mac, linux")
    ca = sub.add_parser("check-all", help="re-check every product in your database now")
    ca.add_argument("id", nargs="?", type=int, help="one product id and its other shops (default: all)")
    ca.add_argument("--no-fair", action="store_true", help="skip the Fair Price check (faster)")
    sub.add_parser("doctor", help="check the AI search setup (Ollama, SearXNG, browser)")
    fb = sub.add_parser("find-better", help="run the AI price search on your products")
    fb.add_argument("id", nargs="?", type=int, help="one product id (default: all products)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format=LOG_FORMAT)
    if args.cmd == "serve" and args.log_file:
        setup_file_logging(Path(args.log_file))

    if args.cmd == "set-token":
        return set_token()
    if args.cmd == "gen-token":
        print(secrets.token_urlsafe(32))
        return 0

    s = load_settings()
    from .fetcher import configure as configure_fetching
    configure_fetching(s)
    if args.cmd == "backup":
        return backup(s, args.path)
    if args.cmd == "restore":
        return restore(s, args.file, args.yes)
    if args.cmd == "config":
        print(json.dumps(s.public_summary(), indent=2))
        return 0
    if args.cmd == "check":
        from .fetcher import FetchError
        if args.persona:
            from . import fair
            pick = {"android": "android-chrome", "iphone": "iphone-safari", "windows": "desktop-win-en",
                    "mac": "mac-safari-en", "linux": "linux-firefox-de"}.get(args.persona.lower())
            persona = next((p for p in fair.PERSONAS if p["id"] == pick), None)
            if not persona:
                print("--as must be one of: android, iphone, windows, mac, linux", file=sys.stderr)
                return 2
            s.user_agent = persona["ua"]
            s.browser_fetch = "never"  # a real browser can't honestly pretend to be another device
            print(f"Visiting as: {persona['label']} (plain request, no cookies)", file=sys.stderr)
        try:
            ex, final = fetch_price(s, args.url)
        except FetchError as e:
            print(f"Couldn't read that page: {e}", file=sys.stderr)
            return 1
        print(json.dumps({"url": final, "title": ex.title, "price": str(ex.price) if ex.price is not None else None,
                          "currency": ex.currency, "method": ex.method, "reliable": ex.reliable,
                          "found_in": ex.context, "in_stock": ex.in_stock}, indent=2, ensure_ascii=False))
        return 0

    if args.cmd in ("restart", "refresh"):
        from . import service
        if not (args.cmd == "refresh" and args.no_restart):
            print("Restarting PriceWatch so it runs the current code…")
            service.stop_server(s)   # SearXNG and Ollama keep running
            problems = validate_settings(s)
            if problems:
                for p in problems:
                    print(f"[pricewatch] {p}", file=sys.stderr)
                return 2
            code = service.start(s, open_browser=args.cmd == "restart" and not args.no_browser)
            if code or args.cmd == "restart":
                return code
        print()
        code = check_all(s, fair_check=not args.no_fair, item_id=args.id)
        if not args.no_search:
            print("\nSearching other shops (your size/option is used at each shop)…\n")
            code = find_better(s, args.id) or code
        return code
    if args.cmd in ("start", "stop", "status", "autostart"):
        from . import service
        if args.cmd == "autostart":
            return service.autostart(s, args.action)
        if args.cmd == "status":
            code = service.status(s)
            if service.IS_MAC:
                service.autostart(s, "status")
            return code
        if args.cmd == "stop":
            return service.stop(s, everything=args.all)
        problems = validate_settings(s)
        if problems:
            for p in problems:
                print(f"[pricewatch] {p}", file=sys.stderr)
            return 2
        return service.start(s, open_browser=not args.no_browser)
    if args.cmd == "check-all":
        return check_all(s, fair_check=not args.no_fair, item_id=args.id)
    if args.cmd == "doctor":
        return doctor(s)
    if args.cmd == "find-better":
        return find_better(s, args.id)

    problems = validate_settings(s)
    if problems:
        for p in problems:
            print(f"[pricewatch] {p}", file=sys.stderr)
        return 2

    from .web import serve
    db = DB(s.db_path)
    agent = PriceAgent(s, db)
    fair = FairRunner(s, db)
    sched = Scheduler(s, db, agent_runner=agent.run_in_background, fair_runner=fair.run_in_background)
    sched.start()
    httpd = serve(s, db, agent, fair)
    import signal

    def _graceful(*_):  # `pricewatch stop` sends SIGTERM: shut down like Ctrl+C
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _graceful)
    if hasattr(signal, "SIGBREAK"):          # Windows: `pricewatch stop` sends Ctrl+Break
        signal.signal(signal.SIGBREAK, _graceful)
    print(f"PriceWatch running at http://{s.host}:{s.port}  (data: {s.data_dir})", flush=True)
    if s.env_file is None:
        print("No env file found - using defaults. Copy .env.example to ~/.config/pricewatch/pricewatch.env")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sched.stop()
        httpd.server_close()
    return 0


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_DAYS = 14


class _ToLog:
    """Sends print() output and crash tracebacks into the log, one line per entry."""

    def __init__(self, logger: logging.Logger, level: int):
        self.logger, self.level, self.buf = logger, level, ""

    def write(self, text: str) -> int:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                self.logger.log(self.level, line.rstrip())
        return len(text)

    def flush(self) -> None:
        pass


def setup_file_logging(path: Path) -> None:
    """One log file per day (pricewatch.log, then pricewatch.log.YYYY-MM-DD), kept 14 days,
    readable only by you. print() output and tracebacks go there too."""
    import logging.handlers
    import os

    class PrivateHandler(logging.handlers.TimedRotatingFileHandler):
        def _open(self):
            stream = super()._open()
            try:
                os.chmod(self.baseFilename, 0o600)
            except OSError:
                pass
            return stream

    path.parent.mkdir(parents=True, exist_ok=True)
    handler = PrivateHandler(str(path), when="midnight", backupCount=LOG_DAYS, encoding="utf-8")
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    sys.stdout = _ToLog(logging.getLogger("pricewatch.out"), logging.INFO)
    sys.stderr = _ToLog(logging.getLogger("pricewatch.err"), logging.ERROR)


def backup(s, path: str | None) -> int:
    from .db import DB, backup_path
    if not s.db_path.exists():
        print(f"No database yet at {s.db_path}.")
        return 1
    dest = Path(path).expanduser() if path else backup_path(s.db_path, "manual")
    if dest.exists():
        print(f"{dest} already exists; choose another name.")
        return 1
    DB(s.db_path).backup_to(dest)
    print(f"Saved a copy of your database to {dest} (readable only by you).")
    return 0


def restore(s, file: str, yes: bool = False) -> int:
    """Check the backup, stop PriceWatch, keep a copy of the current database, then restore."""
    import sqlite3

    from . import service
    from .db import DB, backup_path
    src = Path(file).expanduser()
    try:
        con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok" and con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='items'").fetchone()
        con.close()
    except sqlite3.Error:
        ok = False
    if not src.is_file() or not ok:
        print(f"{src} isn't a PriceWatch backup (or it's damaged). Nothing was changed.")
        return 1
    if not yes:
        answer = input(f"Replace your database with {src.name}? PriceWatch will stop. Type yes: ")
        if answer.strip().lower() != "yes":
            print("Nothing was changed.")
            return 1
    service.stop_server(s)
    if s.db_path.exists():
        kept = DB(s.db_path).backup_to(backup_path(s.db_path, "before-restore"))
        print(f"Kept a copy of the current database: {kept}")
    src_con, dst_con = sqlite3.connect(str(src)), sqlite3.connect(str(s.db_path))
    try:
        src_con.backup(dst_con)
    finally:
        src_con.close()
        dst_con.close()
    DB(s.db_path)   # upgrades an older backup to this version
    print("Restored. Start PriceWatch again with: python3 -m pricewatch start")
    return 0


def set_token() -> int:
    """Generate an access token, write it into the env file (creating the file if needed),
    verify it was saved, and only then show it. Works the same on macOS and Linux."""
    import os
    import tempfile

    from .config import default_env_file, load_settings, parse_env_file
    path = load_settings().env_file or default_env_file()
    if path.name == ".env" and path.parent == __import__("pathlib").Path.cwd():
        print(f"Your config is in {path}, inside a project folder. Move it to "
              f"{default_env_file()} first (see SECURITY.md).", file=sys.stderr)
        return 2
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else \
        ["# PriceWatch settings (kept outside the repository). See .env.example for all options."]
    replaced = False
    for i, line in enumerate(lines):
        if line.strip().removeprefix("export ").lstrip().startswith("PW_ACCESS_TOKEN="):
            lines[i] = f"PW_ACCESS_TOKEN={token}"
            replaced = True
    if not replaced:
        lines.append(f"PW_ACCESS_TOKEN={token}")
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".pricewatch-env-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)                       # atomic: never a half-written config
    if parse_env_file(path).get("PW_ACCESS_TOKEN") != token:
        print(f"Couldn't save the token in {path}. Nothing was changed for sign-in.", file=sys.stderr)
        return 1
    ended = 0
    try:   # the old token's sessions already stop working; remove them too
        from .db import DB
        ended = DB(load_settings().db_path).end_all_sessions()
    except Exception:  # noqa: BLE001 - no database yet is fine
        pass
    import logging
    logging.getLogger("pricewatch.security").warning("event=token_changed sessions_ended=%s", ended)
    print(f"{'Replaced' if replaced else 'Saved'} the access token in {path} (readable only by you).")
    print("Every signed-in device has been signed out.\n")
    print(f"  {token}\n")
    print("Keep it in your password manager; you'll use it to sign in from other devices.")
    print("Restart PriceWatch to use it:  python3 -m pricewatch stop && python3 -m pricewatch start")
    return 0


def lan_address() -> str | None:
    """This computer's address on the local network (no packet is sent)."""
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
        try:
            u.connect(("192.0.2.1", 9))   # documentation address: only picks the route
            ip = u.getsockname()[0]
        except OSError:
            return None
    return None if ip.startswith("127.") else ip


def reachable(host: str, port: int) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def doctor(s) -> int:
    """Check every moving part of the AI price search, with a fix for each failure."""
    import json as _json
    import urllib.request

    from .agent import LLM, AgentError, searxng_search
    from .fetcher import find_browser

    results = []

    def step(name, ok, detail="", fix=""):
        results.append(ok)
        print(f"  {'PASS' if ok else 'FAIL'}  {name}{'  - ' + detail if detail else ''}")
        if not ok and fix:
            print(f"        fix: {fix}")

    import platform

    from . import __version__
    from .db import SCHEMA_VERSION
    print(f"PriceWatch doctor  (version {__version__}, database schema {SCHEMA_VERSION}, "
          f"Python {platform.python_version()})\n")
    step("Config file found", s.env_file is not None, str(s.env_file or ""),
         "cp .env.example ~/.config/pricewatch/pricewatch.env && chmod 600 ~/.config/pricewatch/pricewatch.env")
    step("Search switched on", s.search_provider == "searxng", f"PW_SEARCH_PROVIDER={s.search_provider}",
         "set PW_SEARCH_PROVIDER=searxng in ~/.config/pricewatch/pricewatch.env")
    step("AI matching switched on", s.llm_provider != "none", f"PW_LLM_PROVIDER={s.llm_provider}",
         "set PW_LLM_PROVIDER=ollama (optional: without it a strict heuristic is used)")

    if s.llm_provider == "ollama":
        try:
            with urllib.request.urlopen(f"{s.llm_base_url}/api/tags", timeout=5) as r:
                names = [m.get("name", "") for m in _json.loads(r.read().decode()).get("models", [])]
            step("Ollama running", True, s.llm_base_url)
            have = any(n == s.llm_model or n.split(":")[0] == s.llm_model or n == s.llm_model + ":latest"
                       for n in names)
            step(f"Model {s.llm_model} downloaded", have, ", ".join(names[:5]) or "no models",
                 f"ollama pull {s.llm_model}")
            if have:
                import time
                t = time.time()
                try:
                    out = LLM(s).json('Reply with exactly this JSON: {"ok": true}')
                    step("Model answers in JSON", out.get("ok") is True, f"{time.time() - t:.1f}s")
                except AgentError as e:
                    step("Model answers in JSON", False, str(e))
        except Exception as e:  # noqa: BLE001
            step("Ollama running", False, f"{type(e).__name__} at {s.llm_base_url}",
                 "open the Ollama app (or run: ollama serve)")

    if s.search_provider == "searxng":
        try:
            urls = searxng_search(s, "apple ipad mini", 5)
            step("SearXNG search works", bool(urls), f"{len(urls)} results from {s.searxng_url}",
                 "check the SearXNG engines; try again in a minute")
        except AgentError as e:
            step("SearXNG search works", False, str(e),
                 "open Docker Desktop, then: docker compose --profile search up -d searxng")

    b = find_browser(s.browser_path)
    step("Browser for blocked shops", bool(b), b or "none", "install Firefox or Chrome")

    lan = lan_address()
    for name, port, fix in (("Ollama", 11434, "quit Ollama, unset OLLAMA_HOST (or set it to 127.0.0.1), restart it"),
                            ("SearXNG", 8888, "in docker-compose.yml publish it as 127.0.0.1:8888:8080")):
        exposed = bool(lan) and reachable(lan, port)
        step(f"{name} hidden from other devices", not exposed,
             f"answers on {lan}:{port}" if exposed else "", fix)
    if s.upstream_proxy:
        print("  NOTE  PW_UPSTREAM_PROXY is set: that proxy looks up shop addresses, so blocking of "
              "private/local addresses now relies on it.")
    ok = all(results)
    print(f"\n{'All good - try: python3 -m pricewatch find-better' if ok else 'Fix the FAIL lines above, then run doctor again.'}")
    return 0 if ok else 1


def find_better(s, item_id=None) -> int:
    """Run the v2 agent now, in the foreground, and print what it found."""
    import time

    from decimal import Decimal

    from .agent import AgentError, PriceAgent
    from .util import domain_of, fmt_price

    if not s.db_path.exists():
        print("No database yet. Add products with: python3 -m pricewatch serve")
        return 1
    db = DB(s.db_path)
    agent = PriceAgent(s, db)
    if not agent.available:
        print(agent.status_text() + "\nRun: python3 -m pricewatch doctor")
        return 1
    items = ([db.get_item(item_id)] if item_id else
             db.q("SELECT * FROM items WHERE parent_id IS NULL AND active=1 ORDER BY id"))
    items = [i for i in items if i]
    if not items:
        print("No matching products.")
        return 1
    print(f"{agent.status_text()}\n")
    failed = 0
    for it in items:
        name = (it["title"] or domain_of(it["url"]))[:60]
        print(f"[{it['id']}] {name} - {fmt_price(it['current_price'], it['currency'])} at {domain_of(it['url'])}")
        t = time.time()
        try:
            summary = agent.run(it["id"])
            for line in summary.splitlines():
                print("    " + line)
        except AgentError as e:
            failed += 1
            print(f"    FAILED: {e}")
        alts = db.alternatives(it["id"])
        for a in alts:
            if a["review"] == "suggested":
                print(f"    suggested: {domain_of(a['url'])} at {fmt_price(a['current_price'], a['currency'])} - "
                      f"not counted until you accept it on the Review page\n      link: {a['url']}")
            if a["review"] in ("suspect", "wrong"):
                print(f"    ⚠ please check {domain_of(a['url'])} at {fmt_price(a['current_price'], a['currency'])}: "
                      f"{a['review_note'] or 'flagged'}\n      {a['url']}\n"
                      f"      (confirm or correct it under 'Feedback for the AI' on the product page)")
        if alts:
            best = min((a for a in alts if a["current_price"] and a["review"] in ("ok", "confirmed")),
                       key=lambda a: float(a["current_price"]), default=None)
            if best:
                cheaper = it["current_price"] and float(best["current_price"]) < float(it["current_price"])
                flag = ""
                if cheaper:
                    saving = Decimal(it["current_price"]) - Decimal(best["current_price"])
                    pct = saving / Decimal(it["current_price"]) * 100
                    flag = f"  ⚑ CHEAPER by {fmt_price(saving, best['currency'])} ({pct:.0f}%)"
                    if sys.stdout.isatty():
                        flag = f"\033[1;32m{flag}\033[0m"   # bold green in a terminal
                print(f"    best elsewhere: {fmt_price(best['current_price'], best['currency'])} at "
                      f"{domain_of(best['url'])}{flag}")
                print(f"    link: {best['url']}")
        print(f"    ({time.time() - t:.0f}s)\n")
    return 0 if not failed else 1


def check_all(s, fair_check: bool = True, item_id=None) -> int:
    """Re-check every item (and every alternative) in the real database, then Fair Price."""
    import time
    from decimal import Decimal

    from . import fair, fetcher
    from .monitor import check_item
    fetcher.ON_WAIT = lambda shop, secs: print(f"  waiting {secs:.0f}s for {shop} (one request at a time per shop)")
    from .util import domain_of, fmt_price

    if not s.db_path.exists():
        print(f"No database yet at {s.db_path}. Add products with: python3 -m pricewatch serve")
        return 1
    db = DB(s.db_path)
    typed = db.one("SELECT COUNT(*) AS n FROM items WHERE manual=1")["n"]
    items = db.q("SELECT * FROM items WHERE manual=0 ORDER BY IFNULL(parent_id, id), parent_id IS NOT NULL, id")
    if item_id:
        items = [i for i in items if item_id in (i["id"], i["parent_id"])]
    if typed:
        print(f"Skipping {typed} price(s) you type in yourself (shops that block automatic checks).")
    if not items:
        print("Your database has no products yet. Add some with: python3 -m pricewatch serve")
        return 1
    tops = [i for i in items if i["parent_id"] is None]
    print(f"Checking {len(items)} listing(s) across {len(tops)} product(s) in {s.db_path}\n")
    ok = failed = 0
    for it in items:
        before = it["current_price"]
        t = time.time()
        try:
            check_item(s, db, it)
        except Exception as e:   # one odd shop page must not stop the whole run
            logging.getLogger("pricewatch").exception("check %s crashed", it["id"])
            db.record_check(it["id"], error=f"Internal error while checking ({type(e).__name__}).")
        now_it = db.get_item(it["id"])
        name = (now_it["title"] or domain_of(now_it["url"]))[:48]
        prefix = "  " if it["parent_id"] is None else "    ↳ "
        if now_it["last_error"]:
            failed += 1
            print(f"{prefix}FAIL  {name}  [{domain_of(now_it['url'])}]  {now_it['last_error']}")
            continue
        ok += 1
        change = ""
        if before and now_it["current_price"] and Decimal(before) != Decimal(now_it["current_price"]):
            d = Decimal(now_it["current_price"]) - Decimal(before)
            change = f"  ({'▲' if d > 0 else '▼'} {fmt_price(abs(d), now_it['currency'])} since last check)"
        print(f"{prefix}OK    {name}  [{domain_of(now_it['url'])}]  "
              f"{fmt_price(now_it['current_price'], now_it['currency'])}  via {now_it['extract_method']}"
              f"  {time.time() - t:.0f}s{change}")

    if fair_check:
        print(f"\nFair Price ({len(tops)} product(s); this is the slow part)")
        for it in tops:
            fair.run_personas(s, db, it["id"])
            rep = fair.report(s, db, it["id"])
            name = (it["title"] or domain_of(it["url"]))[:48]
            print(f"\n  {name}")
            print(f"    fair price {fmt_price(rep.fair_price, it['currency'])} · anonymous now "
                  f"{fmt_price(rep.baseline, it['currency'])}"
                  + (f" · you saw {fmt_price(rep.seen, it['currency'])}" if rep.seen is not None else ""))
            for v in rep.verdicts:
                mark = {"good": "✓", "warn": "⚠", "bad": "✕"}.get(v.level, "ℹ")
                print(f"    {mark} {v.title}: {v.detail}")
            if rep.cheapest_when:
                print(f"    ⏱ {rep.cheapest_when}")

    print(f"\n{ok} listing(s) checked OK, {failed} failed.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
