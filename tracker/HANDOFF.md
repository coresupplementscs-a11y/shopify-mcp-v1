# Handoff: Core Club Meta tracker

Read this first when picking the project up in a new Claude Code session.

## What this is
A self-hosted replacement for the WeTracked app. It sends Core Supplements storefront and order events to Meta's Conversions API (dataset **Core Club**, id `1298114545063437`), so Ads Manager purchases and ROAS come from our own tracking. Full design and setup: `README.md`. Every setting: `env.example`.

## Facts
- Store: Core Supplements, getcoresupps.com, myshopify `n3zxxv-01`, USD, America/New_York.
- Core Club is shared with ad accounts Core, Core Supplements 2, QC1 and **leggings** (1537379363921450), so the leggings account sees our purchases.
- Hosting: Railway, a second service in the project that runs the Shopify MCP (`server.py`, repo `coresupplementscs-a11y/shopify-mcp-v1`). Needs a volume mounted at `/data`.
- Secrets live only in Railway variables (or a local `.env`, which is git-ignored). Never commit them.

## Why WeTracked "wasn't working" (Sep 20–27, 2026)
33 Shopify orders, 33 Purchases sent to Meta, but 25 of them ($1,457 of $1,944) were automatic subscription rebills (`source_name` `subscription_contract_checkout_one`, billed ~12:01 PT daily) carrying the original click's fbc. Only 8 were new checkouts. Ads Manager ROAS was inflated and Meta optimised toward existing subscribers. This tracker sends renewals as `SubscriptionRenewal` (action_source system_generated, no click ids) and only real checkouts as `Purchase`.
Baseline match quality on Core Club: Purchase 8.4 (IP/UA on 67%, fbc 83%, phone 50%); PageView/ViewContent/AddToCart 6.1.

## State of the code
Built and reviewed. A 132-agent adversarial review (6 reviewers, 2–3 judges per finding, a completeness critic) produced 46 confirmed findings; all are fixed and covered by the 37 tests in `tests/`. Highlights of what changed:
- Failed orders are never stranded (no attempt cap; backoff + 7-day age is the limit).
- Email-only session matches require Shopify's own browser_ip/user_agent to agree (stops attribution hijack via the public pixel endpoint).
- Client IP comes from the trusted proxy hop; bodies are size-capped before reading; non-object payloads give 400.
- The pixel keys sessions on Shopify's `clientId`, not the `_fbp` cookie Safari evicts.
- fbc is rebuilt from the order's `landing_site` `?fbclid=` when the pixel missed it.
- Cancelled/voided orders, draft/POS/merchant-app orders are skipped, not reported; action_source is derived (`website` / `physical_store` / `other`).
- Test→live switch moves the tracking start forward so test-phase orders don't double count; `TRACK_ORDERS_FROM` is authoritative when set.
- Manual resend really resends (Meta dedupes) and keeps retrying under force. Since Sep 27: it reaches each pixel once (`orders.resend_mark`), its retries keep the backoff and go only to pixels still missing it, and an approved resend suggestion sends only to the missing pixels.
- Retention loop prunes old rows; recovered failures aren't reported as losses; admin key is scrubbed from logs; storage-not-on-volume is reported.
- Meta hashing keeps accented letters; phone numbers go through libphonenumber (E.164).

## One last-click decision (Sep 27, 2026)
Shopify's `landing_site` is the buyer's FIRST landing page (kept ~2 weeks), not the visit that led to the purchase. `attribution.resolve` now decides each sale's click once, from the storefront session, Shopify's `customerJourneySummary.lastVisit`, WeTracked's `note_attributes` and, only when nothing else exists, `landing_site` (marked `first_visit_unverified` when its time is unknown). The Purchase carries that click and `orders.attribution` stores the same record (with the `fbc` sent); retries and resends reuse it, whatever resolver version wrote it. The hub reads the stored record and decides orders without one by the same resolver. Utm names are matched both ways against Meta's ad names (live templates: ad set in `utm_content`, ad in `utm_term`). A startup backfill re-decides the last 7 days once per resolver version, never touches a record the tracker sent (it has `fbc`) and never sends anything. Resolver v3 (Sep 27 review): the first landing page never sells unverified when a known click before the sale proves it older than the window; a browser matched with no ad click waits for Shopify's visit record; an order a pixel already has keeps its Purchase/MRR type after an MRR tag is approved. Resolver v4 (batch 4B): Shopify cuts `landing_site` at 255 characters, fbclid included (#c3711 showed "click_id" with no ad); a cut fbclid now counts as the same click as a longer one it begins, under the conditions in the README. Sent records (#c3711 itself) keep what Meta got. README → "How a sale is credited".

