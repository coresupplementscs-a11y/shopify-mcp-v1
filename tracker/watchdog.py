"""
The watchdog: re-checks every link of the tracking chain every few minutes
and records the verdict, so the hub can say "all good" with proof.

Each check is ok, warn (worth a look, nothing lost) or fail (data at risk).
It also suggests fixes (proposals) that only happen once the owner approves
them in the hub: resending an order a pixel never got (to that pixel only),
counting a rebill-looking tag as MRR, and a heads-up about a landing page
that drops the ad ids.

(Dec 23 2026) Two groups of checks run together: these ("is the chain working")
and backend_checks ("is every value the right one, is the server healthy"),
marked group "backend". A check that is ok only because it couldn't judge is
marked `blind`. A check that raises is recorded as failed, never left out.
"""
import datetime as dt
import inspect
import json
import logging
import math
import shutil
import time
import traceback
from typing import Any, Optional

import attribution
import backend_checks
import config
import db
import ipstats
import meta_ads
import meta_capi
import pnl
import shopify
import tracking

log = logging.getLogger("tracker.watchdog")

RANK = {"ok": 0, "warn": 1, "fail": 2}
EMQ_REFRESH_SECONDS = 6 * 3600
# Shopify's visit history is asked about with a real order this often when no
# sale has asked recently.
JOURNEY_PROBE_SECONDS = 6 * 3600
# Warn when more of the week's new sales than this were credited from the
# buyer's first visit only (the tracker saw no later click).
FIRST_VISIT_SHARE_WARN = 0.20
# The P&L re-reads Shopify hourly, so an order is held up to it once it is this old.
PNL_SETTLE_SECONDS = 2 * 3600
# Statuses the P&L takes out of revenue or reduces by a refund: not compared.
PNL_SKIP_STATUSES = ("refunded", "partially_refunded", "voided")
# A failed order is worth a "send it?" proposal after this many tries (or 30 minutes).
RESEND_PROPOSAL_ATTEMPTS = 3
# webhook_good: the last answer Shopify actually gave, kept through a failed re-check.
_state = {"emq_at": 0.0, "webhook_at": 0.0, "webhook": None, "webhook_good": None}


def ago(ts: Optional[float]) -> str:
    if not ts:
        return "never"
    s = max(0, int(time.time() - ts))
    if s < 90:
        return "just now"
    if s < 5400:
        return f"{s // 60} min ago"
    if s < 172800:
        return f"{s // 3600} h ago"
    return f"{s // 86400} days ago"


def _c(cid: str, name: str, status: str, detail: str, group: str = "", blind: bool = False) -> dict:
    """One check's verdict. `group` is absent on the tracking checks ("backend": backend_checks).
    `blind`: ok only because it couldn't judge. Stored runs from before have neither."""
    out = {"id": cid, "name": name, "status": status, "detail": detail}
    if group:
        out["group"] = group
    if blind and status == "ok":
        out["blind"] = True
    return out


def label(check: dict) -> str:
    """A check's name in an alert, saying which part it is about."""
    name = str(check.get("name") or check.get("id") or "")
    return f"Back end: {name}" if check.get("group") == backend_checks.GROUP else name


def worst(checks: list[dict]) -> str:
    return max((c["status"] for c in checks), key=lambda s: RANK[s], default="ok")


def pixel_name(pixel_id: str) -> str:
    """What the owner calls a dataset: META_PIXEL_NAME(_n) when set, else
    Meta's own name for it, else the default for its id (Core Club, Eczema),
    else its id."""
    main = pixel_id == config.META_PIXEL_ID
    return (config.PIXEL_NAME_OVERRIDES.get(pixel_id) or db.kv_get(f"pixel_name:{pixel_id}")
            or config.DEFAULT_PIXEL_NAMES.get(pixel_id) or ("Main pixel" if main else f"Pixel {pixel_id}"))


def pixel_label(pixel_id: str) -> str:
    return f"{pixel_name(pixel_id)} ({'main' if pixel_id == config.META_PIXEL_ID else 'backup'})"


def _score(entry: Any) -> Optional[float]:
    s = entry.get("score") if isinstance(entry, dict) else None
    ok = isinstance(s, (int, float)) and not isinstance(s, bool) and math.isfinite(s)
    return float(s) if ok else None


def emq_event(scores: Any) -> Optional[str]:
    """The event whose match quality speaks for a pixel: Purchase once Meta
    scores it, else the best-scored event, else None (nothing scored yet).
    The hub's quality card and this watchdog check both use it, so they agree."""
    scored = {ev: _score(v) for ev, v in (scores.items() if isinstance(scores, dict) else [])}
    scored = {ev: v for ev, v in scored.items() if v is not None}
    if not scored:
        return None
    return "Purchase" if "Purchase" in scored else max(scored, key=lambda ev: scored[ev])


async def _webhook_check() -> dict:
    if not config.PUBLIC_URL:
        return _c("webhook", "Instant order notifications", "warn",
                  "PUBLIC_URL is not set; new orders arrive by polling within a minute instead.")
    if _state["webhook"] is None or time.time() - _state["webhook_at"] > 3600:
        address = f"{config.PUBLIC_URL}/webhooks/shopify"
        try:
            resp = await shopify._request("GET", "webhooks.json", params={"topic": "orders/create", "limit": 250})
            found = any(w.get("address") == address for w in resp.json().get("webhooks", []))
            _state["webhook"] = _c("webhook", "Instant order notifications", "ok" if found else "warn",
                                   "Shopify notifies the tracker the moment an order is placed." if found else
                                   "Shopify isn't notifying the tracker; orders still arrive by polling within a minute.")
            _state["webhook_good"] = _state["webhook"]
            _state["webhook_at"] = time.time()
        except Exception as e:
            # One network blip must not pin this at "warn" for an hour: keep the
            # last real answer, if there is one, and ask again on the next run.
            _state["webhook"] = _state["webhook_good"] or _c(
                "webhook", "Instant order notifications", "warn",
                f"Couldn't check with Shopify ({type(e).__name__}).")
            _state["webhook_at"] = time.time() - 3600 + config.WATCHDOG_INTERVAL_SECONDS
    return _state["webhook"]


