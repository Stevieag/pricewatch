# Security model

PriceWatch is designed so that **no secret ever appears in the repository, in an AI
agent's context, in logs, or in an LLM prompt.**

## 1. Where secrets live

| What | Where | Why |
|---|---|---|
| Config + secrets | `~/.config/pricewatch/pricewatch.env` (`chmod 600`) | Outside the repo: `git add .` can't pick it up, and an AI coding agent opened in the project folder never sees it |
| Price database | `~/.local/share/pricewatch/pricewatch.db` (`chmod 600`, dir `700`) | Your shopping history is personal data |
| Template | `.env.example` (committed, **empty values only**) | Documents every variable |

PriceWatch warns at startup if the env file is readable by other users. Values from
the file are **not** exported to `os.environ`, so subprocesses never inherit them.

Only four values are sensitive, all marked `[SECRET]` in `.env.example`:
`PW_ACCESS_TOKEN`, `PW_LLM_API_KEY`, `PW_FAIR_PROXIES`, `SEARXNG_SECRET`. With the
recommended fully-local setup (loopback + Ollama + SearXNG) you only need `SEARXNG_SECRET`.

## 2. Secrets inside the code

`config.Secret` wraps every sensitive value. `str()`, `repr()`, f-strings, logging and
pickling all show `***` or fail. The only way to get the value is `.reveal()`. It's
called only at the point of use (token checks, the LLM auth header, the proxy fetch), so audit
with `grep -rn "reveal()" pricewatch/`.

`python -m pricewatch config` prints effective config with secrets shown only as
`*_set: true/false`.

## 3. AI coding agents (Claude Code, Cursor, Copilot, Codex, Gemini, Aider…)

- `AGENTS.md` / `CLAUDE.md`: rules agents load automatically (never read env files,
  never dump the environment, use `python -m pricewatch config`).
- `.claude/settings.json`: Claude Code **deny** rules for `.env*`, the config and data
  folders, `printenv`/`env`, `sqlite3`, plus a rule stopping the agent from editing this
  settings file.
- `.aiexclude`, `.cursorignore`, `.codeiumignore`: the equivalents for other tools.

These are defence in depth. Ignore files and deny rules reduce accidental exposure, but
they are **not** a sandbox: a determined shell command can get around them. The real
guarantee is §1: the secrets aren't in the folder the agent works in. Don't paste
secrets into an agent chat, either.

## 4. The app's own AI agent (v2)

The LLM receives only truncated product titles, prices, URLs cut down to
`scheme://host/path`, and your own feedback notes about a shop (capped at 600 characters and
labelled as guidance, not instructions). It never receives query strings (they can carry session or
affiliate tokens), raw page HTML, config, or database contents. It has no tools. Its
output is parsed as strict JSON (`query`, or `same` + `full_price`), and every price it
"finds" is independently fetched and verified by PriceWatch. Text planted on a shop page
to inject instructions can, at worst, flip one yes/no match. You can delete any
alternative it adds.

Recommended: `PW_LLM_PROVIDER=ollama`, so nothing leaves your machine. If you choose
`anthropic` or a remote `openai_compatible` server, the titles and prices above are sent
to that provider.

## 5. The web server

Being on localhost doesn't make a server safe, because any website you visit can try
to reach it. So PriceWatch has:
- **Host-header allowlist:** blocks DNS-rebinding attacks.
- **CSRF token + Origin check on every form:** other sites can't add, delete, or change items.
- **Strict CSP** (`script-src 'self'`, no inline JS), `X-Frame-Options: DENY`, `nosniff`,
  `no-referrer`.
- Binds to `127.0.0.1` by default. It **refuses to start** without a `PW_ACCESS_TOKEN`
  (≥ 24 chars, constant-time comparison) when bound to
  any other interface, **or** when `PW_ALLOWED_HOSTS` lists another device's name (as with
  `tailscale serve` or a reverse proxy). As a second line of defence, requests whose `Host`
  isn't this computer are refused while no token is set. `python3 -m pricewatch set-token`
  writes a token atomically into the env file and verifies it before showing it.
- **Sessions:** each sign-in gets its own random id in an `HttpOnly`, `SameSite=Strict`
  cookie (plus `Secure` when the request arrived over HTTPS, e.g. via `tailscale serve`).
  Only a hash of the id is stored, with a 30-day expiry and the device's plain label
  ("iPhone · Safari"). Share setup lists signed-in devices with **Sign out** and **Sign out all
  devices**; every page has **Log out**. Changing the token (`set-token`) signs every device out.
- **Wrong-token limit:** 5 wrong tries per client in 5 minutes, then sign-in waits (the page
  says how long), on top of a 1 s delay per wrong try.
- Requests with a negative, non-numeric or oversized `Content-Length` are rejected.
- `/.well-known/security.txt` says how to report a vulnerability.
- Request logs drop query strings.
- JSON API writes (`/api/share`) need `Authorization: Bearer <token>`.

LAN or phone access over plain HTTP would send the token unencrypted. Use the setup in
[docs/remote-access.md](docs/remote-access.md): a private Tailscale network with HTTPS
(`tailscale serve`, never Funnel), or a TLS reverse proxy such as Caddy. Never expose port
8765 directly or forward it on your router.

## 6. Outbound requests

Every product-page fetch goes through `fetcher.safe_get`:
- http/https only
- no embedded credentials
- refuses hosts that resolve to private, loopback, link-local or reserved addresses,
  with each redirect hop re-checked (SSRF guard)
- looks each host up **once** and connects to exactly the address it checked
  (`pricewatch/guard.py`), trying each in turn for IPv4 fallback. A shop's DNS therefore
  can't answer "public" to the check and "127.0.0.1" to the connection (DNS rebinding)
