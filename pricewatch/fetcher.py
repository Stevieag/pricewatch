# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Stevieag and PriceWatch contributors
"""Safe HTTP fetching.

Every outbound request to a *product page* goes through ``safe_get``, which:
  * allows only http/https,
  * refuses hosts that resolve to private / loopback / link-local / reserved
    addresses (SSRF guard - an AI-suggested or shared link can't make the app
    poke your router, NAS or other localhost services), looking each host up once and
    connecting to exactly the checked address (guard.py), so DNS rebinding can't slip past,
  * ignores proxy environment variables; PW_UPSTREAM_PROXY opts in to one (the proxy then
    does the DNS lookup, so the address check relies on it),
  * re-checks every redirect hop,
  * caps response size and time,
  * sends no cookies and no credentials.
"""
from __future__ import annotations

import contextlib
import ipaddress
import re
import threading
import time
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

from .guard import GuardError, GuardProxy, PinnedHTTPHandler, PinnedHTTPSHandler, resolve_public

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5


class FetchError(Exception):
    pass


@dataclass
class FetchResult:
    url: str
    status: int
    content_type: str
    text: str
    etag: str = ""            # validators for "has this changed?" requests next time
    last_modified: str = ""


# ------------------------------------------------------------------ politeness, per shop
#
# One request at a time per shop, at least PW_SHOP_MIN_GAP_SECONDS apart (checks, the agent
# and Fair Price share this). A 429/503 answer makes PriceWatch wait as long as the shop asks
# (Retry-After), else back off exponentially; the next request to that shop fails fast with
# a friendly message instead of hammering it. Kept in memory: a restart starts fresh.