async def _orders_check(now: float) -> dict:
    name = "Every order accounted for"
    try:
        since = dt.datetime.fromtimestamp(now - 86400, dt.timezone.utc).isoformat(timespec="seconds")
        orders = await shopify.list_orders_since(since)
    except Exception as e:
        return _c("orders", name, "warn", f"Couldn't list today's orders from Shopify ({type(e).__name__}).")
    start = float(db.kv_get("tracking_start") or 0)
    stored = db.orders_by_id([str(o["id"]) for o in orders])
    missing, failed, stuck = [], [], []
    counts = {"sent": 0, "skipped": 0, "pending": 0}
    for o in orders:
        created = tracking._parse_time(o.get("created_at")) or now
        row = stored.get(str(o["id"]))
        if row is None:
            if created >= start and now - created > 900:
                missing.append(o.get("name") or str(o["id"]))
            continue
        if row["status"] == "failed":
            failed.append(row["order_name"] or row["order_id"])
        elif row["status"] == "pending" and now - row["received_at"] > 1800:
            stuck.append(row["order_name"] or row["order_id"])
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    if missing or failed or stuck:
        parts = []
        if missing:
            parts.append(f"not picked up: {', '.join(missing[:5])}")
        if failed:
            parts.append(f"failed to reach Meta (retrying): {', '.join(failed[:5])}")
        if stuck:
            parts.append(f"waiting over 30 min: {', '.join(stuck[:5])}")
        return _c("orders", name, "fail", "; ".join(parts))
    if not orders:
        return _c("orders", name, "ok", "No orders in the last 24 hours.", blind=True)
    return _c("orders", name, "ok",
              f"{len(orders)} orders in 24 h: {counts['sent']} sent to Meta, {counts['skipped']} skipped on purpose"
              + (f", {counts['pending']} being processed" if counts.get("pending") else "") + ".")


def _refund_pending(o: dict) -> bool:
    """A refund Shopify recorded while its money is still on the way back: the
    order stays "paid" but its current subtotal has dropped (#c4158, Oct 10:
    refunded in full, still "paid", the P&L rightly at $0). Like a refunded
    order, it isn't compared."""
    try:
        return float(o["current_subtotal_price"]) < float(o.get("subtotal_price") or 0) - 0.01
    except (KeyError, TypeError, ValueError):
        return False


async def _pnl_revenue_check(now: float) -> dict:
    """Every order of the last day, once the P&L has had time to read it, must
    be counted in the P&L at what the customer paid for the goods (Shopify's
    subtotal: after discounts, before shipping and tax). Bundle discounts once
    sat in a field the P&L didn't read and it counted every bundle order at full
    price for days. A mismatch fails the check and asks the P&L to re-read
    Shopify (at most hourly); its sync then sets each order to Shopify's subtotal."""
    name = "P&L revenue matches Shopify"
    try:
        since = dt.datetime.fromtimestamp(now - 86400, dt.timezone.utc).isoformat(timespec="seconds")
        orders = await shopify.list_orders_since(since)
        counted = await pnl.order_revenue()
    except pnl.PnlError as e:
        return _c("pnl_revenue", name, "warn", f"Couldn't read the P&L to compare: {e}")
    except Exception as e:
        return _c("pnl_revenue", name, "warn", f"Couldn't list the day's orders from Shopify ({type(e).__name__}).")
    off, missing, checked = [], [], 0
    for o in orders:
        created = tracking._parse_time(o.get("created_at")) or now
        if _refund_pending(o):
            continue
        if o.get("test") or o.get("cancelled_at") or o.get("financial_status") in PNL_SKIP_STATUSES                 or now - created < PNL_SETTLE_SECONDS or created <= counted["covers_since"]:
            continue
        label = o.get("name") or str(o.get("id"))
        try:
            shop = round(float(o.get("subtotal_price")), 2)
        except (TypeError, ValueError):
            continue
        ours = counted["orders"].get(label)
        checked += 1
        if ours is None:
            missing.append(label)
        elif abs(ours - shop) >= 0.02:
            off.append((label, ours, shop))
    if not off and not missing:
        if not checked:
            return _c("pnl_revenue", name, "ok", "No order old enough to compare yet.", blind=True)
        return _c("pnl_revenue", name, "ok",
                  f"All {checked} orders of the last day are in the P&L at exactly Shopify's amount.")
    asked = await pnl.resync_shopify(dt.datetime.fromtimestamp(now - 2 * 86400, config.store_tz()).date().isoformat())
    parts = []
    if off:
        gap = sum(ours - shop for _, ours, shop in off)
        parts.append(f"{len(off)} order(s) counted at a different amount than Shopify "
                     f"({'over' if gap > 0 else 'under'} by ${abs(gap):,.2f}): "
                     + ", ".join(f"{n} ${a:,.2f} vs ${b:,.2f}" for n, a, b in off[:5]))
    if missing:
        parts.append(f"not in the P&L: {', '.join(missing[:5])}")
    parts.append({"sent": "asked the P&L to re-read Shopify", "recent": "the P&L was asked to re-read Shopify within the hour",
                  "failed": "couldn't reach the P&L to ask it to re-read Shopify"}[asked])
    return _c("pnl_revenue", name, "fail", "; ".join(parts) + ".")


# "Visitors' own addresses". Until Dec 23 2026 Meta was given Railway's proxy as every visitor's IP, and
# nothing caught it: every check only asked whether an address was there.
# cdc355a's commit time plus 10 minutes for the deploy: sessions seen before it hold the proxy address.
ADDRESS_FIX_AT = 1798032683 + 600
ADDRESS_WINDOW_SECONDS = 48 * 3600     # how far back visitors are compared per address
ADDRESS_MIN_REQUESTS = 30              # fewer recorded requests than this give no verdict
ADDRESS_FALLBACK_WARN = 0.10           # share of requests where the host named nobody: a warning above this...
ADDRESS_FALLBACK_FAIL = 0.50           # ...and a failure above this
ADDRESS_BUSIEST_DROPPED = 3            # busiest addresses left out: a bot, or this office's own test browsing
ADDRESS_MIN_VISITORS = 150             # fewer visitors than this give no verdict
ADDRESS_RATIO_WARN = 2.5               # visitors per address: a warning from here (healthy is 1.0 to 1.5)...
ADDRESS_RATIO_FAIL = 4.0               # ...and a failure from here (with the bug, real days read 2.4 to 7)


