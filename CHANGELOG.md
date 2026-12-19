# Changelog

## Unreleased

### Option picker and price check when adding
- Adding a product with options (Shopify variants, WooCommerce variations, schema.org offers with
  their own links) shows **Which one do you want?**: each option from the shop's own data, with
  its price and stock. Choosing one watches that option's link.
- The add page asks **Is this the price you see?** *Yes* confirms the price; *No, I see …* marks it
  to check, with both prices in a note, and records the price you saw for Fair Price.

### Review queue
- Shops the AI search finds are now **suggested**: they're checked, but don't count as cheaper or
  trigger alerts until you accept them. A **Review** page (with a count in the menu) shows your
  product and the found shop side by side, where the price was read from, and **Accept**, **Not
  the same product** or **Wrong price**; the same one-click buttons sit under each suggested shop
  on the product page. Shops added before this update keep their current status.

### Windows
- PriceWatch now works on Windows: checking whether it's running no longer ends the process
  (`os.kill(pid, 0)` does that on Windows), `stop` uses Ctrl+Break then `taskkill`, the server
  starts detached, Edge/Chrome are found in their usual places, and `autostart` explains the
  Startup folder. Tests run on Windows in CI as a separate, non-required check.

### New look and accessibility
- Refreshed design: warm neutral background, one blue accent, logo, larger type and touch
  targets, rounded cards; system fonts only (nothing downloaded).
- **Theme switch** (Auto, Light, Dark) and a **Colour-blind friendly** button in the header,
  saved in a cookie per device and applied by the server, so no JavaScript is needed.
- Colour-blind mode: blue/orange instead of green/red everywhere, and dashed or dotted chart
  lines. All chart lines now end in a different marker shape.
- Accessibility (WCAG 2.2 AA): skip link, landmarks, visible focus, every field labelled, rises
  and drops in words as well as arrows, a written chart summary for screen readers, status
  announcements while checking or searching, `prefers-reduced-motion`, `prefers-contrast` and
  forced colours respected. A test computes the contrast of every text colour in every theme.
- On phones, the watchlist becomes labelled two-column cards.

### Running PriceWatch
- **Backups:** the database is copied to `backups/` before any upgrade (last 5 kept), and
  `python3 -m pricewatch backup [path]` / `restore <file>` save and restore it. `restore`
  checks the file, asks first, stops PriceWatch and keeps a copy of the current database.
- The database now records its schema version instead of guessing from its columns; older
  databases are recognised and upgraded as before.
- **Logs:** one file per day, kept 14 days, private. Each check is one line with the shop's
  domain, the result and how long it took, never the product's name or link. Start-up output
  goes to `pricewatch-console.log`.
- **Diagnostics page** (footer link): versions, counts, shops with errors or waiting, fetches per
  day, security events and backups, with a summary safe to paste into a bug report. Reads well on
  a phone.
- `doctor` shows the version, database schema and Python version; the package version has one
  source (`pricewatch/__init__.py`).

### Polite to shops
- One request at a time per shop, at least `PW_SHOP_MIN_GAP_SECONDS` (default 5) apart, for
  checks, the AI search and Fair Price alike. `check-all` shows "waiting … for <shop>".
- A shop that answers 429/503 is left alone for as long as it asks (`Retry-After`), else 1, 2,
  4… minutes up to an hour; meanwhile its checks say so instead of retrying.
- Scheduled checks get a small random delay (up to 10% of the interval, at most 10 minutes).
- "Has this changed?" requests (ETag / Last-Modified) for prices read straight from the page;
  an unchanged page records the same price. Never used for options picked by a second lookup.
- Shops that only answer a real browser are remembered for 7 days, skipping the doomed plain
  request. Shopify `.js` product data is cached for 5 minutes.
- One overall time limit per fetch (all redirects and the whole page).
- The AI search skips pages that the shop's `robots.txt` disallows, with **Add anyway**.
- Fair Price says **"Location pricing not tested"** unless `PW_FAIR_PROXIES` is set.
- CI also runs on macOS with Firefox; the SearXNG and Ollama containers have health checks.
- Faster start on some Macs: the web server no longer does a reverse-DNS lookup of its own
  address when it starts (it could stall for many seconds).

### Security
- **Headless browser can't reach this computer or your network.** Each browser fetch now
  runs inside a short-lived guard proxy on 127.0.0.1, and Chrome and Firefox are forced
  through it for every request (images, scripts, the page's own requests, WebSockets, local
  addresses), with WebRTC's direct connections off. Before, only the first link was checked,
  so a shop page's script could have called local services such as Ollama.