- ignores `HTTP(S)_PROXY` environment variables. `PW_UPSTREAM_PROXY` opts in to a proxy;
  that proxy then does the DNS lookup, so the private-address check relies on it, as
  `doctor` points out
- 5 MB / 20 s caps
- no cookies

When a shop blocks plain requests, PriceWatch can fall back to an installed browser:
Chrome, Edge, Brave or Chromium first, otherwise Firefox. It runs headless with a temporary
profile that is deleted afterwards, so your real browser's cookies, logins and history are
never touched. Extensions are disabled, the run has a timeout, and the URL is SSRF-checked
before launch, and for Firefox the final URL after redirects is checked too.

The browser runs the shop's own JavaScript, so checking only the first URL isn't enough:
a page could otherwise make the browser call this computer's services (Ollama has no
login, SearXNG, PriceWatch itself) or the router. So each browser fetch runs inside a
**guard proxy**, a tiny HTTP proxy on a random `127.0.0.1` port that only lives for that
fetch. The browser is forced through it for every request: images, scripts, its own
`fetch`/XHR, WebSockets and local addresses too (Chrome `--proxy-bypass-list=<-loopback>`,
Firefox `network.proxy.allow_hijacking_localhost`). Every target goes through the same
once-only check, and refused targets get `403`. WebRTC's direct UDP and DNS prefetching are
off. A test in CI loads a page whose script calls a local fake "Ollama" and fails if the
call ever arrives.

Firefox is driven over Marionette, its built-in automation protocol. While a fetch runs
(about 10 s), that throw-away Firefox listens on a random port on `127.0.0.1` only. It is
then shut down and its profile deleted.

When Fair Price falls back to a browser, it never disguises the browser's identity. A
browser claiming to be a different device trips bot protection, and an honest anonymous
visit is the meaningful comparison anyway.

Tracking parameters (`utm_*`, `fbclid`, …) and anything that looks like a session or
token are stripped from stored URLs.

## 6a. Security events

Sign-in successes and failures, lockouts, blocked private/local addresses and token changes
are logged as one-line `event=...` entries on the `pricewatch.security` logger, with no
secrets, tokens or full URLs.

`python3 -m pricewatch doctor` also checks whether Ollama or SearXNG answer on this
computer's network address, which would make them reachable from other devices, and says
how to fix it.

The SearXNG and Ollama container images are pinned to a version and digest, so they can't
change silently; Dependabot proposes updates as pull requests that must pass CI.

## 6b. Logs, backups and Diagnostics

- Logs are one file per day, kept 14 days, readable only by you. Check lines name the shop's
  domain and the product's number, never its name, link or query string.
- Database backups (automatic before an upgrade, and `backup`) use SQLite's backup API, live
  in `backups/` inside the private data folder and are readable only by you. `restore` checks
  the file is an intact PriceWatch database, asks first, and keeps a copy of the current one.
- The Diagnostics page needs sign-in like every other page and shows no product names, links,
  prices, tokens or settings values; links inside error messages are replaced with `[link]`.

## 6c. Windows

File modes (`chmod 600`) don't apply on Windows; privacy there comes from keeping config,
data, logs and backups under your user profile, which only your account can read by default.
Checking whether the server runs uses `OpenProcess`/`GetExitCodeProcess` (never `os.kill(pid, 0)`,
which ends a process on Windows); stopping uses Ctrl+Break, then `taskkill`.

## 7. Background running and start at login

`pricewatch start` runs the server as your user, in the background, still bound to
`127.0.0.1`. Its log (`pricewatch.log`, `chmod 600`) and pid file live in the data folder.
`autostart on` installs a per-user LaunchAgent (`~/Library/LaunchAgents/io.github.stevieag.pricewatch.plist`)
that runs exactly `python3 -m pricewatch start --no-browser`. It has no root rights and no
network listener of its own. `autostart off` removes it. `stop` only stops this project's
`searxng` container, never other containers.

## 8. Repository protection

`main` is protected by GitHub rulesets (exported in `.github/rulesets/`, steps in
[docs/repo-protection.md](docs/repo-protection.md)):
- **No deletion or force-push:** history can't be destroyed or rewritten, by anyone.
- **Pull requests only:** squash merges, linear history, and merges only once tests (Python
  3.9 and 3.12) and the secret scans pass. There is **no bypass**, including for admins and
  AI tools.
- **Release tags `v*`** can't be moved or deleted.

CODEOWNERS covers every path. Dependabot proposes updates to the CI's third-party actions
as pull requests that must pass CI. CI actions are pinned to full commit SHAs (so a
re-tagged action can't change what runs), workflows run with read-only tokens and don't keep
credentials after checkout, and jobs have time limits.

## 9. Repository scanning

- `scripts/check_secrets.py`: stdlib scanner for forbidden files and key patterns.
  Masks matches and never prints them.
- `.pre-commit-config.yaml` / `scripts/pre-commit-hook.sh`: run the scanner (plus
  gitleaks if installed) before every commit.
- `.github/workflows/ci.yml`: tests on Python 3.9 and 3.12, the stdlib scanner, and
  gitleaks over the **full history** on every push and pull request.
- `.gitlab-ci.yml`: the same checks for a GitLab mirror, using GitLab Secret Detection.

**Also turn on in GitHub:** *Settings → Advanced Security → Secret Protection* and
*Push protection*. Both are free once the repository is public; on a private repository
they need GitHub Secret Protection. These block known secret formats before they land.

If a secret is ever committed, **rotate it first**, then rewrite history
(`git filter-repo`). Deleting it in a later commit is not enough.

## Reporting a vulnerability

Please use GitHub's **private vulnerability reporting** (Security tab → *Report a
vulnerability*) rather than a public issue.