def _visitor_ips_check(now: float) -> dict:
    """Is each visitor's own address reaching the tracker? Two signals, the worse one wins: how the
    address was picked on recent event requests (ipstats), and how many visitors share an address."""
    name = "Visitors' own addresses"
    picks = ipstats.recent()
    m, x = len(picks), picks.count(ipstats.FALLBACK)
    host = "ok"
    if m >= ADDRESS_MIN_REQUESTS:
        host = "fail" if x / m > ADDRESS_FALLBACK_FAIL else "warn" if x / m > ADDRESS_FALLBACK_WARN else "ok"

    rows = db.sessions_per_ip(max(now - ADDRESS_WINDOW_SECONDS, ADDRESS_FIX_AT))[ADDRESS_BUSIEST_DROPPED:]
    n, d = sum(count for _, count in rows), len(rows)
    shared = "ok"
    if n >= ADDRESS_MIN_VISITORS:
        shared = "fail" if n / d >= ADDRESS_RATIO_FAIL else "warn" if n / d >= ADDRESS_RATIO_WARN else "ok"

    status = max(host, shared, key=lambda s: RANK[s])
    problems = []
    if host != "ok":
        problems.append(f"On {x} of the last {m} requests the host did not name the visitor, so the tracker fell back "
                        "to the forwarded list, which can be the host's own proxy.")
    if shared != "ok":
        problems.append(f"{n} visitors in 48 h share only {d} addresses.")
    if status == "fail":
        meaning = ("Meta is probably getting the host's proxy address instead of each visitor's own, as it did until "
                   "Dec 23 2026." if shared == "fail" else
                   "Meta may be getting a shared address instead of each visitor's own.")
        return _c("visitor_ips", name, status,
                  " ".join([*problems, meaning, "Open /admin/net to see what the tracker picks."]))
    if status == "warn":
        return _c("visitor_ips", name, status, " ".join([
            *problems, "It is worth a look: Meta may be getting a shared address instead of each visitor's own.",
            "Open /admin/net to see what the tracker picks."]))

    if not m:
        named = ""
    elif x:
        named = f"the host named the visitor on {m - x} of the last {m} requests."
    else:
        named = f"the host named the visitor on all of the last {m} requests."
    if n >= ADDRESS_MIN_VISITORS:
        detail = f"{n} visitors in 48 h came from {d} different addresses" + (f", and {named}" if named else ".")
    else:
        detail = f"Too few visitors in 48 h to compare addresses yet ({n})." + (
            f" T{named[1:]}" if named else "")
    return _c("visitor_ips", name, status, detail, blind=n < ADDRESS_MIN_VISITORS)


def _delivery_check(pixel: dict, now: float) -> dict:
    pid = pixel["pixel_id"]
    stats = db.event_stats(now - 86400, pid)["by_event"]
    sent = sum(v.get("sent", 0) for v in stats.values())
    failed = sum(v.get("failed", 0) for v in stats.values())
    label = pixel_label(pid)
    last = db.last_sent_at(pid)
    if failed and failed > 0.05 * (failed + sent):
        return _c(f"pixel:{pid}", label, "fail",
                  f"{failed} of {failed + sent} events were rejected in 24 h. Check this pixel's access token.")
    if failed:
        return _c(f"pixel:{pid}", label, "warn", f"{sent} events accepted, {failed} not delivered in 24 h "
                  "(a network timeout is sent again for 24 hours; a refusal from Meta is not).")
    if not sent:
        return _c(f"pixel:{pid}", label, "warn", "Nothing sent in the last 24 hours.")
    return _c(f"pixel:{pid}", label, "ok", f"{sent} events accepted by Meta in 24 h, last {ago(last)}.")


def _emq_check(pixel: dict) -> Optional[dict]:
    pid = pixel["pixel_id"]
    raw = db.kv_get(f"emq:{pid}")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    scores = data.get("scores") or {}
    event = emq_event(scores)
    if event is None:
        return _c(f"emq:{pid}", f"Match quality · {pixel_label(pid)}", "ok",
                  "Meta hasn't scored this pixel yet.", blind=True)
    score = _score(scores[event])
    status = "ok" if score >= 7 else "warn" if score >= 5 else "fail"
    return _c(f"emq:{pid}", f"Match quality · {pixel_label(pid)}", status,
              f"{event} scored {score:.1f}/10 by Meta ({ago(data.get('taken_at'))}).")


def _stripped_arrivals(now: float) -> tuple[int, list[dict]]:
    """(Meta ad arrivals in 24 h, those whose utm tags came without any ad id).
    Only real ad clicks count as stripped: a tagged link with no click id was
    typed or shared by hand, not an ad whose landing page lost the ids."""
    arrivals = db.ad_arrivals(now - 86400)
    return len(arrivals), [a for a in arrivals if a.get("ids_stripped") and a.get("click")]


def _where(stripped: list[dict]) -> list[str]:
    """The sites that sent the stripped arrivals, most first (when the pixel knows)."""
    hosts: dict[str, int] = {}
    for a in stripped:
        if a.get("ref"):
            hosts[a["ref"]] = hosts.get(a["ref"], 0) + 1
    return sorted(hosts, key=lambda h: -hosts[h])


def _stripped_check(now: float) -> dict:
    name = "Ad tags without an ad ID"
    total, stripped = _stripped_arrivals(now)
    if not stripped:
        return _c("stripped", name, "ok",
                  f"None of the {total} visits from Meta ads in 24 h lost their ad ID on the way." if total else
                  "No visit from a Meta ad in the last 24 hours.", blind=not total)
    hosts = _where(stripped)
    where = f" through {', '.join(hosts[:2])}" if hosts else ""
    # Links name the ad and its ad set in either order, and some pages turn spaces into "+":
    # the name most of these visits share is their ad set.
    names: dict[str, int] = {}
    for a in stripped:
        for k in ("adset_name", "ad_name"):
            n = str(a.get(k) or "").replace("+", " ").strip()
            if n:
                names[n] = names.get(n, 0) + 1
    top = max(names, key=lambda k: names[k]) if names else ""
    from_sets = f" Mostly from {top} ({names[top]})." if top and names[top] > 1 else ""
    return _c("stripped", name, "warn",
              f"{len(stripped)} of {total} visits from Meta ads in 24 h came{where} with the ad's name tags "
              f"but no ad ID.{from_sets} Their sales are matched to ads by name, which is less exact. The landing "
              "page between the ad and the store should pass every link setting on.")