## The storefront pixel (Dec 23, 2026)
`pixel/custom-pixel.js` is now the exact code live in Shopify (custom pixel "Meta tracker"). It posts to `https://api.getcoresupps.com/e` first and falls back to the Railway address + `/e`. It makes one `_fbp` per page. The tracker accepts a `ref` (referring page) field, but the live pixel does not send it, by choice for now. `node test-pixel.mjs` in `tracker/pixel/` tests the pixel offline against the code it replaced (`custom-pixel.before-20261223.js`). In the request log, `/collect` on the Railway host from a storefront browser means an old cached copy of the pixel, `/e` on the Railway host means the new pixel fell back, and `/e` on `api.getcoresupps.com` is the normal path.

The visitor's IP (Dec 23, 2026): until `cdc355a` Meta got Railway's proxy address for almost every visitor. The watchdog's "Visitors' own addresses" check (`visitor_ips`) now watches for that (on the public host only Cloudflare's header counts as naming the visitor); `GET /admin/net` shows what the tracker picks.

## Internal systems watchdog (Dec 23, 2026)
A second watchdog for the owner's PC (local tools, scheduled jobs, money files, P&L), shown in the hub under Tracking health as "Internal systems". It is separate from the tracking watchdog: its runs are only stored and shown, with no alerts or suggestions.
- What posts to it: a script on the PC (outside this repo), every 15 minutes, with the admin Bearer token and `X-Hub-Request: 1`: `POST /hub/api/internal-watchdog` `{"at", "host", "version": 1, "checks": [{"id","group","name","status","detail"}]}`. Status is `ok`, `warn`, `fail` or `skip`; anything else is stored as `skip`. Overall = the worst of ok/warn/fail; a run with no judged check is `warn`. Runs live in `internal_runs` for 7 days.
- `GET /hub/api/internal-watchdog`: `{"now", "stale_after": 2700, "last_at", "runs"}`, the last 24 h, newest first.
- Stale rule: no run for 45 minutes shows a red "Not reporting"; none ever shows a grey "Not set up yet". `skip` checks are listed as "Not checked", never counted as passing.
- `GET /hub/api/internal/ad-spend?from=&to=` (read only, kept 30 minutes): spend of every ad account the Meta ads token lists plus the tracker's configured ones (Meta's list left out Core Supplements 2, which the token reads), each in its own currency, and the P&L's `all.kpi.spend` (USD) for the same days. The P&L adds up only the accounts listed in its `util.js` `AD_ACCOUNT_IDS`, turns CAD into USD at its own rate (`fx:cad`, else 0.703) and leaves out campaigns marked "ignored".

## What has NOT been verified
The batch 4B hub page (black and white redesign, the P&L section, new section order) was checked with mock data in headless Edge at 1280px and 375px, and its copied P&L code was run against the P&L page's own code on saved live payloads for all six ranges (identical numbers). It has not been opened against the live APIs yet.

Only live traffic can prove: the custom pixel on the real storefront (cookie writes, checkout token match) and real Meta acceptance (this sandbox could not reach graph.facebook.com; tests use a mocked Meta). Follow the go-live plan in the README: test mode first, watch Events Manager → Test events, then switch.

## Next steps
1. Get this `tracker/` folder onto the Core repo at `tracker/` (there is a mis-nested `tracker/tracker/tracker` copy from an earlier upload — delete it).
2. Deploy on Railway (README → "Deploy on Railway"), variables from `env.example`, `META_TEST_EVENT_CODE` set.
3. Paste `pixel/custom-pixel.js` into Shopify → Settings → Customer events (set its permission to "Not required" unless the store uses a consent banner).
4. Place a test order; confirm PageView/ViewContent/AddToCart/InitiateCheckout/Purchase in Test events with fbc/fbp/em/ph present.
5. Go live: delete `META_TEST_EVENT_CODE`, turn off WeTracked and the Facebook & Instagram channel's event sharing the same minute.
6. Add the MCP connector (`/mcp?key=ADMIN_TOKEN`) to Claude and ask `tracker_status` daily for the first week.