def shop_key(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        from email.utils import parsedate_to_datetime
        return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


class ShopLimiter:
    MAX_BACKOFF = 3600.0

    def __init__(self, min_gap: float = 0.0, clock=time.monotonic, sleep=time.sleep):
        self.min_gap, self.clock, self.sleep = min_gap, clock, sleep
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._last: dict[str, float] = {}
        self._until: dict[str, float] = {}
        self._fails: dict[str, int] = {}

    def _lock(self, key: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())

    def busy_for(self, url: str) -> float:
        return max(0.0, self._until.get(shop_key(url), 0.0) - self.clock())

    @contextlib.contextmanager
    def slot(self, url: str):
        key = shop_key(url)
        if key in ("127.0.0.1", "localhost", "::1", "[::1]"):
            yield            # this computer (only reachable in tests): not a shop to be polite to
            return
        with self._lock(key):
            wait = self.busy_for(url)
            if wait > 0:
                mins = max(1, int(wait // 60) + (1 if wait % 60 else 0))
                raise FetchError(f"{key} asked PriceWatch to slow down; it will try again in about "
                                 f"{mins} minute{'s' if mins != 1 else ''}.")
            gap = self._last.get(key, -1e18) + self.min_gap - self.clock()
            if gap > 0:
                if ON_WAIT and gap >= 2:
                    ON_WAIT(key, gap)
                self.sleep(gap)
            try:
                yield
            finally:
                self._last[key] = self.clock()

    def slow_down(self, url: str, retry_after: str | None = None) -> None:
        key = shop_key(url)
        n = self._fails.get(key, 0) + 1
        self._fails[key] = n
        asked = _retry_after(retry_after)
        delay = asked if asked is not None else 60.0 * 2 ** (n - 1)
        self._until[key] = self.clock() + min(self.MAX_BACKOFF, max(30.0, delay))

    def ok(self, url: str) -> None:
        key = shop_key(url)
        self._fails.pop(key, None)
        self._until.pop(key, None)


LIMITER = ShopLimiter()
ON_WAIT = None   # callback(shop, seconds) set by the CLI to show "waiting for <shop>…"

# Green: remember for a week which shops only answer a real browser, so a plain request
# that is bound to fail isn't sent first every time. Plus simple daily counters.
NEEDS_BROWSER_DAYS = 7
_needs_browser: dict[str, float] = {}
STATS: dict[str, dict[str, int]] = {}


def count(event: str) -> None:
    day = time.strftime("%Y-%m-%d")
    for old in [d for d in STATS if d != day][:-6]:   # keep about a week
        STATS.pop(old, None)
    STATS.setdefault(day, {}).setdefault(event, 0)
    STATS[day][event] += 1


def needs_browser(url: str) -> bool:
    return _needs_browser.get(shop_key(url), 0) > time.time()


def remember_needs_browser(url: str, yes: bool = True) -> None:
    if yes:
        _needs_browser[shop_key(url)] = time.time() + NEEDS_BROWSER_DAYS * 86400
    else:
        _needs_browser.pop(shop_key(url), None)


UPSTREAM_PROXY = ""   # set by configure(); empty = connect directly, ignoring env proxies


def configure(settings) -> None:
    """Apply process-wide fetch settings (called once at start-up)."""
    global UPSTREAM_PROXY
    proxy = getattr(settings, "upstream_proxy", None)
    UPSTREAM_PROXY = proxy.reveal() if proxy else ""
    LIMITER.min_gap = float(getattr(settings, "shop_min_gap_seconds", 0) or 0)


def check_url_allowed(url: str, allow_private: bool = False, allow_hosts: tuple = ()) -> None:
    """Early, friendly refusal. The real enforcement is at connect time (guard.py)."""
    p = urlsplit(url)
    if p.scheme not in {"http", "https"}:
        raise FetchError("Only http(s) URLs can be fetched.")
    if not p.hostname:
        raise FetchError("URL has no host.")
    if p.username or p.password:
        raise FetchError("URLs with embedded credentials are refused.")
    try:
        resolve_public(p.hostname, p.port or (443 if p.scheme == "https" else 80), allow_private, allow_hosts)
    except GuardError as e:
        raise FetchError(str(e).replace("connect to", "fetch")) from None


def _opener(allow_private: bool, allow_hosts: tuple):
    ctx = ssl.create_default_context()
    if UPSTREAM_PROXY:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": UPSTREAM_PROXY, "https": UPSTREAM_PROXY}),
            _NoRedirect, urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect,
        PinnedHTTPHandler(allow_private, allow_hosts), PinnedHTTPSHandler(ctx, allow_private, allow_hosts))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # we follow redirects manually so each hop is re-checked


def safe_get(url: str, *, user_agent: str, timeout: int = 20,
             allow_private: bool = False, accept_language: str = "en-GB,en;q=0.9",
             form: dict | None = None, allow_hosts: tuple = (),
             validators: tuple[str, str] | None = None) -> FetchResult:
    """GET a page (or POST `form`, for a shop's own price lookup), with the SSRF guard on every
    hop. A POST is never re-sent to a redirect target."""
    check_url_allowed(url, allow_private, allow_hosts)
    with LIMITER.slot(url):
        count("fetches")
        res = _safe_get(url, user_agent, timeout, allow_private, accept_language, form,
                        tuple(allow_hosts), validators)
    LIMITER.ok(url)
    return res


_robots: dict[str, tuple[float, object]] = {}
ROBOTS_TTL = 86400


def robots_allows(url: str, *, user_agent: str, timeout: int = 10, allow_private: bool = False,
                  allow_hosts: tuple = ()) -> bool:
    """Does the shop's robots.txt allow automated visits to this page? Used for shops the
    agent finds itself (links the user adds are like visiting them, so they're exempt).
    Fetched through the same guard, cached a day per shop; no robots.txt means allowed."""
    import urllib.robotparser
    p = urlsplit(url)
    origin = f"{p.scheme}://{p.netloc}"
    hit = _robots.get(origin)
    if hit and hit[0] > time.time():
        rp = hit[1]
    else:
        rp = urllib.robotparser.RobotFileParser()
        try:
            res = safe_get(origin + "/robots.txt", user_agent=user_agent, timeout=timeout,
                           allow_private=allow_private, allow_hosts=allow_hosts)
            rp.parse(res.text.splitlines() if "html" not in res.content_type else [])
        except FetchError:
            rp.parse([])          # unreachable or missing: nothing is disallowed
        _robots[origin] = (time.time() + ROBOTS_TTL, rp)
    return rp.can_fetch("PriceWatch", url)


def _safe_get(url, user_agent, timeout, allow_private, accept_language, form, allow_hosts,
              validators) -> FetchResult:
    opener = _opener(allow_private, allow_hosts)
    deadline = time.monotonic() + timeout      # one deadline for every hop and the body
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        check_url_allowed(current, allow_private, allow_hosts)
        left = deadline - time.monotonic()
        if left <= 0:
            raise FetchError("The shop took too long to answer.")
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        headers = {
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Upgrade-Insecure-Requests": "1",
            "Accept-Language": accept_language,
        }
        if validators and form is None and current == url:
            etag, modified = validators
            if etag:
                headers["If-None-Match"] = etag
            if modified:
                headers["If-Modified-Since"] = modified
        req = urllib.request.Request(current, data=data, headers=headers)
        try:
            resp = opener.open(req, timeout=max(1.0, left))
        except urllib.error.HTTPError as e:
            if e.code == 304:                    # unchanged since the validators were saved
                count("not_modified")
                return FetchResult(current, 304, "", "", e.headers.get("ETag") or "",
                                   e.headers.get("Last-Modified") or "")
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location") and form is None:
                current = urllib.parse.urljoin(current, e.headers["Location"])
                continue
            host = urlsplit(current).hostname
            if e.code in (429, 503):
                LIMITER.slow_down(url, e.headers.get("Retry-After"))
            if e.code in (401, 403, 429, 503):
                raise FetchError(f"{host} blocked the automated request (HTTP {e.code}). "
                                 "Some shops use bot protection; see README > Troubleshooting.") from None
            raise FetchError(f"HTTP {e.code} from {host}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, GuardError):
                raise FetchError(str(reason)) from None
            raise FetchError(f"Network error: {reason}") from None
        with resp:
            chunks, size = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise FetchError("The shop took too long to answer.")
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_BYTES:
                    raise FetchError("Page too large.")
                chunks.append(chunk)
            data = b"".join(chunks)
            ctype = resp.headers.get("Content-Type", "")
            charset = resp.headers.get_content_charset() or "utf-8"
            return FetchResult(current, resp.status, ctype, data.decode(charset, errors="replace"),
                               resp.headers.get("ETag") or "", resp.headers.get("Last-Modified") or "")
    raise FetchError("Too many redirects.")



# ---------------------------------------------------------------- real-browser fallback
#
# Some shops (Argos, Currys, Amazon...) block plain HTTP clients by fingerprinting the
# connection itself, whatever User-Agent is sent. In that case PriceWatch runs an
# installed Chromium-family browser (Chrome, Edge, Brave, Chromium) headless, or Firefox
# (see firefox_get below) when none of those is installed:
#   * with a brand-new, throw-away profile -> none of YOUR cookies, logins or history
#     are ever used (this also keeps Fair Price comparisons anonymous),
#   * extensions disabled, no first-run UI, killed after a timeout,
#   * the URL is SSRF-checked first, exactly like safe_get.

import os
import shutil
import subprocess
import tempfile

BROWSER_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Vivaldi.app/Contents/MacOS/Vivaldi",
    "~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "~/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "~/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "~/Applications/Chromium.app/Contents/MacOS/Chromium",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "~/AppData/Local/Google/Chrome/Application/chrome.exe",
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "microsoft-edge", "brave-browser",
]


def find_browser(configured: str = "") -> str | None:
    """Configured path, else the first Chromium-family browser, else Firefox."""
    for c in ([configured] if configured else []) + BROWSER_CANDIDATES + FIREFOX_CANDIDATES:
        if not c:
            continue
        c = os.path.expanduser(c)
        if os.path.isabs(c):
            if os.path.isfile(c) and os.access(c, os.X_OK):
                return c
        else:
            found = shutil.which(c)
            if found:
                return found
    return None


import threading as _threading

BROWSER_SLOTS = _threading.BoundedSemaphore(2)  # at most 2 headless browsers at once


def browser_get(url: str, *, browser: str, user_agent: str, timeout: int = 45,
                allow_private: bool = False, accept_language: str = "en-GB,en;q=0.9",
                override_ua: bool = False, allow_hosts: tuple = ()) -> FetchResult:
    """override_ua: also make Firefox claim `user_agent` (used by Fair Price personas).
    Otherwise Firefox keeps its own genuine User-Agent, which looks less bot-like.

    The browser runs the shop's own JavaScript, so it is forced through a GuardProxy for
    every request it makes (local addresses included): a page can't reach this computer's
    services or the home network."""
    check_url_allowed(url, allow_private, allow_hosts)
    with LIMITER.slot(url), BROWSER_SLOTS, GuardProxy(allow_private, tuple(allow_hosts)) as proxy:
        count("browser_launches")
        return _browser_get(url, browser=browser, user_agent=user_agent, timeout=timeout,
                            allow_private=allow_private, accept_language=accept_language,
                            override_ua=override_ua, proxy_port=proxy.port, allow_hosts=tuple(allow_hosts))


def chrome_proxy_flags(port: int) -> list[str]:
    """Send everything through the guard proxy. Without `<-loopback>` Chrome would still
    reach 127.0.0.1/localhost directly; WebRTC UDP would also skip the proxy."""
    return [f"--proxy-server=http://127.0.0.1:{port}", "--proxy-bypass-list=<-loopback>",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]


def _browser_get(url: str, *, browser: str, user_agent: str, timeout: int, allow_private: bool,
                 accept_language: str, override_ua: bool, proxy_port: int, allow_hosts: tuple = ()) -> FetchResult:
    if is_firefox(browser):  # Firefox keeps its own genuine User-Agent
        return firefox_get(url, browser=browser, timeout=max(timeout, 60),
                           allow_private=allow_private, accept_language=accept_language,
                           user_agent=user_agent if override_ua else None, proxy_port=proxy_port,
                           allow_hosts=allow_hosts)
    lang = accept_language.split(",")[0]
    with tempfile.TemporaryDirectory(prefix="pricewatch-browser-") as profile:
        cmd = [browser, "--headless=new", "--disable-gpu", "--no-first-run",
               "--no-default-browser-check", "--disable-extensions", "--disable-sync",
               "--disable-background-networking", "--mute-audio", "--hide-scrollbars",
               f"--user-data-dir={profile}", f"--user-agent={user_agent}", f"--lang={lang}",
               "--window-size=1366,900", "--virtual-time-budget=10000",
               *chrome_proxy_flags(proxy_port), "--dump-dom", url]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            cmd.insert(1, "--no-sandbox")  # Chrome refuses to run as root otherwise (containers)
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise FetchError("Browser fetch timed out.") from None
        except OSError as e:
            raise FetchError(f"Couldn't start the browser: {e.strerror}") from None
    html = proc.stdout.decode("utf-8", errors="replace")
    if len(html) < 200:
        raise FetchError("Browser fetch returned an empty page.")
    if re.search(r"<title>\s*(Access Denied|Just a moment|Attention Required)", html, re.I):
        raise FetchError("The shop's bot protection blocked the browser fetch too.")
    return FetchResult(url, 200, "text/html", html)


# ---------------------------------------------------------------- Firefox (Marionette)
#
# Firefox has no --dump-dom, so we drive it over Marionette, its built-in automation
# protocol (length-prefixed JSON over a localhost TCP socket). Same guarantees as above:
# throw-away profile, headless, killed afterwards, URL SSRF-checked first.

import json as _json
import socket as _socket
import time as _time

FIREFOX_CANDIDATES = [
    "/Applications/Firefox.app/Contents/MacOS/firefox",
    "~/Applications/Firefox.app/Contents/MacOS/firefox",
    "/Applications/Firefox Developer Edition.app/Contents/MacOS/firefox",
    r"C:\Program Files\Mozilla Firefox\firefox.exe",
    "firefox", "firefox-esr",
]


def is_firefox(path: str) -> bool:
    return "firefox" in os.path.basename(path).lower()


def _free_port() -> int:
    with _socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Marionette:
    def __init__(self, port: int, deadline: float):
        last = None
        while _time.time() < deadline:
            try:
                self.sock = _socket.create_connection(("127.0.0.1", port), timeout=5)
                break
            except OSError as e:
                last = e
                _time.sleep(0.25)
        else:
            raise FetchError(f"Firefox automation didn't start ({last}).")
        self.sock.settimeout(max(5, deadline - _time.time()))
        self.buf = b""
        self.msg_id = 0
        self._read()  # hello: {"applicationType": "gecko", "marionetteProtocol": 3}

    def _read(self):
        while b":" not in self.buf:
            self._fill()
        n, _, rest = self.buf.partition(b":")
        n = int(n)
        self.buf = rest
        while len(self.buf) < n:
            self._fill()
        data, self.buf = self.buf[:n], self.buf[n:]
        return _json.loads(data)

    def _fill(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise FetchError("Firefox closed the automation connection.")
        self.buf += chunk

    def cmd(self, name: str, params: dict | None = None):
        self.msg_id += 1
        body = _json.dumps([0, self.msg_id, name, params or {}]).encode()
        self.sock.sendall(str(len(body)).encode() + b":" + body)
        while True:
            msg = self._read()
            if isinstance(msg, list) and len(msg) == 4 and msg[0] == 1 and msg[1] == self.msg_id:
                if msg[2]:
                    err = msg[2].get("message") or msg[2].get("error") if isinstance(msg[2], dict) else msg[2]
                    raise FetchError(f"Firefox: {str(err)[:200]}")
                return msg[3]

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


FIREFOX_PREFS = {
    "browser.shell.checkDefaultBrowser": False,
    "browser.startup.homepage_override.mstone": "ignore",
    "browser.aboutwelcome.enabled": False,
    "datareporting.policy.dataSubmissionEnabled": False,
    "datareporting.healthreport.uploadEnabled": False,
    "toolkit.telemetry.reportingpolicy.firstRun": False,
    "app.update.enabled": False,
    "app.update.auto": False,
    "extensions.update.enabled": False,
    "browser.sessionstore.resume_from_crash": False,
    "media.autoplay.default": 5,
}


def firefox_proxy_prefs(port: int) -> dict:
    """Every request through the guard proxy, localhost included; no WebRTC, no prefetch."""
    return {"network.proxy.type": 1, "network.proxy.http": "127.0.0.1", "network.proxy.http_port": port,
            "network.proxy.ssl": "127.0.0.1", "network.proxy.ssl_port": port,
            "network.proxy.share_proxy_settings": True, "network.proxy.no_proxies_on": "",
            "network.proxy.allow_hijacking_localhost": True, "network.proxy.failover_direct": False,
            "media.peerconnection.enabled": False, "network.dns.disablePrefetch": True,
            "network.predictor.enabled": False, "network.http.speculative-parallel-limit": 0}


def firefox_get(url: str, *, browser: str, timeout: int = 60, allow_private: bool = False,
                accept_language: str = "en-GB,en;q=0.9", user_agent: str | None = None,
                proxy_port: int | None = None, allow_hosts: tuple = ()) -> FetchResult:
    if proxy_port is None:   # called directly: run under our own guard proxy
        check_url_allowed(url, allow_private, allow_hosts)
        with GuardProxy(allow_private, tuple(allow_hosts)) as proxy:
            return firefox_get(url, browser=browser, timeout=timeout, allow_private=allow_private,
                               accept_language=accept_language, user_agent=user_agent,
                               proxy_port=proxy.port, allow_hosts=allow_hosts)
    deadline = _time.time() + timeout
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="pricewatch-firefox-") as profile:
        prefs = {**FIREFOX_PREFS, **firefox_proxy_prefs(proxy_port), "marionette.port": port,
                 "intl.accept_languages": accept_language.split(";")[0].replace(",", ", ")}
        if user_agent:
            prefs["general.useragent.override"] = user_agent
        with open(os.path.join(profile, "user.js"), "w", encoding="utf-8") as f:
            for k, v in prefs.items():
                f.write(f"user_pref({_json.dumps(k)}, {_json.dumps(v)});\n")
        try:
            proc = subprocess.Popen(
                [browser, "--headless", "--marionette", "--no-remote", "--profile", profile],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, "MOZ_HEADLESS": "1"})
        except OSError as e:
            raise FetchError(f"Couldn't start Firefox: {e.strerror}") from None
        m = None
        try:
            m = _Marionette(port, deadline)
            m.cmd("WebDriver:NewSession", {"capabilities": {"alwaysMatch": {"pageLoadStrategy": "normal"}}})
            m.cmd("WebDriver:SetTimeouts", {"pageLoad": int(max(5, deadline - _time.time() - 5) * 1000)})
            m.cmd("WebDriver:Navigate", {"url": url})
            _time.sleep(3)  # let client-side scripts render the price
            final = (m.cmd("WebDriver:GetCurrentURL") or {}).get("value") or url
            html = (m.cmd("WebDriver:GetPageSource") or {}).get("value") or ""
            try:
                m.cmd("Marionette:Quit", {"flags": ["eForceQuit"]})
            except FetchError:
                pass
        except (OSError, ValueError) as e:
            raise FetchError(f"Firefox fetch failed ({type(e).__name__}).") from None
        finally:
            if m:
                m.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    if len(html) < 200:
        raise FetchError("Firefox returned an empty page.")
    if re.search(r"<title>\s*(Access Denied|Just a moment|Attention Required)", html, re.I):
        raise FetchError("The shop's bot protection blocked the Firefox fetch too.")
    check_url_allowed(final, allow_private, allow_hosts)  # redirects must still land somewhere public
    return FetchResult(final, 200, "text/html", html)