def _stand_in_check(now: float) -> dict:
    """Ad links whose website URL holds a stand-in for Meta's click id
    (?fbclid=fbclid): Meta then never adds its own, so it can't credit those ads
    with the store's add-to-carts and checkouts, only with sales it matches by
    email. Information, not a fault: the tracker never sends the stand-in and
    still credits each sale to its ad by the ad's id. The owner keeps sperm 2's
    links as they are (Oct 5 2026), so this names them and stays green."""
    name = "Meta's click ID on ad visits"
    bad = db.stand_in_clicks(now - 86400)
    if not bad:
        return _c("click_ids", name, "ok", "No ad link in 24 h replaced Meta's click ID with a stand-in.")
    parts = []
    for b in bad[:3]:
        camp = b.get("campaign") or b.get("campaign_id") or "a campaign"
        parts.append(f'"{camp}" ({b.get("n", 0)} visit{"s" if b.get("n", 0) != 1 else ""})')
    value = bad[0].get("value") or "fbclid"
    return _c("click_ids", name, "ok",
              f"Visits from {', '.join(parts)} in 24 h came with fbclid={value} from the ads' website URL, so Meta "
              "added no click ID. Their add to carts and checkouts wait for the shopper's email at checkout and go "
              "to Meta with it, so Meta can credit them to the ad the way it credits the sale; without an email "
              "they go after 2 hours as they are. Sales are credited by the ad ID in the link, when it carries one "
              f"(see \"Ad links name their ad\"). New ads: leave ?fbclid={value} out of the website URL.")


def _link_tag_check(now: float) -> dict:
    """How often Facebook puts its own tag where the click ID belongs, and how often the click survived."""
    total, kept = db.tag_visits(now - 86400)
    return _c("link_tags", "Facebook link tags", "ok",
              f"{total} visits in 24 h came with a Facebook tag instead of a click ID; a real ad click was "
              f"kept on {kept} of them." if total else
              "No visit in 24 h came with a Facebook tag instead of a click ID.")


DISK_WARN_FREE = 0.25                # the database volume's free share that is a warning...
DISK_FAIL_FREE = 0.10                # ...and a failure: the tracker stops saving when the volume is full


def _disk() -> tuple[str, str]:
    """(status, note) for the space left where the database lives."""
    try:
        u = shutil.disk_usage(config.DATA_DIR)
    except OSError:
        return "ok", ""
    if not u.total:
        return "ok", ""
    free = u.free / u.total
    note = f" Volume: {u.used / 1_048_576:,.0f} MB used of {u.total / 1_048_576:,.0f} MB ({round(100 * free)}% free)."
    if free < DISK_WARN_FREE:
        note += " The tracker stops saving when it is full: add space to the volume in Railway."
    return ("fail" if free < DISK_FAIL_FREE else "warn" if free < DISK_WARN_FREE else "ok"), note


# Dec 10 2026: an Instagram-profile engagement ad isn't a sales link; it no longer turns the tracker red.
# Ads whose link is a social profile or a chat (nobody can tag it, nobody buys there) and ads of a
# campaign that doesn't aim at sales or visits are left out of the link checks. A row read before the
# objective was kept has none: it still counts.
OFF_SITE_HOSTS = ("instagram.com", "facebook.com", "fb.com", "m.me", "wa.me")
SALES_OBJECTIVES = ("OUTCOME_SALES", "OUTCOME_TRAFFIC", "OUTCOME_LEADS", "CONVERSIONS", "LINK_CLICKS")


def sells_here(row: dict) -> bool:
    """False for an ad that isn't meant to sell on our site: its link is an Instagram or Facebook
    page, Messenger or WhatsApp, or its campaign's objective isn't sales, traffic or leads."""
    host = attribution._host(row.get("link"))
    if any(host == h or host.endswith("." + h) for h in OFF_SITE_HOSTS):
        return False
    objective = str(row.get("objective") or "").upper()
    return not objective or objective in SALES_OBJECTIVES


def _ad_path(r: dict) -> str:
    return " \u203a ".join(x for x in (r.get("campaign_name"), r.get("adset_name"), r.get("ad_name")) if x)


def _some(rows: list[dict], n: int = 4) -> str:
    shown = ", ".join(_ad_path(r) for r in rows[:n])
    return shown + (f" and {len(rows) - n} more" if len(rows) > n else "")


async def _ad_links_check() -> Optional[dict]:
    """Every ad Meta can serve, by the link its clicks get (meta_ads.ad_links).
    URL parameters that don't carry the ad's id or name send shoppers the
    tracker can credit only to "a Meta ad" (#c4085: the "top" ads had no URL
    parameters at all): a fault, named before it costs a sale. A website URL
    with ?fbclid=fbclid in it makes Meta add no click ID, so Meta can't credit
    that ad's add to carts and checkouts until the shopper's email: a warning.
    Ads the owner points at google.com on purpose after a rejection are left out.
    None when no ad account is set up."""
    if not config.META_AD_ACCOUNT_IDS:
        return None
    name = "Ad links name their ad"
    rows = await meta_ads.ad_links()
    err = meta_ads.links_error()
    if err:
        return _c("ad_links", name, "warn", f"The ads' links couldn't be read from Meta: {err}")
    rows = [r for r in rows if r.get("live", True) and sells_here(r)]    # ads that can't deliver (paused campaign...) can't send a sale
    left_out = [r for r in rows if r.get("placeholder")]
    rows = [r for r in rows if not r.get("placeholder")]
    unnamed = [r for r in rows if (r.get("link") or r.get("post")) and not r.get("names_ad")]
    fake = [r for r in rows if r.get("stand_in")]
    if not unnamed and not fake:
        note = (f" Left out: {len(left_out)} placeholder link{'s' if len(left_out) != 1 else ''} to google.com "
                "(account protection)." if left_out else "")
        return _c("ad_links", name, "ok",
                  f"All {len(rows)} live ads' links name their ad and leave Meta's click ID to Meta." + note)
    parts = []
    if unnamed:
        n = len(unnamed)
        parts.append(f"{n} live ad{'s' if n != 1 else ''} without URL parameters naming the ad: {_some(unnamed)}. "
                     "A sale from them can only be credited to a Meta ad, not to the ad. In Ads Manager, give each "
                     "the same URL parameters as the other ads (they end in ad_id=" + "{{ad.id}}" + ").")
    if fake:
        n = len(fake)
        parts.append(f"{n} live ad{'s' if n != 1 else ''} with ?fbclid={fake[0]['stand_in']} in the website URL: "
                     f"{_some(fake)}. Meta may add no click ID to their visits, so it credits their add to carts "
                     "and checkouts only once the shopper types an email. Take the ?fbclid=... out of the website URL.")
    # Stand-in links alone are information, not a fault: the owner fixes the ads he wants to (Oct 6 2026:
    # sperm's NB7-a stays as it is), every sale is still named by the ad ID in the link, and the panel
    # shouldn't sit amber for a choice he has made. Ads that can't be named stay a failure.
    return _c("ad_links", name, "fail" if unnamed else "ok", " ".join(parts))