- **DNS rebinding closed.** Each host is looked up once and the connection goes to exactly
  the checked address (IPv4 is tried when IPv6 fails). Proxy environment variables are
  ignored; the new `PW_UPSTREAM_PROXY` setting opts in to one.
- **Proper sign-in sessions.** Each sign-in gets its own random session (stored only as a
  hash, 30 days), with **Log out** on every page and a **Signed-in devices** list (with
  **Sign out all devices**) on Share setup. The cookie is `Secure` over HTTPS. Changing the
  token signs every device out. **After updating, sign in once more** on each device; this is
  expected.
- Wrong-token limit: 5 tries per 5 minutes, and the page says when you can try again.
- Requests with a negative or non-numeric size are rejected; `/.well-known/security.txt` added.
- Security events (sign-ins, lockouts, blocked addresses, token changes) are logged as
  one-line entries without secrets or full links.
- `doctor` warns if Ollama or SearXNG can be reached from other devices.
- The SearXNG and Ollama images are pinned to a version and digest; Dependabot proposes
  updates.

### Shop prices
- WooCommerce shops that load prices separately are now priced at your size and frame when
  searching and re-checking (options picked from the shop's lists, then the shop's own lookup),
  instead of the shop's default option. A frame named with a clamp brand ("28mm EasyGrip
  Steel") counts as that frame.
- Shops that list each size as a schema.org variant (ProductGroup → hasVariant) are now priced
  at your size: the variant's size labels its offer. Before, the page's lowest price was read.