# Nov 14 2026: twice in a week (Nov 10 and Nov 11) a landing page was re-uploaded to Netlify without
# the tracking and nobody knew until sales came in with no ad. Every page the live ads link to, off
# the store, is fetched and must hold the pixel, the server copy (/lp) and the tag passthrough.
LANDING_TTL = 900                    # a page is fetched again this often
LANDING_MAX = 16 * 1024 * 1024       # bytes read of one page (the presale page is 5 MB)
LANDING_MARKS = (("the Meta pixel", lambda: f"fbq('init', '{config.META_PIXEL_ID}')"),
                 ("the server copy of its events", lambda: "/lp'"),
                 ("the script that carries the ad's tags to the store", lambda: "core_click_params"))
_landing_seen: dict[str, tuple[float, Optional[list]]] = {}


def landing_pages(rows: list[dict]) -> dict[str, int]:
    """The landing pages (scheme://host/path) the live ads link to, off the store, and how many
    ads link to each. google.com placeholders and existing-post ads (no link) are left out."""
    out: dict[str, int] = {}
    for r in rows:
        link = str(r.get("link") or "")
        if not r.get("live", True) or r.get("placeholder") or not link.lower().startswith(("http://", "https://")):
            continue
        if not sells_here(r):
            continue
        host = attribution.referrer_host(link)          # "" for the store itself
        if not host:
            continue
        page = link.split("?")[0].split("#")[0]
        out[page] = out.get(page, 0) + 1
    return out


async def _fetch_page(url: str) -> Optional[str]:
    """The page's HTML (up to LANDING_MAX), or None when it can't be read."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=40, follow_redirects=True, headers={
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) CoreHQ-check"}) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return None
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) >= LANDING_MAX:
                        break
        return bytes(buf).decode("utf-8", "replace")
    except Exception as e:
        log.info("landing page %s: %s", url, type(e).__name__)
        return None


def missing_tracking(html: str) -> list[str]:
    """Which parts of the tracking a landing page's HTML lacks (plain words)."""
    return [label for label, mark in LANDING_MARKS if mark() not in html]


async def _landing_pages_check(now: float) -> Optional[dict]:
    name = "Landing pages are tracked"
    if not config.META_AD_ACCOUNT_IDS or not config.META_PIXEL_ID:
        return None
    pages = landing_pages(meta_ads.cached_links())
    if not pages:
        return _c("landing_pages", name, "ok", "No live ad links to a landing page off the store.",
                  blind=not meta_ads.cached_links())
    bad, unread = [], []
    for page, n in sorted(pages.items(), key=lambda kv: -kv[1])[:8]:
        at, missing = _landing_seen.get(page, (0.0, None))
        if now - at > LANDING_TTL:
            html = await _fetch_page(page)
            missing = None if html is None else missing_tracking(html)
            _landing_seen[page] = (now, missing)
        if missing is None:
            unread.append(page)
        elif missing:
            ours = attribution.landing_host(attribution.referrer_host(page))
            bad.append(f"{page} ({n} live ad{'s' if n != 1 else ''}) " + (
                f"is missing {', '.join(missing)}" if ours else "is not one of our pages: it has none of our tracking"))
    if bad:
        return _c("landing_pages", name, "fail",
                  "; ".join(bad) + ". Sales from these ads arrive with no ad name and Meta sees no visit. "
                  "For one of our pages, upload its tracked version again; for another site, fix the ad's website URL.")
    if unread:
        return _c("landing_pages", name, "warn", f"Couldn't open {', '.join(unread)} to check its tracking.")
    return _c("landing_pages", name, "ok",
              f"All {len(pages)} landing page{'s' if len(pages) != 1 else ''} the live ads link to carry the pixel, "
              "the server copy and the tag passthrough: " + ", ".join(sorted(pages)) + ".")


UNNAMED_GRACE = 3600                 # a sale gets this long for the checks that name it before it is listed
NAME_RETRY = 900                     # a Meta sale naming no ad is tried again this often, hub open or not
_name_tried: dict[str, float] = {}


async def _name_unnamed_sales(now: float) -> int:
    """Try to name the Meta sales sent with a click that name no ad (Meta's own
    per-ad report, Shopify's visit record, a hand-off), every NAME_RETRY, so it
    happens even while nobody has the hub open. Nothing is sent. How many it named."""
    named = 0
    for r in db.orders_since(now - tracking.META_CREDIT_DAYS * 86400, ("sent",)):
        rec = r["attribution"]
        if r["kind"] != "purchase" or not attribution.needs_identity(rec):
            continue
        if now - _name_tried.get(r["order_id"], 0) < NAME_RETRY:
            continue
        _name_tried[r["order_id"]] = now
        try:
            named += bool(await tracking.refresh_identity(r["order_json"], rec))
        except Exception as e:
            log.info("naming order %s failed: %s", r["order_id"], type(e).__name__)
    return named


def _unnamed_sales_check(now: float) -> dict:
    """New sales credited to Meta whose record names no ad, ad set or campaign
    (#c4054, #c4085: the shopper's link carried a click ID and nothing else).
    The tracker keeps re-checking them for REALIGN_DAYS as the ads' links and
    late pixel events come in; one still unnamed after UNNAMED_GRACE is listed
    here, so a sale can't sit unseen. Sent to Meta all the same, with the
    shopper's details, so Meta credits it by its own match."""
    name = "Meta sales that name their ad"
    days = tracking.REALIGN_DAYS
    meta = [r for r in db.orders_since(now - days * 86400, ("sent",))
            if r["kind"] == "purchase" and isinstance(r["attribution"], dict) and r["attribution"].get("meta")]
    if not meta:
        return _c("unnamed_sales", name, "ok", f"No new sale credited to Meta in the last {days} days yet.",
                  blind=True)
    loose = [r for r in meta
             if not any(r["attribution"].get(k) for k in ("ad_id", "ad_name", "adset_name", "campaign_name"))
             and now - float(r.get("received_at") or 0) > UNNAMED_GRACE]
    if not loose:
        return _c("unnamed_sales", name, "ok",
                  f"All {len(meta)} new sales credited to Meta in {days} days name their ad, or at least its ad set.")
    shown = ", ".join(str(r["order_json"].get("name") or r["order_id"]) for r in loose[:6])
    return _c("unnamed_sales", name, "warn",
              f"{len(loose)} of {len(meta)} new sales credited to Meta in {days} days name no ad: {shown}. Their link "
              "carried a click ID but nothing to tell the ad apart (see \"Ad links name their ad\"). Meta still "
              "got each sale with the shopper's details, so it credits it by its own match.")


async def _journey_check(now: float) -> dict:
    name = "Shopify visit history"
    st = tracking.journey_status()
    if not st or now - float(st.get("at") or 0) > JOURNEY_PROBE_SECONDS:
        # No sale asked recently: ask about the newest order on record.
        recent = db.orders_since(now - 7 * 86400, ("sent", "skipped", "pending", "failed"))
        if recent:
            await tracking.journey_for(recent[-1]["order_json"])
            st = tracking.journey_status()
    if not st:
        return _c("journey", name, "ok", "Not checked yet: it is read with the next order.", blind=True)
    if st.get("ok"):
        return _c("journey", name, "ok", "Shopify shares each buyer's visits, so a sale gets its last ad click "
                                         f"even when the storefront pixel missed it. Last read {ago(st.get('at'))}.")
    return _c("journey", name, "warn", str(st.get("detail") or "Shopify's visit history couldn't be read."))


def _first_visit_check(now: float) -> dict:
    name = "Sales credited from a first visit only"
    sales = [r for r in db.orders_since(now - 7 * 86400, ("sent",)) if r["kind"] == "purchase"]
    if not sales:
        return _c("first_visit", name, "ok", "No new sale sent to Meta in the last 7 days yet.", blind=True)
    first = sum(1 for r in sales if (r["attribution"] or {}).get("source") in ("first_visit", "first_visit_unverified"))
    share = first / len(sales)
    detail = (f"{first} of {len(sales)} new sales in 7 days ({round(100 * share)}%) were credited from the "
              "buyer's first visit only, because no later ad click was seen.")
    if share > FIRST_VISIT_SHARE_WARN:
        return _c("first_visit", name, "warn", detail + " Check that the storefront pixel is connected and that "
                                                        "Shopify visit history can be read.")
    return _c("first_visit", name, "ok", detail)


def _meta_vs_store_check(rows: list[dict], now: float) -> dict:
    """Informational: on how many ads today Meta's purchase count and the
    store's confirmed sales (new sales the tracker credited to that ad) differ."""
    name = "Meta vs store sales per ad"
    midnight = dt.datetime.combine(dt.datetime.now(config.store_tz()).date(), dt.time(),
                                   tzinfo=config.store_tz()).timestamp()
    store: dict[str, int] = {}
    for r in db.orders_since(midnight - 3 * 86400, ("sent", "skipped", "pending", "failed")):
        o, credit = r["order_json"], r["attribution"] or {}
        if (tracking._parse_time(o.get("created_at")) or 0) >= midnight and credit.get("meta") \
                and credit.get("ad_id") and tracking.is_new_sale(o, r["reported"] or ""):
            store[str(credit["ad_id"])] = store.get(str(credit["ad_id"]), 0) + 1
    meta: dict[str, float] = {}
    for row in rows:
        if row.get("ad_id"):
            meta[str(row["ad_id"])] = meta.get(str(row["ad_id"]), 0.0) + (row.get("meta_purchases") or 0.0)
    ads = {a for a, v in meta.items() if v} | set(store)
    differ = [a for a in ads if round(meta.get(a, 0.0)) != store.get(a, 0)]
    if not ads:
        return _c("meta_vs_store", name, "ok", "No ad sales today yet, in Meta or in the store.", blind=True)
    if not differ:
        return _c("meta_vs_store", name, "ok",
                  f"Today Meta's purchase count matches the store's confirmed sales on all {len(ads)} ads with sales.")
    return _c("meta_vs_store", name, "ok",
              f"Today {len(differ)} of {len(ads)} ads with sales show a different purchase count in Meta than the "
              "store confirmed. Meta also counts view and estimated sales, so some difference is normal.")


def _storage_check() -> dict:
    problem = config.data_dir_problem()
    disk_status, disk_note = _disk()
    return _c("storage", "Storage", "fail" if problem else disk_status,
              problem or ("History is saved on the Railway volume and survives restarts." + disk_note))


def _settings_check() -> dict:
    missing = config.missing_required()
    settings = missing + config.EXTRA_PIXEL_PROBLEMS
    return _c("settings", "Settings", "fail" if missing else "warn" if settings else "ok",
              "; ".join(settings) if settings else
              ("Live: sending to Meta for real." if not config.META_TEST_EVENT_CODE
               else "Test mode: events only show in Events Manager > Test events."))


def _pixel_check(now: float) -> dict:
    last = db.last_pixel_seen()
    if last is None:
        return _c("pixel", "Storefront pixel", "fail", "The storefront has never reported a visit.")
    age = now - last
    status = "ok" if age <= 2 * 3600 else "warn" if age <= 6 * 3600 else "fail"
    return _c("pixel", "Storefront pixel", status, f"Last shopper activity {ago(last)}.")


def _shopify_check(now: float) -> dict:
    last_poll = float(db.kv_get("last_poll_ok") or 0)
    return _c("shopify", "Shopify connection", "ok" if now - last_poll <= 900 else "fail",
              f"Order list read {ago(last_poll)}." if last_poll else "Shopify has never answered.")


def _renewals_check(now: float) -> dict:
    bad = db.renewal_orders_sent_as_purchase(now - 7 * 86400)
    # The owner calls subscription rebills MRR; the check id stays "renewals".
    return _c("renewals", "MRR kept out of sales", "fail" if bad else "ok",
              f"Sent as Purchase by mistake: {', '.join(bad[:5])}" if bad else
              "MRR orders go to Meta as SubscriptionRenewal, never as Purchase.")