- A free upgrade bundled on the page (a £0 "FREE … Upgrade" item, WooCommerce WPC "bought
  together") is now taken into account: PriceWatch prices the base option and notes the free
  upgrade, instead of charging for the upgraded option.
- **WooCommerce options you select are kept.** The bookmarklet adds your selected options
  (e.g. size and depth) to the link and captures the shown price; PriceWatch then prices that
  exact combination, from the page or WooCommerce's own lookup (`?wc-ajax=get_variation`) when
  the shop loads options separately, instead of the cheapest combination. Re-drag the
  bookmarklet to update it.
- Shops that sell the size as a paid extra on a fixed base price (WAPF add-ons such as
  "size 3-300-325 (+£50)") now report base + extra for your size, instead of the base price.
- `pricewatch start` starts PriceWatch first, then SearXNG/Docker and Ollama, so prices are
  available at once even when Docker Desktop is slow or crashes (only the shop search needs it).
- Fix: a specialist frame option (e.g. "Steel Megaframe") matched a shop's plain "Steel"
  option. The word that sets your frame apart (Mega, EasyGrip, Fibre…) must now be in the
  shop's option.
- Fix: `refresh`/`check-all` crashed on WooCommerce shops that load their options separately
  (`data-product_variations="false"`). Such shops are now reported ("loads its options
  separately") instead of guessed, and one failing shop no longer stops a refresh or a search.
- New `pricewatch restart` and `pricewatch refresh` (restart, re-check every price, Fair Price,
  search other shops; `refresh ID` for one product; `--no-search`, `--no-fair`, `--no-restart`).
  `check-all` takes an optional product id.
- **Your size and frame at every shop.** For products with options (size, frame, colour), the
  agent and re-checks now select the option you watch, e.g. "3 (300-325) / Steel 28 mm", on
  Shopify and WooCommerce shops, adding paid frame extras such as "28mm Frame (3-7) (+£30)". Shops without your option are skipped and listed. Before this,
  other shops' default option (often the smallest size) was compared, so they looked cheaper.
- The same for shops that list one schema.org offer per size (e.g. Magento AggregateOffer),
  instead of reading the smallest size's price.
- **Fair Price on Shopify shops** now checks the size/option your link selects. It compared
  the shop's lowest price (a smaller, cheaper variant) with yours;
  earlier checks of such links are ignored once a correct one exists.
- The bookmarklet captures the price of the size/option you've selected on Shopify shops (it
  sent the shop's lowest price, so Fair Price wrongly said you were shown less). Re-drag it.
  Prices read from Shopify size data are labelled "shop data", not "page text".
- The **+ PriceWatch** bookmarklet opens PriceWatch in a new tab, so the shop's page stays open
  (falls back to the same tab if the browser blocks it). Re-drag it from Share setup to update.
- **Shopify shops: the right size or option.** Shopify puts the product's lowest variant price
  in its page data, so a link to a bigger size read too low.
  PriceWatch now reads the linked variant's own price from the shop's `/products/<name>.js`
  data (or the shop's default option when the link has no `?variant=`). The prices are read from
  the page itself where Shopify embeds them, so no extra request is needed (shops rate-limit).
- Phone deal and comparison sites (Smartphone Checker, Uswitch, MoneySuperMarket and others) are
  no longer treated as shops; the Google Store now is. Shops you've marked "wrong price" say why
  they're still listed and what to do.
- **Better phone matches.** The agent no longer adds refurbished, renewed, used, open-box or
  network contract listings next to a new SIM-free phone (it searches for "SIM free" and skips
  them, offering **Add anyway**). Ones added earlier are flagged at their next check and no
  longer count as cheaper. A shop's SIM-free page is still tried after its contract page is skipped.
- AI matching hardened against prompt injection from shop pages: titles and your notes are
  fenced as data the model must not take instructions from, answers must be true/false (otherwise
  the word-match fallback decides), and a "same product" verdict is only accepted when the names
  also agree by PriceWatch's own check (otherwise it's offered under the skipped shops with
  **Add anyway**). Emails, passwords, card/account and phone numbers in your notes are masked
  before they reach the model (reported by GitHub's AI security review).
- **Type the price yourself** for shops that block automatic checks (such as Currys): when a
  link can't be read, PriceWatch offers a form for the price you see, optionally compared with a
  product you already watch. Typed prices count in history, comparisons and alerts, are never
  fetched automatically, and are updated with an **Update** box. Alternatives whose checks fail
  link to the same form.
- **Fix: wrong prices from add-ons.** A marketplace page could be recorded at its
  "1-year Accidental Damage insurance" offer instead of the product's price. Extraction now skips
  insurance, protection plans, warranties, AppleCare, trade-in, delivery and monthly
  ("/mo", "for 10 months") amounts, and prefers the shop's main price box (Amazon
  `priceToPay`/`corePrice`, "current price", "sale price" and similar).
- **Safety net for your own products:** a big jump or drop (under 60% or over 2×) read only
  from page text is held, not recorded. The watchlist shows **⚠ check price**; the product
  page shows where the price was found, with **Use** / **Keep** buttons.
- `docs/remote-access.md`: when (not) to enable remote access, the safe Tailscale setup
  (`tailscale serve` + HTTPS + access token, never Funnel), hardening, and what never to do.
  The iPhone Shortcut guide and SECURITY.md now follow it.
- PriceWatch refuses to start when `PW_ALLOWED_HOSTS` lists another device but no access
  token is set, and refuses proxied requests while no token is set (closes a gap with
  `tailscale serve`, reported by GitHub's AI security review). New `pricewatch set-token`
  writes and verifies the token in the env file.
- README screenshots (light and dark) made from demo data, plus
  `docs/screenshots/make_screenshots.py` to regenerate them.
- CI hardening: actions pinned to commit SHAs (kept current by Dependabot), checkout without
  persisted credentials, job time limits.
- Repository protection: rulesets (PR + passing CI with no bypass, no force-push/deletion,
  immutable release tags) exported for import, Dependabot for CI actions, CODEOWNERS,
  CONTRIBUTING.md, issue/PR templates, and a maintainer checklist (`docs/repo-protection.md`).
- **Licence changed from MIT to AGPL-3.0-or-later.** Source files carry SPDX licence
  identifiers. The web UI footer links to the source code (configurable with `PW_SOURCE_URL`
  for modified copies run for others, as AGPL section 13 requires).
- Watchlist **Refresh all prices** button: re-checks everything now and auto-updates the
  page until done. Headless browsers are limited to two at once.
- Cheaper prices get a bold green **⚑ £X cheaper (Y%)** flag and a green row stripe on the
  watchlist and product page (trusted prices only), and a bold green line in `find-better`.
- **`start` / `stop [--all]` / `status`**: one command starts Docker Desktop, SearXNG, Ollama
  and PriceWatch in the background (waiting until each answers) and opens the browser; stop
  shuts down PriceWatch and the SearXNG container, and with `--all` quits Ollama and Docker.
- **`autostart on|off`** (macOS): a LaunchAgent runs `start` at login so the bookmarklet
  always works.
- **In-app search**: type a product name in the watchlist box (or open Search) to find shop
  pages via SearXNG, with non-shop and list pages hidden, and add any with **Watch this**.
- Agent filters from a real run: skips social/video/news/review/price-comparison sites and
  search/category pages; only auto-adds prices from the shop's structured data (page-text
  prices go to "Add anyway"); ignores monthly/instalment offers in structured data; trusts a
  shared manufacturer model number over the AI; strips the shop's own name from searches.
- Scheduled re-checks re-judge other shops' prices (page text, under 60% or over 2x the
  product's price) and flag them; only you can clear a flag.
- Fair Price shows **evidence** for each profile's price (shop data vs page text, with the
  surrounding words) and a link to the page. Device-pricing warnings now need both prices from
  the shop's structured data; otherwise the verdict is "possible lower price, unconfirmed".
- Page reading skips used / other-seller / refurbished / renewed offers (Amazon-style pages).
- `pricewatch check URL --as android|iphone|windows|mac|linux` shows the price a device
  profile gets, how it was found, and the words around it.
- **Feedback for the AI**: mark each found shop *correct*, *wrong price* (with the corrected
  link) or *not the same product*, and leave notes. Notes become per-shop advice in the AI's
  prompt. Corrected links that add options (e.g. `?paymentTab=pay-in-full`) are learned per shop,
  and rejected links are never re-added.
- **Price doubt check**: new shops under 60% of the known price, or that the AI says aren't the
  full one-off price, are flagged "check this price" and excluded from "best elsewhere"/alerts
  until confirmed. The watchlist shows "⚠ N to check".
- **Add anyway**: shops the agent checked but skipped are kept with their price and reason.
- Better searches: titles are cleaned (repeated brands, prices, shop names removed), two
  queries are run and merged, a "UK" hint is added for GBP items, and up to 12 shops are checked.
- `pricewatch doctor`: checks the AI search setup (config, Ollama running, model downloaded
  and answering in JSON, SearXNG, browser), with a fix for each failure.
- `pricewatch find-better [ID]`: runs the AI price search from the terminal and shows what
  it added and the best price elsewhere.
- Cheaper prices come with a **link to the shop**: the watchlist's "Best elsewhere" price,
  the alert banner, and `find-better` output all link straight to the product page.
- Default local model is now `gemma4:e2b` (Ollama's quickstart model).
- **Alert price** on every watchlist row: set or clear it inline, see hit / near / how far to
  go, and a banner listing products at or below their alert (another shop's price counts too).

## 0.1.0 (2026-11-23)

First public release.

### v1: watch a price
- Paste or share a product link. The price is read from structured data (JSON-LD,
  microdata, meta tags), then from visible "price" elements and headings, skipping
  "was", monthly-finance and delivery amounts.
- Check frequency from minutes to a year, an optional target price, a background scheduler.
- Sharing: bookmarklet, Android/desktop share target (installable web app), iPhone
  Shortcut (`/api/share`).
- Shops that block automated requests (e.g. Argos) are read through an installed
  browser running headless with a throw-away profile: Chrome/Edge/Brave/Chromium,
  otherwise Firefox.
- `pricewatch check URL` and `pricewatch check-all` commands.

### v2: AI price search
- Self-hosted SearXNG search plus a local LLM (Ollama), an OpenAI-compatible server, or
  Anthropic. Every candidate price is fetched and verified by PriceWatch itself. The LLM
  only answers "same product?". Without an LLM, a heuristic match is used instead.

### v3: price history graph
- Server-side SVG step chart of the original and up to five alternatives, with hover
  crosshair, time ranges, legend, table view and dark mode.

### v4: Fair Price
- Personalised/surveillance pricing: the price you see (captured by the bookmarklet)
  compared with anonymous, cookie-free visits.
- Profile pricing: five device/language profiles (on shops without bot protection),
  plus optional proxy exits.
- Surge pricing: current price vs the 30-day median, and the cheapest weekday and time of day.

### Security
- Config and secrets live outside the repository. The `Secret` type never renders its value.
- AI-agent guardrails: `AGENTS.md`/`CLAUDE.md`, Claude Code deny rules, ignore files for
  other AI tools.
- Secret scanning: stdlib scanner, pre-commit hook, and GitHub Actions running gitleaks
  over the full history (a GitLab CI equivalent is included too).
- Web hardening: Host allowlist, CSRF, strict CSP, token auth off-loopback, SSRF guard.