def _details_check(now: float) -> dict:
    keys = db.purchase_match_keys(now - 7 * 86400)
    if not keys:
        return _c("details", "Customer details on sales", "ok", "No live sale in the last 7 days yet.", blind=True)
    pct = {k: round(100 * sum(1 for m in keys if k in m.split(",")) / len(keys))
           for k in ("em", "ph", "client_ip_address", "client_user_agent", "fbc")}
    weak = [k for k in ("em", "client_ip_address", "client_user_agent") if pct[k] < 90]
    return _c("details", "Customer details on sales", "warn" if weak else "ok",
              f"Of {len(keys)} sales in 7 days: email {pct['em']}%, phone {pct['ph']}%, "
              f"IP {pct['client_ip_address']}%, browser {pct['client_user_agent']}%, "
              f"ad click {pct['fbc']}%.")


async def _ad_spend_checks(now: float) -> list[dict]:
    if not config.META_AD_ACCOUNT_IDS:
        return [_c("ads", "Ad spend connection", "warn",
                   "Not connected yet: add META_ADS_TOKEN and META_AD_ACCOUNT_IDS to see spend and ROAS.")]
    today = dt.datetime.now(config.store_tz()).date().isoformat()
    ins = await meta_ads.ad_insights(today, today)
    out = [_c("ads", "Ad spend connection", "ok" if ins["connected"] else "warn",
              f"Reading spend and sales per ad from {len(config.META_AD_ACCOUNT_IDS)} ad account(s)."
              if ins["connected"] else ins["error"])]
    if ins["connected"]:
        out += await _guard("meta_vs_store", "Meta vs store sales per ad", lambda: _todays_ad_sales(ins["rows"], now))
    return out


def _todays_ad_sales(rows: list[dict], now: float) -> dict:
    import evoria                               # Core's sales against Core's ads only
    evo, camps = evoria.ad_ids(), evoria.campaign_ids()
    return _meta_vs_store_check([r for r in rows if not evoria.owns(r, evo, camps)], now)


def _crashed(cid: str, name: str, e: BaseException) -> dict:
    """A check that raised counts as failed. The log gets the place, never the message."""
    where = traceback.extract_tb(e.__traceback__)[-1] if e.__traceback__ else None
    log.error("check %s crashed: %s at %s", cid, type(e).__name__, f"line {where.lineno}" if where else "?")
    return _c(cid, name, "fail", f"This check crashed ({type(e).__name__}).")


async def _guard(cid: str, name: str, fn) -> list[dict]:
    """The checks `fn` gives (one, a list, or none when it doesn't apply), or the record that it
    crashed. One crashing check never stops the others."""
    try:
        got = fn()
        if inspect.isawaitable(got):
            got = await got
    except Exception as e:
        return [_crashed(cid, name, e)]
    return got if isinstance(got, list) else [got] if got else []


def _destinations() -> list[dict]:
    try:
        return meta_capi.destinations()
    except Exception:
        return []


async def run_checks() -> list[dict]:
    now = time.time()
    checks: list[dict] = []

    async def add(cid: str, name: str, fn) -> None:
        checks.extend(await _guard(cid, name, fn))

    await add("storage", "Storage", _storage_check)
    await add("settings", "Settings", _settings_check)
    await add("pixel", "Storefront pixel", lambda: _pixel_check(now))
    await add("visitor_ips", "Visitors' own addresses", lambda: _visitor_ips_check(now))
    await add("shopify", "Shopify connection", lambda: _shopify_check(now))
    await add("webhook", "Instant order notifications", _webhook_check)
    await add("orders", "Every order accounted for", lambda: _orders_check(now))
    await add("pnl_revenue", "P&L revenue matches Shopify", lambda: _pnl_revenue_check(now))
    for pixel in _destinations():
        pid = pixel["pixel_id"]
        await add(f"pixel:{pid}", f"Dataset {pid}", lambda: _delivery_check(pixel, now))
    await add("renewals", "MRR kept out of sales", lambda: _renewals_check(now))
    await add("details", "Customer details on sales", lambda: _details_check(now))
    for pixel in _destinations():
        pid = pixel["pixel_id"]
        await add(f"emq:{pid}", f"Match quality \u00b7 {pid}", lambda: _emq_check(pixel))
    await add("stripped", "Ad tags without an ad ID", lambda: _stripped_check(now))
    await add("click_ids", "Meta's click ID on ad visits", lambda: _stand_in_check(now))
    await add("link_tags", "Facebook link tags", lambda: _link_tag_check(now))
    await add("ad_links", "Ad links name their ad", _ad_links_check)
    await add("landing_pages", "Landing pages are tracked", lambda: _landing_pages_check(now))
    try:
        await _name_unnamed_sales(now)
    except Exception as e:                      # never a reason to fail the checks
        log.info("naming unnamed sales failed: %s", type(e).__name__)
    await add("unnamed_sales", "Meta sales that name their ad", lambda: _unnamed_sales_check(now))
    await add("journey", "Shopify visit history", lambda: _journey_check(now))
    await add("first_visit", "Sales credited from a first visit only", lambda: _first_visit_check(now))
    await add("ads", "Ad spend connection", lambda: _ad_spend_checks(now))
    try:
        checks.extend(await backend_checks.run(tracking_checks=tuple(checks)))
    except Exception as e:                      # the whole second set failing is itself a red check
        checks.append({**_crashed("be_run", "The back-end checks", e), "group": backend_checks.GROUP})
    return checks


# --- proposals ---------------------------------------------------------------------

def _tag_as_written(order: dict, tag: str) -> str:
    """A lower-cased tag as the order spells it, for the owner to recognise."""
    raw = order.get("tags")
    parts = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
    return next((str(t).strip() for t in parts if str(t).strip().lower() == tag), tag)


async def propose(now: float) -> int:
    """Suggest fixes, each once (by key); nothing happens until the owner
    approves one in the hub. Returns how many are new."""
    made = 0
    go_live = tracking.go_live_at()
    week = db.orders_since(now - 7 * 86400, ("sent", "skipped", "pending", "failed"))

    # 1) An order this tracker owns that a pixel hasn't got after its retries.
    for r in week:
        if r["status"] not in ("failed", "pending"):
            continue
        created = tracking._parse_time(r["order_json"].get("created_at")) or r["received_at"]
        if created < go_live or now - created > meta_capi.MAX_EVENT_AGE_SECONDS - 3600:
            continue                            # WeTracked's, or too old for Meta anyway
        failing = r["status"] == "failed" and (r["attempts"] >= RESEND_PROPOSAL_ATTEMPTS
                                               or now - r["received_at"] > 1800)
        stuck = r["status"] == "pending" and now - r["received_at"] > 1800
        if not (failing or stuck):
            continue
        missing = tracking.missing_datasets(r)
        if not missing:
            continue                            # every pixel has it: nothing to send
        name = r["order_name"] or r["order_id"]
        # Some pixels have it: name the ones that don't, since only they get it.
        partly = len(missing) < len(tracking.order_destinations(r["order_json"]))
        who = ", ".join(pixel_label(p["pixel_id"]) for p in missing) if partly else "Meta"
        verb = "haven't" if partly and len(missing) > 1 else "hasn't"
        why = (f"{who} {verb} accepted it after {r['attempts']} tries" if failing else
               "It has been waiting to be sent for over 30 minutes")
        if partly:
            why += ". The other pixels already have it and don't get it again"
        last = f" Meta's last answer: {str(r['last_error'])[:200]}" if failing and r["last_error"] else ""
        made += db.add_proposal(f"resend:{r['order_id']}", "resend", f"Send order {name} to {who}",
                                f"{why}. The tracker keeps retrying on its own; approving sends it right now.{last}",
                                {"type": "resend_order", "order_id": r["order_id"]})
    for p in db.pending_proposals("resend"):
        row = db.get_order(str(p["action"].get("order_id") or ""))
        if row and row["status"] == "sent":
            db.decide_proposal(p["id"], "done", "Sent on its own. Nothing else to do.")
        elif row and row["status"] == "skipped":
            reason = tracking.SKIP_REASONS.get(row.get("kind") or "", "it is skipped on purpose")
            db.decide_proposal(p["id"], "done", f"Not needed any more: {reason}. Nothing was sent.")

    # 2) A tag that reads like a subscription rebill, on orders counted as new sales.
    tags: dict[str, list] = {}
    for r in week:
        o = r["order_json"]
        if tracking.is_renewal(o):
            continue
        for t in tracking.rebill_like_tags(o):
            tags.setdefault(t, [0, _tag_as_written(o, t)])[0] += 1
    for tag, (n, shown) in tags.items():
        made += db.add_proposal(
            f"renewal_tag:{tag}", "renewal_tag", f"Treat orders tagged {shown} as MRR?",
            f"{n} order{'s' if n != 1 else ''} in the last 7 days carr{'y' if n != 1 else 'ies'} the tag \"{shown}\", "
            "which reads like a subscription rebill. Right now they count as new sales and go to Meta as a Purchase. "
            "Approving counts future orders with this tag as MRR (sent to Meta as SubscriptionRenewal). Orders "
            "already sent stay as they were.",
            {"type": "add_renewal_tag", "tag": tag})

    # 3) A landing page dropping the ad ids: a heads-up, nothing to run.
    _, stripped = _stripped_arrivals(now)
    if stripped:
        hosts = _where(stripped) or [""]
        for host in hosts[:3]:
            n = sum(1 for a in stripped if (a.get("ref") or "") == host) if host else len(stripped)
            made += db.add_proposal(
                f"stripped:{host or 'unknown'}", "stripped_ids",
                f"The page at {host} is dropping the ad IDs" if host else "A landing page is dropping the ad IDs",
                f"In the last 24 hours {n} shopper{'s' if n != 1 else ''} came from Meta ads through "
                f"{host or 'the page between the ad and the store'} with the ad's name tags but without its ad ID, "
                "ad set ID and campaign ID. Their sales are matched to ads by name, which fails when two ads share a "
                "name. Have that page pass every link setting on to the store.",
                {"type": "info"})
    return made


async def refresh_emq() -> None:
    """Snapshot Meta's match-quality scores and dataset names for every pixel."""
    for pixel in meta_capi.destinations():
        pid = pixel["pixel_id"]
        name = await meta_ads.dataset_name(pid, pixel["token"])
        if name:
            db.kv_set(f"pixel_name:{pid}", name)
        try:
            scores = await meta_ads.dataset_quality(pid, pixel["token"])
        except meta_ads.MetaReadError as e:
            log.info("match quality for %s unavailable: %s", pid, e)
            continue
        db.add_emq_snapshot(pid, {ev: v.get("score") for ev, v in scores.items()})
        db.kv_set(f"emq:{pid}", json.dumps({"scores": scores, "taken_at": time.time()}))


async def tick() -> dict:
    if time.time() - _state["emq_at"] > EMQ_REFRESH_SECONDS:
        _state["emq_at"] = time.time()
        try:
            await refresh_emq()
        except Exception as e:                  # a new score failing to arrive must not stop the checks
            log.error("watchdog: match quality refresh failed: %s", type(e).__name__)
    checks = await run_checks()
    status = worst(checks)
    db.add_watchdog_run(status, checks)
    try:
        await propose(time.time())
    except Exception:                           # a suggestion failing must not stop the checks
        log.exception("watchdog: proposals failed")
    previous = db.kv_get("watchdog_status")
    db.kv_set("watchdog_status", status)
    await _alert_newly_red(checks, previous)
    return {"status": status, "checks": checks}


async def _alert_newly_red(checks: list[dict], previous: Optional[str]) -> None:
    """One alert when tracking turns red and one when the back end does: a back-end check that stays
    red must not silence a tracking failure that comes later."""
    red = {c.get("group") or "tracking" for c in checks if c["status"] == "fail"}
    try:
        was = set(json.loads(db.kv_get("watchdog_red") or ("[\"tracking\"]" if previous == "fail" else "[]")))
    except (TypeError, ValueError):
        was = set()
    db.kv_set("watchdog_red", json.dumps(sorted(red)))
    for group in sorted(red - was):
        import worker                           # late import: worker starts this loop
        failing = "; ".join(f"{label(c)}: {c['detail']}" for c in checks
                            if c["status"] == "fail" and (c.get("group") or "tracking") == group)
        await worker.alert(f"Watchdog: {failing}", key="watchdog" if group == "tracking" else f"watchdog_{group}")
