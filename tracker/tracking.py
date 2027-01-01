"""
Turns storefront pixel events and Shopify orders into Meta events.

Purchases come only from real Shopify orders (event_id order_<id>), never from
the public /collect endpoint, so junk traffic cannot inflate them. The pixel's
job is to hand us the browser identifiers (fbp, fbc, IP, user agent), the ad
clicks the browser arrived from and the checkout token that ties a browser to
its order. Which click a sale is credited to is decided once, by
attribution.resolve: the Purchase carries that click and the order keeps the
same record for the hub.
"""
import asyncio
import datetime as dt
import json
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

import attribution
import config
import db
import meta_ads
import meta_capi
import shopify

log = logging.getLogger("tracker.tracking")

PIXEL_TO_META = {
    "page_viewed": "PageView",
    "product_viewed": "ViewContent",
    "collection_viewed": None,
    "search_submitted": "Search",
    "product_added_to_cart": "AddToCart",
    "checkout_started": "InitiateCheckout",
    "payment_info_submitted": "AddPaymentInfo",
    # Dec 20 2026 (Marwan: "We want to see the add to carts"): the Iraq product pages sell through the EasySell COD
    # form, which creates the order itself, so Shopify never fires product_added_to_cart / checkout_started there.
    # The theme publishes these two custom events (snippets/core-cod-events.liquid): the form opened (its first
    # field focus) and the order button tapped. They are the same steps for Meta, so they go through every rule
    # AddToCart and InitiateCheckout already have (repeat window, hold, stand-in, funnel).
    "core_cod_form_opened": "AddToCart",
    "core_cod_form_submitted": "InitiateCheckout",
    # Enrichment only: they carry contact details / the checkout token.
    "checkout_contact_info_submitted": None,
    "checkout_address_info_submitted": None,
    "checkout_shipping_info_submitted": None,
    "checkout_completed": None,
}

# Terminal reasons an order is deliberately not reported.
SKIPPED_KINDS = ("test", "too_old", "before_start", "cancelled", "manual", "reship")
# Each skip reason in the owner's words (the hub and the watchdog's suggestions).
SKIP_REASONS = {"test": "it is a test order", "cancelled": "it was cancelled",
                "too_old": "it is older than the 7 days Meta accepts",
                "manual": "it is a draft or POS order", "renewal": "sending MRR to Meta is switched off",
                "reship": "it is a free reshipment made in the admin, not a sale",
                "before_start": "it was placed before the tracker took over"}

_FBCLID_RE = attribution.FBCLID_RE
# Add to carts and checkouts from a Meta ad visit that brought no click id (an
# ad whose website URL holds ?fbclid=fbclid, like sperm 2's): Meta can't credit
# them to the ad by a click, only by who the shopper is, the way it credits the
# sale. They wait for the shopper's email or phone (typed at checkout, or the
# order) and then go to Meta with it, at their own time; after HOLD_SECONDS
# without it, they go as they are. The funnel counts them when they happened.
HOLD_EVENTS = ("AddToCart", "InitiateCheckout")
HOLD_SECONDS = 2 * 3600
HOLD_AD_DAYS = 7                    # an ad visit older than Meta's click window isn't held for
HOLD_LOOKBACK = 6 * 86400           # held events still unsent after a long outage go out too (Meta takes 7 days)
IDENTITY_KEYS = ("em", "ph", "fn", "ln", "ct", "st", "zp", "country", "external_id")
_held_sweep = {"at": 0.0}
# Words in an order tag that suggest a subscription rebill the settings don't know yet.
REBILL_WORDS = ("recurring", "rebill", "renewal")


def _s(v: Any, limit: int = 500) -> str:
    return str(v).strip()[:limit] if v not in (None, "") else ""


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return default


def _parse_time(value: Any) -> Optional[float]:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _event_time(ts: Optional[float]) -> int:
    now = time.time()
    if not ts or ts > now + 60 or ts < now - meta_capi.MAX_EVENT_AGE_SECONDS + 3600:
        return int(now)
    return int(ts)


def _dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


# --- pixel events -------------------------------------------------------------

def _clean_custom(c: dict) -> dict:
    out: dict[str, Any] = {}
    if c.get("value") not in (None, ""):
        try:
            out["value"] = round(float(c["value"]), 2)
        except (TypeError, ValueError):
            pass
    if _s(c.get("currency"), 3):
        out["currency"] = _s(c["currency"], 3).upper()
    contents = []
    items = c.get("items")
    for item in (items if isinstance(items, list) else [])[:50]:
        if not isinstance(item, dict):
            continue
        cid = _content_id({"product_id": shopify.numeric_id(item.get("product_id")),
                           "variant_id": shopify.numeric_id(item.get("variant_id")),
                           "sku": _s(item.get("sku"), 64)})
        if not cid:
            continue
        entry: dict[str, Any] = {"id": cid}
        try:
            entry["quantity"] = max(1, int(item.get("quantity") or 1))
        except (TypeError, ValueError):
            entry["quantity"] = 1
        if item.get("price") not in (None, ""):
            try:
                entry["item_price"] = round(float(item["price"]), 2)
            except (TypeError, ValueError):
                pass
        contents.append(entry)
    if contents:
        out["content_ids"] = [e["id"] for e in contents]
        out["contents"] = contents
        out["content_type"] = "product"
    if c.get("num_items") not in (None, ""):
        try:
            out["num_items"] = int(c["num_items"])
        except (TypeError, ValueError):
            pass
    if _s(c.get("content_name"), 200):
        out["content_name"] = _s(c["content_name"], 200)
    if _s(c.get("search_string"), 200):
        out["search_string"] = _s(c["search_string"], 200)
    return out


def session_user_data(sess: dict, *, customer_id: str = "") -> dict:
    return meta_capi.build_user_data(
        emails=[sess.get("email") or ""], phones=[sess.get("phone") or ""],
        first_name=sess.get("first_name") or "", last_name=sess.get("last_name") or "",
        external_ids=[sess.get("client_id") or "", customer_id, sess.get("landing_fbp") or ""],
        ip=sess.get("ip") or "", user_agent=sess.get("user_agent") or "",
        fbp=sess.get("fbp") or "", fbc=sess.get("fbc") or "",
    )


def pixel_client_id(p: dict) -> str:
    """The browser behind a pixel payload: Shopify's clientId, else the fbp cookie."""
    return _s(p.get("cid"), 100) or _s(p.get("fbp"), 100)


def _email_click(url: Any) -> str:
    """A page opened from an email or SMS link, as the session keeps it ('' for any other page)."""
    tags = attribution.email_visit(url)
    return json.dumps({**tags, "at": round(time.time(), 3)}) if tags else ""


def ingest_pixel_event(p: dict, ip: str, user_agent: str) -> Optional[dict]:
    """Record what the pixel told us; return the Meta event to send, if any.
    Raises ValueError on payloads we refuse."""
    name = _s(p.get("name"), 64)
    if name not in PIXEL_TO_META:
        raise ValueError(f"unknown event {name!r}")
    fbp = _s(p.get("fbp"), 100)
    client_id = pixel_client_id(p)
    if not client_id:
        raise ValueError("missing client id")
    customer, checkout, custom = _dict(p.get("customer")), _dict(p.get("checkout")), _dict(p.get("custom"))
    # Contact details are only trusted from checkout events, which also carry
    # the checkout token; a bare customer object is not proof of anything.
    contact = checkout if name.startswith("checkout_") or name == "payment_info_submitted" else {}
    # Every arrival from a Meta ad (its parameters or an fbclid) becomes the
    # browser's current click, the newest always winning, and joins its short
    # click history, for assists. The page it came through (lp) rides along.
    ad = attribution.ad_params_from_url(p.get("url"))
    fbclid = attribution.fbclid_of(p.get("url"))
    # The Facebook browser's link tag, or a placeholder, where the click id belongs: no click.
    junk = attribution.junk_click_url(p.get("url"))
    tag = fbclid if junk and attribution.link_tag(fbclid) and not attribution.stand_in(fbclid) else ""
    if junk:
        fbclid = ""
    organic = attribution.organic_fbclid(p.get("url"))
    if organic and not attribution.organic_click(organic):
        db.kv_set("organic_click:" + attribution.click_key(organic), str(int(time.time())))
    fake = attribution.stand_in_fbclid(p.get("url"))
    if fake and ad and name == "page_viewed":
        db.note_stand_in_click(ad, fake)           # the ad's own URL holds it: the watchdog names the campaign
    arrival = None
    if ad:
        ad = attribution.with_landing(ad)
        ref = attribution.referrer_host(p.get("ref"))
        if ref:
            ad["ref"] = ref                         # the site that sent the shopper, host only
        arrival = {"params": ad, "fbclid": fbclid, "at": time.time(), "junk": junk}
    sess = db.upsert_session(
        client_id,
        # A link carrying its own fbclid is the truth about this click; the
        # cookie may still hold an older one.
        fbp=fbp, fbc="" if fbclid else attribution.real_fbc(p.get("fbc")), ip=_s(ip, 64),
        user_agent=_s(user_agent, 400),
        checkout_token=_s(checkout.get("token"), 100),
        email=_s(contact.get("email"), 200),
        phone=_s(contact.get("phone"), 40),
        first_name=_s(contact.get("first_name"), 100),
        last_name=_s(contact.get("last_name"), 100),
        landing_url=_s(p.get("url"), attribution.CLICK_MAX) if name == "page_viewed" else "",
        email_click=_email_click(p.get("url")) if name == "page_viewed" else "",
        landing_fbp=attribution.landing_fbp_of(p.get("url")),      # the landing page's browser id (core_fbp)
        # The site that sent the shopper (host only), for the funnel: our landing
        # pages and Meta's apps only send ad traffic, even when the link lost its tags.
        ref_host=_s(attribution.referrer_host(p.get("ref")), 200) if name == "page_viewed" else "",
        arrival=arrival,
    )
    # No click of its own, but it came from a landing page that saw one (core_fbp): that click is this visit's.
    if sess.get("landing_fbp") and not attribution.real_fbc(sess.get("fbc")):
        click = meta_capi.landing_click(sess["landing_fbp"])
        if click:
            db.set_session_click(client_id, click)
            sess["fbc"] = click
    if tag:   # a COD order's page link can hold only this tag; the overview counts how often a click was kept
        db.note_tag_visit(client_id, tag, kept=attribution.real_ad_click(sess.get("fbc")))
    meta_name = PIXEL_TO_META[name]
    if not meta_name:
        return None
    event_id = _s(p.get("id"), 100)
    if not event_id:
        raise ValueError("missing event id")
    ts = p.get("ts")
    event = {
        "event_name": meta_name,
        "event_time": _event_time(float(ts) / 1000 if isinstance(ts, (int, float)) and ts > 0 else None),
        "event_id": f"{meta_name}_{event_id}",
        "action_source": "website",
        "event_source_url": _s(p.get("url"), attribution.CLICK_MAX) or config.STORE_URL or None,
        "user_data": session_user_data(sess, customer_id=_s(customer.get("id"), 64)),
    }
    custom_data = _clean_custom(custom)
    if custom_data:
        event["custom_data"] = custom_data
    return {k: v for k, v in event.items() if v is not None}


# Dec 31 2026 (Marwan, via the Ads Uploader: "chek cto trakicn gis ogod"): a product sold on a Shopify page
# (/pages/...), not on its product page, gets no product_viewed from Shopify, so Meta saw its add to carts but no
# view. The page's own PageView stands in: a ViewContent for the page's product goes along with it.
PAGE_PRODUCTS = {
    "/pages/bso-prostate-pdp": {"value": 34.99, "currency": "USD", "content_ids": ["15652933796093"],
                                "contents": [{"id": "15652933796093", "quantity": 1, "item_price": 34.99}],
                                "content_type": "product", "content_name": "CORE Black Seed Oil"},
}


def page_view_content(event: Optional[dict]) -> Optional[dict]:
    """The ViewContent a product page built as a Shopify page owes Meta, made from its PageView (same visitor,
    time and page; its own event id), or None."""
    if not event or event.get("event_name") != "PageView":
        return None
    try:
        path = (urlparse(str(event.get("event_source_url") or "")).path or "").rstrip("/").lower()
    except ValueError:
        return None
    product = PAGE_PRODUCTS.get(path)
    if not product:
        return None
    pv_id = str(event.get("event_id") or "")
    return {**event, "event_name": "ViewContent",
            "event_id": "ViewContent_" + pv_id.removeprefix("PageView_"),
            "custom_data": json.loads(json.dumps(product))}


# --- orders -----------------------------------------------------------------

def tracking_start() -> float:
    """When this tracker took over live order reporting.

    Stamped on first boot. Moved forward again when the service switches from
    test mode (META_TEST_EVENT_CODE set) to live, because orders placed during
    the test phase were reported live by the previous tracking app. Setting
    TRACK_ORDERS_FROM overrides it whenever set (deliberate backfill)."""
    explicit = _parse_time(config.TRACK_ORDERS_FROM) if config.TRACK_ORDERS_FROM else None
    if config.TRACK_ORDERS_FROM and explicit is None:
        log.error("TRACK_ORDERS_FROM=%r is not an ISO-8601 time; ignoring it", config.TRACK_ORDERS_FROM)
    stored = db.kv_get("tracking_start")
    mode = "test" if config.META_TEST_EVENT_CODE else "live"
    previous_mode = db.kv_get("mode")
    db.kv_set("mode", mode)
    if explicit is not None:
        value = explicit
        if stored is None or float(stored) != value:
            log.warning("TRACK_ORDERS_FROM sets the tracking start to %s", config.TRACK_ORDERS_FROM)
    elif stored is None:
        value = time.time()
    elif previous_mode == "test" and mode == "live":
        value = time.time()
        log.warning("Switched from test to live: orders created before now are left to the "
                    "previous tracker (set TRACK_ORDERS_FROM to backfill)")
    else:
        value = float(stored)
    db.kv_set("tracking_start", str(value))
    return value


def go_live_at() -> float:
    """The stored tracking start, read without moving it (tracking_start()
    does that on boot). Orders created before it were sent by WeTracked."""
    try:
        return float(db.kv_get("tracking_start") or 0)
    except ValueError:
        return 0.0


def pixel_start(pixel_id: str) -> float:
    """When a backup pixel started getting orders from this tracker. Stamped the
    first time it is configured: older orders were reported to it by the
    previous tracker, so sending them again would double-count them."""
    stored = db.kv_get(f"pixel_start:{pixel_id}")
    if stored is None:
        stored = str(time.time())
        db.kv_set(f"pixel_start:{pixel_id}", stored)
    return float(stored)


def order_destinations(order: dict) -> list[dict]:
    """The main dataset gets every order; a backup only those created after it was added."""
    created = _parse_time(order.get("created_at")) or time.time()
    return [meta_capi.primary_pixel(),
            *(p for p in config.EXTRA_PIXELS if created >= pixel_start(p["pixel_id"]))]


def order_tags(order: dict) -> set[str]:
    """The order's Shopify tags, trimmed and lower-cased. The REST API and
    webhooks send one comma-separated string; a list is accepted too."""
    raw = order.get("tags")
    parts = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
    return {str(t).strip().lower() for t in parts if str(t).strip()}


def renewal_tags() -> set[str]:
    """RENEWAL_TAGS plus the tags the owner approved in the hub (proposals)."""
    return config.RENEWAL_TAGS | db.extra_renewal_tags()


def is_renewal(order: dict) -> bool:
    """A subscription rebill: billed by the subscription app, not bought after
    an ad. The tracker (what Meta gets) and the hub (what the owner sees) both
    decide with this, so they can never disagree."""
    if (order.get("source_name") or "") in config.RENEWAL_SOURCE_NAMES:
        return True
    tags = order_tags(order)
    return bool(tags) and bool(tags & renewal_tags())


def rebill_like_tags(order: dict) -> set[str]:
    """Tags that read like a subscription rebill but aren't treated as one yet."""
    tags = order_tags(order)
    known = renewal_tags() if tags else set()
    return {t for t in tags if t not in known and any(w in t for w in REBILL_WORDS)}


def is_new_sale(order: dict, reported: str = "") -> bool:
    """A real new sale (what the hub calls new_sale): not a test, cancelled,
    rebill or back-office order. Its age and the tracking start don't matter.
    `reported` is the event a pixel already accepted for it, if any
    (db.sent_event_name): the order stays what Meta got."""
    if order.get("test") or order.get("cancelled_at") or (order.get("financial_status") or "") == "voided":
        return False
    rebill = reported != "Purchase" if reported else is_renewal(order)
    return not rebill and (order.get("source_name") or "") not in config.SKIP_SOURCE_NAMES


# How the team marks its own test orders (the COD form ones are not Shopify test orders).
TEST_TAGS = {"test", "test-do-not-ship"}
TEST_NAMES = {"test", "test test"}


def marked_test(order: dict) -> bool:
    """A team test order: tagged as one, or the customer's first or last name is just "test"."""
    cust = _dict(order.get("customer"))
    names = (" ".join(str(cust.get(k) or "").split()).lower() for k in ("first_name", "last_name"))
    return bool(order_tags(order) & TEST_TAGS) or any(n in TEST_NAMES for n in names)


def is_reshipment(order: dict) -> bool:
    """A zero-total order made in the admin (a support reshipment). A free order from the online
    checkout, like a free first subscription month, is a real conversion."""
    total = order.get("total_price")
    return (total not in (None, "") and _num(total, default=-1.0) == 0
            and (order.get("source_name") or "") in config.ADMIN_SOURCE_NAMES)


def classify_order(order: dict, *, ignore_start: bool = False) -> str:
    if (order.get("test") and not config.SEND_TEST_ORDERS) or marked_test(order):
        return "test"
    # An order cancelled or voided before we saw it is not revenue; the
    # reconciler recovers exactly these late, so never report a Purchase.
    if order.get("cancelled_at") or (order.get("financial_status") or "") == "voided":
        return "cancelled"
    created = _parse_time(order.get("processed_at") or order.get("created_at")) or time.time()
    if time.time() - created > meta_capi.MAX_EVENT_AGE_SECONDS - 3600:
        return "too_old"
    created_at = _parse_time(order.get("created_at")) or created
    if not ignore_start and created_at < tracking_start():
        return "before_start"
    if is_renewal(order):
        return "renewal"
    if is_reshipment(order):
        return "reship"
    if (order.get("source_name") or "") in config.SKIP_SOURCE_NAMES:
        return "manual"
    return "purchase"


def is_skipped(kind: str) -> bool:
    return kind in SKIPPED_KINDS or (kind == "renewal" and not config.RENEWAL_EVENT_NAME)


def order_event_key(kind: str, order_id: Any) -> tuple[str, str]:
    """(event_name, event_id) an order is reported to Meta with."""
    if kind == "renewal":
        return config.RENEWAL_EVENT_NAME, f"renewal_{order_id}"
    return "Purchase", f"order_{order_id}"


def reported_kind(order_id: Any) -> str:
    """'purchase' or 'renewal' once any dataset accepted the order, else "".
    An order keeps what it was reported as: an MRR tag approved later, or a
    tag added after the send, never turns it into the other event."""
    name = db.sent_event_name(str(order_id))
    return "" if not name else "purchase" if name == "Purchase" else "renewal"


def _note_attrs(order: dict) -> dict:
    return attribution.note_attributes(order)


def _order_browser(order: dict) -> tuple[str, str]:
    # An EasySell order has no browser_ip; the buyer's address is on it as the "IP Address" note attribute.
    return (_s(order.get("browser_ip"), 64) or _s(attribution.easysell_ip(order), 64),
            _s(_dict(order.get("client_details")).get("user_agent"), 400))


EASYSELL_SESSION_HOURS = 3          # an EasySell order's browser was seen on the page this long before it


def easysell_session(order: dict) -> tuple[dict, str]:
    """The browser behind an EasySell COD order, which has no checkout token: the one that arrived on the
    ad click its page link carries, else (a returning buyer whose link lost the click) the one seen from the
    buyer's IP address on the same product page just before the order. An IP is shared, so it never counts
    without the page."""
    url = attribution.easysell_url(order)
    fbclid = attribution.fbclid_of(url) if url else ""
    found = db.find_session_by_click(fbclid) if url else None
    if not found and attribution.link_tag(fbclid):
        found = db.find_session_by_tag(fbclid)
    if found:
        return found, "easysell_click"
    ip, _ = _order_browser(order)
    path = urlparse(url).path.rstrip("/") if url else ""
    if ip and path:
        since = (_parse_time(order.get("created_at")) or time.time()) - EASYSELL_SESSION_HOURS * 3600
        for cand in db.find_sessions_by_ip(ip, since):
            if urlparse(cand.get("landing_url") or "").path.rstrip("/") == path:
                return cand, "easysell_ip"
    return {}, "none"


def match_session(order: dict) -> tuple[dict, str]:
    """Find the browser that placed this order. Returns (session, how)."""
    sess = db.find_session_by_checkout(_s(order.get("checkout_token"), 100))
    if sess:
        return sess, "checkout_token"
    attrs = _note_attrs(order)
    found = db.find_session_by_fbp(attrs.get("fbp", "")) if attrs.get("fbp") else None
    if found:
        return found, "note_attributes"
    if attribution.is_easysell(order):          # the Iraq COD form: no token, the page link and IP identify it
        found, how = easysell_session(order)
        if found:
            return found, how
    if attrs.get("fbp") or attrs.get("fbc"):
        return {"client_id": "", "fbp": attrs.get("fbp", ""), "fbc": attrs.get("fbc", "")}, "note_attributes"
    # An email alone can be claimed by anyone posting to /collect, so a session
    # only counts when Shopify's own record of the buyer's browser backs it up.
    email = _s(order.get("email") or _dict(order.get("customer")).get("email"), 200)
    order_ip, order_ua = _order_browser(order)
    for cand in db.find_sessions_by_email(email, time.time() - 3 * 3600):
        ip_ok = bool(order_ip) and cand.get("ip") == order_ip
        ua_ok = bool(order_ua) and cand.get("user_agent") == order_ua
        if ip_ok or (ua_ok and not order_ip):
            return cand, "email"
    found = express_session(order)
    if found:
        return found, "same_browser"
    return {}, "none"


EXPRESS_SESSION_MINUTES = 60


def express_session(order: dict) -> dict:
    """Dec 31 2026 (#c5570: Marwan, "you were qworng how"): an order paid with an express button (Shop Pay,
    Google Pay, Apple Pay) right from the product page fires no checkout_started in the shopper's browser,
    so no checkout token ties it to the visit. The browser is the one seen from the order's own IP address
    with the order's exact browser string in the hour before it, when exactly one browser fits both."""
    order_ip, order_ua = _order_browser(order)
    if not (order_ip and order_ua):
        return {}
    at = _parse_time(order.get("created_at")) or time.time()
    fits = [c for c in db.find_sessions_by_ip(order_ip, at - EXPRESS_SESSION_MINUTES * 60)
            if c.get("user_agent") == order_ua and float(c.get("first_seen") or 0) <= at + 60]
    return fits[0] if len(fits) == 1 else {}


def fbc_from_landing_site(order: dict) -> str:
    """The fbc of the order's landing_site fbclid, stamped with the order's
    time. Only the fallback for callers without a decision: landing_site is
    the buyer's FIRST landing page, so attribution.resolve uses it only when
    nothing else exists (rule d), and with its real time whenever that is known."""
    if attribution.cut_short(order.get("landing_site")):    # Shopify cut the fbclid: a stump is no click
        return ""
    try:
        query = parse_qs(urlparse(attribution.order_landing(order)).query)
    except (TypeError, ValueError):
        return ""
    fbclid = (query.get("fbclid") or [""])[0]
    if not _FBCLID_RE.fullmatch(fbclid):
        return ""
    seen = _parse_time(order.get("created_at")) or time.time()
    return f"fb.1.{int(seen * 1000)}.{fbclid}"


def _content_id(item: dict) -> str:
    field = config.CONTENT_ID_FIELD
    if field == "sku":
        return _s(item.get("sku"), 64) or _s(item.get("variant_id"), 64)
    return _s(item.get(field), 64) or _s(item.get("product_id"), 64)


def _action_source(order: dict, sess: dict) -> str:
    if (order.get("source_name") or "") == "pos":
        return "physical_store"
    _, order_ua = _order_browser(order)
    # A website event needs a browser behind it; without one Meta should not
    # be told the buyer was on the site.
    return "website" if (order_ua or sess.get("user_agent") or sess.get("fbp")) else "other"


def line_paid(item: dict) -> float:
    """What the buyer paid for one order line: price x quantity less its discounts.
    Kaching adds its free gifts (the Swimmer Rebuild App, 90 Days To Pregnancy, the
    Conception Program...) at full price with a 100% discount (Oct 22 2026): they cost 0."""
    try:
        qty = float(item.get("quantity") if item.get("quantity") not in (None, "") else 1)
    except (TypeError, ValueError):
        qty = 1.0
    qty = qty if qty == qty and qty > 0 else 0.0
    gross = max(0.0, _num(item.get("price"))) * qty
    allocs = [a for a in item.get("discount_allocations") or [] if isinstance(a, dict)]
    off = sum(_num(a.get("amount")) for a in allocs) if allocs else _num(item.get("total_discount"))
    return round(max(0.0, gross - max(0.0, off)), 2)


def build_order_event(order: dict, kind: str, sess: dict, first_seen: bool = True) -> dict:
    renewal = kind == "renewal"
    bill = _dict(order.get("billing_address"))
    ship = _dict(order.get("shipping_address"))
    cust = _dict(order.get("customer"))
    addr = bill if bill.get("zip") or bill.get("city") else ship
    country = (addr.get("country_code") or _dict(cust.get("default_address")).get("country_code") or "")
    items = [i for i in (order.get("line_items") or []) if isinstance(i, dict)]
    # A free gift (a product nothing was paid for in this order: Kaching's app, book, program,
    # packs) isn't something they bought; free units of a paid product (Buy 3 Get 2) still are.
    paid_products = {str(i.get("product_id")) for i in items if line_paid(i) > 0}
    if paid_products:
        items = [i for i in items if line_paid(i) > 0 or str(i.get("product_id")) in paid_products]
    contents = []
    for i in items:
        cid = _content_id(i)
        if not cid:
            continue
        try:
            qty = max(1, int(i.get("quantity") or 1))
        except (TypeError, ValueError):
            qty = 1
        # The unit price actually paid: a free gift goes in at 0, not at its list price.
        contents.append({"id": cid, "quantity": qty, "item_price": round(line_paid(i) / qty, 2)})
    value = _num(order.get(config.PURCHASE_VALUE_FIELD), default=_num(order.get("total_price")))

    # A renewal reuses the first order's note_attributes; its fbc is weeks old
    # and was never clicked for this charge, so browser identifiers are dropped.
    browser = {} if renewal else sess
    order_ip, order_ua = _order_browser(order)
    if renewal:
        fbc = ""
    elif "decided_fbc" in browser:              # attribution.resolve's click, even when that is none
        fbc = browser["decided_fbc"]
    else:
        fbc = browser.get("fbc") or fbc_from_landing_site(order)
    user_data = meta_capi.build_user_data(
        emails=[order.get("email") or "", cust.get("email") or "", sess.get("email") or ""],
        phones=[order.get("phone") or "", bill.get("phone") or "", ship.get("phone") or "",
                cust.get("phone") or ""],
        first_name=addr.get("first_name") or cust.get("first_name") or "",
        last_name=addr.get("last_name") or cust.get("last_name") or "",
        city=addr.get("city") or "", state=addr.get("province_code") or "",
        zip_code=addr.get("zip") or "", country=country,
        external_ids=[browser.get("client_id") or "", _s(cust.get("id"), 64), browser.get("landing_fbp") or ""],
        ip="" if renewal else (order_ip or browser.get("ip") or ""),
        user_agent="" if renewal else (order_ua or browser.get("user_agent") or ""),
        fbp=browser.get("fbp") or "", fbc=fbc, first_seen=first_seen,
    )
    oid = str(order["id"])
    action_source = "system_generated" if renewal else _action_source(order, sess)
    event_name, event_id = order_event_key(kind, oid)
    event = {
        "event_name": event_name,
        "event_time": _event_time(_parse_time(order.get("processed_at") or order.get("created_at"))),
        "event_id": event_id,
        "action_source": action_source,
        "user_data": user_data,
        "custom_data": {
            "value": value,
            "currency": (order.get("currency") or "USD").upper(),
            "order_id": oid,
            "content_type": "product",
            "content_ids": [c["id"] for c in contents],
            "contents": contents,
            "num_items": sum(c["quantity"] for c in contents),
        },
    }
    if action_source == "website":
        source_url = sess.get("landing_url") or (
            urljoin(config.STORE_URL + "/", attribution.order_landing(order).lstrip("/"))
            if config.STORE_URL else "")
        if source_url:
            event["event_source_url"] = source_url
    return event


# --- express checkout: the InitiateCheckout the pixel never saw ------------------------

CHECKOUT_EVENT = "InitiateCheckout"
# A checkout_started from the buyer's browser this long before the order counts.
CHECKOUT_LOOKBACK = 3600


def checkout_event_id(order: dict) -> str:
    token = _s(order.get("checkout_token"), 100)
    return f"checkout_{token}" if token else f"checkout_order_{order['id']}"


def express_checkout_event(order: dict, kind: str, purchase: dict, sess: dict) -> Optional[dict]:
    """The server InitiateCheckout sent right before a new sale's Purchase when
    the storefront pixel never reported the checkout: Shop Pay, Google Pay and
    Apple Pay from the cart skip the checkout page, so checkout_started never
    fires. None when the pixel saw the buyer's browser (`sess`, or any browser
    with the order's checkout token) start a checkout from about an hour before
    the order, and never for MRR, test orders or orders placed before the
    tracking start. Only a Purchase sent as a website event gets one: Meta
    needs the buyer's browser for a website event. It carries the Purchase's
    user_data and the order's value and items."""
    if kind != "purchase" or order.get("test") or purchase.get("action_source") != "website":
        return None
    created = _parse_time(order.get("created_at"))
    if created is None or created < tracking_start():
        return None
    browsers = [sess["client_id"]] if sess.get("client_id") else []
    if db.pixel_checkout_seen(browsers, _s(order.get("checkout_token"), 100), created - CHECKOUT_LOOKBACK):
        return None
    cd = purchase.get("custom_data") or {}
    return {
        "event_name": CHECKOUT_EVENT,
        "event_time": _event_time(created - 1),
        "event_id": checkout_event_id(order),
        "action_source": "website",
        "event_source_url": config.STORE_URL or f"https://{config.SHOPIFY_STORE}.myshopify.com",
        "user_data": dict(purchase["user_data"]),
        "custom_data": {k: cd[k] for k in ("value", "currency", "content_ids", "contents", "num_items") if k in cd},
    }


async def _send_checkout(event: dict, pixel: dict, source: str, order_id: str) -> None:
    """One express-checkout InitiateCheckout to one dataset, once ever (a retry
    or a resend never repeats it). A failure is recorded like any send and
    never holds up the Purchase after it."""
    if db.event_already_sent(event["event_name"], event["event_id"], pixel["pixel_id"]):
        return
    try:
        await meta_capi.send_event(event, source=source, order_id=order_id, pixel=pixel)
    except meta_capi.MetaError:
        pass                                    # recorded as failed; the Purchase goes out regardless
    except Exception:
        log.exception("InitiateCheckout for order %s crashed", order_id)


# --- Subscribe: a new sale that started a subscription (Nov 14 2026) -------------------
# About 1 in 3 new sales starts a subscription, and Meta only ever saw a Purchase, the same as a
# one-time buyer. The first order of a subscription now also sends Meta's standard Subscribe event
# (event id subscribe_<order id>) with the Purchase's own user_data, value and items, so Ads Manager
# can show subscribers per ad. It is sent once per dataset, only after the Purchase was accepted,
# and never for MRR (a rebill is no new subscription). The Purchase is untouched.

SUBSCRIBE_EVENT = "Subscribe"
SUBSCRIBE_DAYS = 2                    # a Subscribe that couldn't be decided or sent is retried this long
SUBSCRIBE_RETRY = 300                 # ...this often
_subscribe_retry = {"at": 0.0}


def subscribe_event(purchase: dict, order_id: str) -> dict:
    cd = purchase.get("custom_data") or {}
    event = {
        "event_name": SUBSCRIBE_EVENT,
        "event_time": purchase["event_time"],
        "event_id": f"subscribe_{order_id}",
        "action_source": purchase["action_source"],
        "user_data": dict(purchase["user_data"]),
        "custom_data": {k: cd[k] for k in ("value", "currency", "order_id", "content_type", "content_ids",
                                           "contents", "num_items") if k in cd},
    }
    if purchase.get("event_source_url"):
        event["event_source_url"] = purchase["event_source_url"]
    return event


async def started_subscription(order_id: str) -> Optional[bool]:
    """Whether the order was bought on a subscription plan; None when Shopify couldn't be asked.
    A plan never changes after checkout, so the answer is kept (the hub's "Sub" tag reads the same key)."""
    v = db.kv_get(f"sub:{order_id}")
    if v in ("1", "0"):
        return v == "1"
    try:
        on = await shopify.order_on_subscription(order_id)
    except Exception as e:                       # scope, throttling, timeout: retry_subscribes asks again
        log.info("Subscription lookup for order %s failed: %s", order_id, type(e).__name__)
        return None
    db.kv_set(f"sub:{order_id}", "1" if on else "0")
    return bool(on)


async def send_subscribe(order: dict, purchase: dict, source: str = "webhook") -> str:
    """The Subscribe for a new sale whose Purchase was accepted. 'off', 'no' (no subscription),
    'unknown' (Shopify couldn't say yet), 'failed' (a dataset refused it) or 'sent'. Anything but
    'unknown' and 'failed' is final and remembered, so it is decided once."""
    oid = str(order["id"])
    if not config.SEND_SUBSCRIBE or order.get("test"):
        return "off"
    if db.kv_get(f"subscribe:{oid}"):
        return db.kv_get(f"subscribe:{oid}") or "off"
    on = await started_subscription(oid)
    if on is None:
        return "unknown"
    if not on:
        db.kv_set(f"subscribe:{oid}", "no")
        return "no"
    event, ok = subscribe_event(purchase, oid), True
    for pixel in order_destinations(order):
        if db.event_already_sent(event["event_name"], event["event_id"], pixel["pixel_id"]):
            continue
        try:
            await meta_capi.send_event(event, source=source, order_id=oid, pixel=pixel)
        except meta_capi.MetaError:
            ok = False                           # recorded as failed; retry_subscribes sends it again
    if not ok:
        return "failed"
    db.kv_set(f"subscribe:{oid}", "sent")
    log.info("Sent Subscribe for order %s (%s)", order.get("name"), oid)
    return "sent"


async def retry_subscribes(now: Optional[float] = None, force: bool = False) -> int:
    """Decide the Subscribe of the new sales of the last SUBSCRIBE_DAYS that have none yet (Shopify
    or Meta didn't answer when the Purchase went out). Sales from before this went live are left
    alone. How many were sent."""
    now = now or time.time()
    if not config.SEND_SUBSCRIBE or (not force and now - _subscribe_retry["at"] < SUBSCRIBE_RETRY):
        return 0
    _subscribe_retry["at"] = now
    start = db.kv_get("subscribe_start")
    if not start:
        db.kv_set("subscribe_start", str(now))
        return 0
    sent = 0
    for row in db.orders_since(max(float(start), now - SUBSCRIBE_DAYS * 86400), ("sent",)):
        oid = row["order_id"]
        if row.get("kind") != "purchase" or row.get("reported") != "Purchase" or db.kv_get(f"subscribe:{oid}"):
            continue
        order = row["order_json"]
        sess, _ = match_session(order)
        prior = _record(row.get("attribution"))
        if "fbc" in prior:
            sess = {**sess, "decided_fbc": prior["fbc"]}
        if await send_subscribe(order, build_order_event(order, "purchase", sess), source="retry") == "sent":
            sent += 1
    return sent


_next_try: dict[str, float] = {}


def _backoff(oid: str, attempts: int) -> None:
    _next_try[oid] = time.time() + min(3600, 30 * 2 ** max(0, attempts))


def match_schedule() -> list[int]:
    """Ages (seconds after the order was placed) at which an unmatched new
    sale tries matching again; at the last one it is sent with what it has."""
    grace = max(0, config.PURCHASE_GRACE_SECONDS)
    if not grace:
        return [0]
    return [s for s in config.MATCH_RETRY_SECONDS if 0 < s < grace] + [grace]


# --- Shopify's visit record ---------------------------------------------------------

JOURNEY_REASONS = {
    "scope": ("The tracker's Shopify app isn't allowed to read visit history{need}. Sales still go out "
              "with the storefront pixel's data."),
    "throttled": "Shopify asked the tracker to slow down; visit history is tried again with the next sale.",
    "timeout": "Shopify took too long to share visit history; it is tried again with the next sale.",
    "error": "Shopify's visit history couldn't be read ({what}); it is tried again with the next sale.",
}
SCOPE_RETRY_SECONDS = 3600              # a missing permission isn't asked about on every order
_SCOPE_RE = re.compile(r"Required access: `?([a-z_]+)")
_journey_logged: set = set()


def _journey_note(ok: bool, reason: str = "", detail: str = "") -> None:
    """Remember how the last visit-history read went, for the watchdog. A
    problem is logged once, not once per order, until reads work again."""
    db.kv_set("journey_status", json.dumps({"ok": ok, "reason": reason, "detail": detail, "at": time.time()}))
    if ok:
        if _journey_logged:
            log.info("Shopify visit history can be read again")
        _journey_logged.clear()
    elif reason not in _journey_logged:
        _journey_logged.add(reason)
        log.warning("Shopify visit history unavailable (%s): %s", reason, detail)


def journey_status() -> dict:
    """How the last read of Shopify's visit history went: {ok, reason, detail, at}, or {}."""
    try:
        st = json.loads(db.kv_get("journey_status") or "{}")
    except ValueError:
        st = {}
    return st if isinstance(st, dict) else {}


async def journey_for(order: dict) -> Optional[dict]:
    """Shopify's record of the buyer's visits for an order, or None. Never
    raises and never waits past JOURNEY_TIMEOUT_SECONDS: a missing scope,
    throttling, a timeout or an empty record just mean deciding without it."""
    st = journey_status()
    if st.get("reason") == "scope" and time.time() - float(st.get("at") or 0) < SCOPE_RETRY_SECONDS:
        return None
    timeout = max(1, config.JOURNEY_TIMEOUT_SECONDS)
    try:
        summary = await asyncio.wait_for(shopify.order_journey(str(order["id"]), timeout=timeout), timeout + 1)
    except shopify.GraphQLError as e:
        if e.code == "ACCESS_DENIED" or "access denied" in str(e).lower():
            scope = _SCOPE_RE.search(str(e))
            _journey_note(False, "scope", JOURNEY_REASONS["scope"].format(
                need=f" (it needs {scope.group(1)})" if scope else ""))
        elif e.code == "THROTTLED":
            _journey_note(False, "throttled", JOURNEY_REASONS["throttled"])
        else:
            _journey_note(False, "error", JOURNEY_REASONS["error"].format(what=e.code or "GraphQL error"))
        return None
    except (asyncio.TimeoutError, httpx.TimeoutException):
        _journey_note(False, "timeout", JOURNEY_REASONS["timeout"])
        return None
    except httpx.HTTPStatusError as e:
        _journey_note(False, "error", JOURNEY_REASONS["error"].format(
            what=f"Shopify answered {e.response.status_code}"))
        return None
    except Exception as e:
        _journey_note(False, "error", JOURNEY_REASONS["error"].format(what=type(e).__name__))
        return None
    _journey_note(True)
    return summary


# --- the decision -------------------------------------------------------------------

# A checkout handed from the Facebook app's browser to Chrome is tied back to
# the in-app session that had the same cart at checkout this long before.
HANDOFF_SECONDS = 15 * 60


def handoff_session(sess: dict, order_id: str = "") -> Optional[dict]:
    """The in-app browser session a checkout was handed off from, or None.
    On Android the Facebook app hands a checkout to Chrome for the "Log in
    with Shop" step (#c4088): Chrome's first page is the checkout itself
    (/checkouts/...?_r=...) with a click id Facebook stamps on the way out and
    no ad parameters, so the sale would be "a Meta ad". The session it came
    from is the one in a Meta in-app browser, from the same IP block and OS,
    that came from a Meta ad and had the very same cart (value, currency,
    products and quantities) at checkout within HANDOFF_SECONDS before Chrome
    began. A different cart, OS or network is someone else, and so is an
    in-app session that already handed its checkout to another order (strangers
    share a carrier's address block)."""
    if not sess or not sess.get("client_id") or not attribution.real_fbc(sess.get("fbc")):
        return None
    own = attribution._ad_from_params(attribution._params(sess.get("ad_params")))
    if own.get("ad_id") or own.get("ad_name") or attribution.ad_history(sess.get("ad_history")):
        return None                                   # it names its own ad
    first = db.first_page_url(sess["client_id"])
    if "/checkouts/" not in first or "_r=" not in first:
        return None
    cart = db.checkout_cart(sess["client_id"], newest=False)
    if not cart or not cart["contents"]:
        return None
    start = float(sess.get("first_seen") or cart["at"])
    block, os_ = attribution.ip_block(sess.get("ip")), attribution.os_family(sess.get("user_agent"))
    if not block or not os_:
        return None
    for cand in db.in_app_sessions_near(block, start - HANDOFF_SECONDS, start):
        if cand["client_id"] == sess["client_id"] or attribution.os_family(cand.get("user_agent")) != os_:
            continue
        used = db.kv_get(f"handoff:{cand['client_id']}")
        if used and used != str(order_id or ""):
            continue
        theirs = db.checkout_cart(cand["client_id"], before=start + attribution.CLOCK_SKEW)
        if not theirs or theirs["at"] < start - HANDOFF_SECONDS:
            continue
        if (theirs["value"], theirs["currency"], theirs["contents"]) == (cart["value"], cart["currency"], cart["contents"]):
            return cand
    return None


async def decide(order: dict, sess: dict, journey: Optional[dict]) -> dict:
    """attribution.resolve, with Meta's ads to match link names against. Only
    a real storefront session counts as one: match_session also hands back the
    note_attributes' ids, which resolve reads from the order itself. A
    checkout handed from the Facebook app to Chrome (handoff_session) is
    decided from the in-app session it came from: its ad, and its click."""
    catalog = await meta_ads.ad_catalog()
    sess = sess if sess.get("client_id") else {}
    oid = str(order.get("id") or "")
    handed = handoff_session(sess, oid) if sess else None
    if handed:
        got = attribution.resolve(order, handed, journey=journey, catalog=catalog)
        if got["attribution"].get("meta") and (got["attribution"].get("ad_id") or got["attribution"].get("ad_name")):
            got["attribution"]["handoff"] = True
            stamp = attribution.real_fbc(sess.get("fbc"))
            if not got["fbc"] and stamp:
                # The app's click was a stand-in (fbclid=fbclid): the click id Facebook stamped on the way
                # to Chrome is the real one, and what Meta needs to credit the sale to that click.
                got = {"attribution": {**got["attribution"], "click": True}, "fbc": stamp}
            if oid:
                db.kv_set(f"handoff:{handed['client_id']}", oid)      # one checkout hand-off per in-app session
            return got
    got = attribution.resolve(order, sess, journey=journey, catalog=catalog)
    if not got["attribution"].get("meta"):
        home = same_home_session(order, sess)
        if home:
            alt = attribution.resolve(order, home, journey=None, catalog=catalog)
            if alt["attribution"].get("meta") and (alt["attribution"].get("ad_id") or alt["attribution"].get("ad_name")):
                alt["attribution"].update(same_home=True, bought_via=got["attribution"].get("channel") or "")
                return alt
    return got


SAME_HOME_HOURS = 6


def same_home_session(order: dict, sess: dict) -> dict:
    """Jan 1 2027 (#c5587, Marwan: "no way latets saleis organoivc"): the buyer clicked the ad on their phone,
    then bought on their computer from the same home 16 minutes later, so the buying browser had no ad.
    The ad click is the newest one seen from the order's own IP address, in another browser, in the
    SAME_HOME_HOURS before the sale. Only for a sale no Meta ad was found for in its own browser."""
    order_ip, _ = _order_browser(order)
    if not order_ip:
        return {}
    at = _parse_time(order.get("created_at")) or time.time()
    own = str((sess or {}).get("client_id") or "")
    for cand in db.find_sessions_by_ip(order_ip, at - SAME_HOME_HOURS * 3600):   # newest first
        if str(cand.get("client_id") or "") == own:
            continue
        seen = float(cand.get("ad_seen_at") or 0)
        if cand.get("ad_params") and at - SAME_HOME_HOURS * 3600 <= seen <= at + 60:
            return cand
    return {}


def _record(raw: Any) -> dict:
    """A stored attribution record (JSON text, or already decoded)."""
    if isinstance(raw, dict):
        return raw
    try:
        rec = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


async def credit_order(order: dict) -> dict:
    """The attribution record for an order, from everything that can be found
    about it now. Stores and sends nothing."""
    sess, _ = match_session(order)
    return (await decide(order, sess, await journey_for(order)))["attribution"]


async def process_order(row: dict, *, force: bool = False, source: str = "webhook") -> str:
    """Send one stored order to every dataset that should have it, once it's
    ready. Returns its new status: 'sent' only when all of them accepted it.

    `force` is the operator's own call (a resend): it skips the backoff. The
    row's stored forced flag keeps only the resend's intent for the retries
    after it: the start/skip rules stay ignored, and they wait out the backoff
    and go only to the datasets still missing the event, like any retry."""
    order, oid = row["order_json"], row["order_id"]
    forced = force or bool(row.get("forced"))
    kind = classify_order(order, ignore_start=forced)
    if kind in ("purchase", "renewal"):
        kind = reported_kind(oid) or kind       # sent somewhere already: every dataset gets the same event
    if is_skipped(kind) and not (forced and kind in ("before_start", "manual")):
        db.mark_order(oid, "skipped", kind=kind, count_attempt=False)
        return "skipped"
    if not force and time.time() < _next_try.get(oid, 0):
        return "pending"
    sess, how = match_session(order)
    decision = None
    prior = _record(row.get("attribution"))
    # Jan 1 2027: a manual resend of a sale decided as no Meta ad decides again (a fix may have found its ad since).
    if kind == "purchase" and "fbc" in prior and not (force and not prior.get("meta")):
        # Decided when it was first sent: a retry (a backup pixel that failed)
        # or a resend repeats that click, so every dataset and the hub agree,
        # whatever resolver version decided it.
        decision = {"attribution": prior, "fbc": prior["fbc"]}
        sess = {**sess, "decided_fbc": prior["fbc"]}
    elif kind == "purchase":
        created = _parse_time(order.get("created_at")) or row.get("received_at") or time.time()
        age = time.time() - created
        steps = match_schedule()
        last_try = forced or age >= steps[-1]
        if not last_try and time.time() < (row.get("wait_until") or 0):
            return "pending"                     # waiting for the shopper's visit to show up
        journey = await journey_for(order)
        matched = bool(sess.get("client_id")) or bool((journey or {}).get("lastVisit"))
        if matched or last_try:
            decision = await decide(order, sess, journey)
            # A browser with no ad click leaves only the first landing page, its
            # time unknown, and Shopify builds its visit record after the order:
            # that waits like a sale nobody matched, so an old click isn't sent as new.
            matched = matched and decision["attribution"].get("source") != "first_visit_unverified"
        if not matched and not last_try:
            # No browser (or one without an ad click) and no Shopify visit yet: look again at the next step.
            db.set_order_wait(oid, created + next(s for s in steps if s > age))
            return "pending"
        sess = {**sess, "decided_fbc": decision["fbc"]}
    event = build_order_event(order, kind, sess)
    try:
        checkout = express_checkout_event(order, kind, event, sess)
    except Exception:                           # never a reason to hold up the Purchase
        log.exception("InitiateCheckout for order %s couldn't be built", oid)
        checkout = None
    if decision and decision["attribution"] is not prior:
        # The record keeps the click Meta is sent (fbc), which marks it as the tracker's own decision.
        # A record reused as it was is not written again (its ad may have been named since).
        db.set_order_attribution(oid, {**decision["attribution"], "fbc": decision["fbc"]})
    trace, sent_to, errors = "", [], []
    for pixel in order_destinations(order):
        pid = pixel["pixel_id"]
        # Only the datasets that still lack the event: a retry never repeats a
        # send, and a manual resend reaches each dataset once (resend_mark).
        if db.event_already_sent(event["event_name"], event["event_id"], pid, after=row.get("resend_mark") or 0):
            continue
        if checkout:
            await _send_checkout(checkout, pixel, source, oid)
        try:
            t = await meta_capi.send_event(event, source=source, order_id=oid, pixel=pixel)
        except meta_capi.MetaError as e:
            errors.append(str(e) if pid == config.META_PIXEL_ID else f"[pixel {pid}] {e}")
            continue
        sent_to.append(pid)
        if pid == config.META_PIXEL_ID:
            trace = t
    if errors:
        _backoff(oid, row.get("attempts", 0) + 1)
        db.mark_order(oid, "failed", error="; ".join(errors)[:1000], kind=kind)
        return "failed"
    _next_try.pop(oid, None)
    db.mark_order(oid, "sent", fbtrace_id=trace, kind=kind, count_attempt=bool(sent_to))
    if kind == "purchase":
        import klaviyo                          # late: klaviyo reads the stored order this just finished
        if klaviyo.configured():
            fire_and_forget(klaviyo.push_order(oid))
        try:                                    # the first order of a subscription also sends Subscribe
            if not db.kv_get("subscribe_start"):
                db.kv_set("subscribe_start", str(time.time()))
            await send_subscribe(order, event, source)
        except Exception:                       # never a reason to fail a sent order
            log.exception("Subscribe for order %s crashed", oid)
    if kind == "purchase" and config.MAIN_AD_ACCOUNT_ID:
        try:                                    # a sale with no ad (Google, Direct, a lost tag) never waits: best match at once
            import hub
            if is_new_sale(order) and hub.needs_best_match((decision["attribution"] if decision else prior) or {}):
                fire_and_forget(hub.best_match_for_order(oid))
        except Exception:                       # never a reason to fail a sent order
            log.exception("best match for order %s couldn't be started", oid)
    if kind == "purchase" and sess.get("client_id"):
        browsers = [sess["client_id"]]
        if ((decision["attribution"] if decision else prior) or {}).get("handoff"):
            try:                                # the Facebook app's browser the checkout was handed off from
                handed = handoff_session(sess, oid)
            except Exception:
                handed = None
            if handed:
                browsers.append(handed["client_id"])
        for cid in browsers:
            try:
                await release_held(cid, identity=event.get("user_data") or {})
            except Exception:                   # never a reason to fail a sent order
                log.exception("held events for order %s couldn't be sent", oid)
    if kind == "purchase" and decision and decision["attribution"] is not prior and not decision["fbc"]:
        try:                                    # a Meta ad visit whose link named no ad: the live ads' links can
            await name_from_ad_links(order, {**decision["attribution"], "fbc": ""})
        except Exception:
            log.exception("naming order %s from the ads' links failed", oid)
    if sent_to:
        log.info("Sent %s for order %s (%s, matched by %s, %s) to %s", event["event_name"],
                 order.get("name"), oid, how, event["action_source"], ", ".join(sent_to))
    return "sent"


async def process_pending() -> dict:
    counts: dict[str, int] = {}
    for row in db.pending_orders():
        oid = row["order_id"]
        try:
            status = await process_order(row)
        except Exception as e:                    # one bad order must never block the queue
            log.exception("order %s crashed while processing", oid)
            _backoff(oid, row.get("attempts", 0) + 1)
            try:
                db.mark_order(oid, "failed", error=f"internal: {e!r}"[:1000])
            except Exception:
                log.exception("could not record the failure for order %s", oid)
            status = "failed"
        counts[status] = counts.get(status, 0) + 1
    try:
        await retry_subscribes()
    except Exception:
        log.exception("retrying Subscribe events crashed")
    return counts


def ingest_order(order: dict) -> bool:
    return db.upsert_order(order)


async def poll_orders(since_seconds: int) -> list[dict]:
    """Pull recent orders from Shopify and queue any we haven't seen.
    Returns the new orders that will actually be sent."""
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=since_seconds)
    orders = await shopify.list_orders_since(since.isoformat(timespec="seconds"))
    new = []
    for o in orders:
        if ingest_order(o):
            if not is_skipped(classify_order(o)):
                new.append(o)
        else:
            # The webhook's copy can predate tags an app adds seconds later
            # (a Kaching rebill tag); an order not yet sent picks them up here.
            db.refresh_order_tags(o)
    return new


# One shopper adding to cart again, or starting checkout again, within
# REPEAT_WINDOW of the last one Meta got is the same intent, not another add to
# cart or checkout: #c3714's buyer went back and forth three times in six minutes
# and Meta counted 3 add to carts and 3 checkouts for one sale. Since Kaching's
# gifts (Oct 22 2026) one tap adds SpermFuel+ and four gifts as separate lines and
# the storefront reports each twice: ten add to carts in a tenth of a second for
# one click, so it is one add to cart per shopper per window whatever the product.
# The repeat is kept (status "repeat", main dataset) so the hub can show it, but it
# is not sent. Purchases never go through here.
REPEAT_EVENTS = ("AddToCart", "InitiateCheckout")
REPEAT_WINDOW = 30 * 60
# The steps this process just took for a browser: a burst's events arrive together,
# before the first one's send is on record, so the claim is made the moment one is seen.
_claims: dict[tuple, float] = {}


def _products(event: dict) -> set:
    return {str(i) for i in ((event.get("custom_data") or {}).get("content_ids") or [])}


def is_repeat(event: dict, client_id: str) -> bool:
    """Whether this browser already sent Meta this step (any product) in the
    window. The first one claims the window at once (no await in between), so
    events landing in the same instant can't all get through."""
    name = event.get("event_name")
    if name not in REPEAT_EVENTS or not client_id:
        return False
    now = time.time()
    key = (db.DB_PATH, name, str(client_id))
    if now - _claims.get(key, 0.0) < REPEAT_WINDOW:
        return True
    if db.recent_pixel_sends(name, client_id, now - REPEAT_WINDOW):
        _claims[key] = now
        return True
    _claims[key] = now
    if len(_claims) > 20000:                      # old claims go; the database still knows
        for k, at in list(_claims.items()):
            if now - at >= REPEAT_WINDOW:
                del _claims[k]
    return False


def release_claim(event: dict, client_id: str) -> None:
    """A send that didn't arrive (it failed, or never left) starts no repeat block: the browser's next
    add to cart or checkout goes. A later success is on record, where is_repeat reads it."""
    _claims.pop((db.DB_PATH, event.get("event_name"), str(client_id)), None)


# Free gifts: products the store adds at no charge (Kaching's Swimmer Rebuild App,
# 90 Days To Pregnancy, the Conception Program, the Testosterone packs). Learned
# from the last GIFT_DAYS of orders: a product that was in orders but never paid
# for. An add to cart of only gifts is never sent (status "gift").
GIFT_DAYS = 14
_gifts: dict[str, Any] = {"at": 0.0, "ids": frozenset()}


def gift_products(now: Optional[float] = None) -> frozenset:
    now = now or time.time()
    if now - _gifts["at"] < 600:
        return _gifts["ids"]
    paid: dict[str, float] = {}
    try:
        for r in db.orders_since(now - GIFT_DAYS * 86400, ("sent", "skipped", "pending", "failed")):
            for item in (r.get("order_json") or {}).get("line_items") or []:
                if isinstance(item, dict) and item.get("product_id"):
                    pid = str(shopify.numeric_id(item.get("product_id")))
                    paid[pid] = paid.get(pid, 0.0) + line_paid(item)
    except Exception:                             # never a reason to stop events
        log.exception("gift products: could not read orders")
        return _gifts["ids"]
    _gifts.update(at=now, ids=frozenset(p for p, v in paid.items() if v <= 0))
    return _gifts["ids"]


def without_gifts(event: dict) -> dict:
    """An add to cart or checkout without its free gifts: the storefront lists Kaching's
    gifts at their full price (a $159 program, a $65 app) though the shopper pays nothing."""
    cd = event.get("custom_data") or {}
    contents = [c for c in cd.get("contents") or [] if isinstance(c, dict)]
    if not contents:
        return event
    gifts = gift_products()
    keep = [c for c in contents if str(c.get("id")) not in gifts]
    if not keep or len(keep) == len(contents):
        return event
    cd = {**cd, "contents": keep, "content_ids": [str(c.get("id")) for c in keep]}
    if "num_items" in cd:
        cd["num_items"] = sum(int(c.get("quantity") or 1) for c in keep)
    return {**event, "custom_data": cd}


def is_gift_only(event: dict) -> bool:
    if event.get("event_name") != "AddToCart":
        return False
    ids = _products(event)
    return bool(ids) and ids <= gift_products()


def needs_identity(sess: Optional[dict]) -> bool:
    """A browser whose current visit came from a Meta ad without a click id
    (so no real fbc), that hasn't said who it is yet."""
    if not sess or sess.get("email") or sess.get("phone") or attribution.real_fbc(sess.get("fbc")):
        return False
    try:
        params = json.loads(sess.get("ad_params") or "{}")
    except (TypeError, ValueError):
        return False
    seen = float(sess.get("ad_seen_at") or 0)
    return bool(isinstance(params, dict) and params and time.time() - seen <= HOLD_AD_DAYS * 86400)


def _with_identity(event: dict, identity: dict) -> dict:
    """The event with the shopper's email, phone, name and address (hashed) added
    to what it had; its own click, browser, IP and time stay as they were."""
    ud = dict(event.get("user_data") or {})
    for k in IDENTITY_KEYS:
        v = identity.get(k)
        if not v:
            continue
        if isinstance(v, list) and isinstance(ud.get(k), list):
            ud[k] = list(dict.fromkeys([*ud[k], *v]))
        elif not ud.get(k):
            ud[k] = v
    return {**event, "user_data": ud}


async def _send_held(row: dict, identity: Optional[dict]) -> bool:
    if not db.claim_held(row["id"]):
        return False                              # already on its way
    event = _with_identity(row["payload"], identity or {})
    delivered = False
    for pixel in meta_capi.destinations():
        try:
            await meta_capi.send_event(event, source="released", attempts=2, pixel=pixel,
                                       client_id=row.get("client_id") or "")
            delivered = delivered or pixel["pixel_id"] == config.META_PIXEL_ID
        except meta_capi.MetaError:
            pass                                  # recorded as failed, like any storefront event
        except Exception:
            log.exception("held event send to %s crashed", pixel["pixel_id"])
    if not delivered:
        release_claim(event, row.get("client_id") or "")
    return True


async def release_held(client_id: str, identity: Optional[dict] = None) -> int:
    """Send this browser's held add to carts and checkouts with who the shopper
    is: `identity` (the order's user data), else the email or phone its session
    now has. Nothing yet when neither is known."""
    if not client_id:
        return 0
    rows = db.held_events(time.time() - HOLD_LOOKBACK, client_id=client_id)
    if not rows:
        return 0
    if not identity:
        sess = db.get_session(client_id) or {}
        if not (sess.get("email") or sess.get("phone")):
            return 0
        identity = session_user_data(sess)
    sent = 0
    for row in rows:
        sent += await _send_held(row, identity)
    return sent


async def release_expired(now: Optional[float] = None) -> int:
    """Held events that waited HOLD_SECONDS for an email go as they are (with
    whatever the session learned meanwhile). Looks at most once a minute."""
    now = now or time.time()
    if now - _held_sweep["at"] < 60:
        return 0
    _held_sweep["at"] = now
    sent = 0
    for row in db.held_events(now - HOLD_LOOKBACK, before=now - HOLD_SECONDS):
        sess = db.get_session(row.get("client_id") or "") or {}
        known = sess.get("email") or sess.get("phone")
        sent += await _send_held(row, session_user_data(sess) if known else None)
    return sent


def carries_contact(name: Any) -> bool:
    """Storefront events whose checkout object may hold the shopper's email or phone."""
    name = str(name or "")
    return name.startswith("checkout_") or name == "payment_info_submitted"


async def send_pixel_event(event: dict, client_id: str = "") -> None:
    try:
        gift = is_gift_only(event)
    except Exception:                             # never a reason to lose a real event
        log.exception("gift check failed")
        gift = False
    if gift:
        db.record_event(event["event_name"], event["event_id"], "pixel", "gift", event, client_id=client_id)
        return
    try:
        event = without_gifts(event)
    except Exception:                             # never a reason to lose a real event
        log.exception("gift trim failed")
    try:
        repeat = is_repeat(event, client_id)
    except Exception:                             # never a reason to lose a real event
        log.exception("repeat check failed")
        repeat = False
    if repeat:
        db.record_event(event["event_name"], event["event_id"], "pixel", "repeat", event, client_id=client_id)
        return
    delivered = False
    try:
        delivered = await _send_or_hold(event, client_id)
    finally:
        if not delivered:                         # only a send that arrived (or is held) starts the repeat block
            release_claim(event, client_id)


async def _send_or_hold(event: dict, client_id: str) -> bool:
    """Send a storefront event, or hold it for the shopper's email. True when the main dataset accepted
    it or it is waiting to go."""
    try:
        hold = event.get("event_name") in HOLD_EVENTS and bool(client_id) and needs_identity(db.get_session(client_id))
    except Exception:                             # never a reason to lose a real event
        log.exception("hold check failed")
        hold = False
    if event.get("event_name") == "InitiateCheckout":
        try:                                      # the add to cart goes first, so Meta sees the steps in order
            await send_stand_in_add_to_cart(event, client_id, hold)
        except Exception:                         # never a reason to lose the checkout
            log.exception("stand-in add to cart crashed")
    if hold:
        db.record_event(event["event_name"], event["event_id"], "pixel", "held", event, client_id=client_id)
        return True
    delivered = False
    for pixel in meta_capi.destinations():
        try:
            await meta_capi.send_event(event, source="pixel", attempts=2, pixel=pixel, client_id=client_id)
            delivered = delivered or pixel["pixel_id"] == config.META_PIXEL_ID
        except meta_capi.MetaError:
            pass                                  # recorded as failed; reported in /report
        except Exception:                         # never let a background send crash the loop
            log.exception("pixel event send to %s crashed", pixel["pixel_id"])
    return delivered


# Dec 10 2026 (Marwan: "no ATC logging"): a landing page that links straight to checkout (untamed.getcoresupps.com) skips every store page, so no browser AddToCart fires; the checkout stands in for it.
# A checkout started by a browser that sent Meta no add to cart in the last STAND_IN_WINDOW sends
# one, first: event id atc_checkout_<checkout token> (a second webhook for the same checkout never
# repeats it), the checkout's own user data, paid items and page, a second before the checkout.
# Source "checkout" tells it apart from a browser's add to cart (source "pixel") in the hub.
STAND_IN_WINDOW = 2 * 3600
STAND_IN_SOURCE = "checkout"


def add_to_cart_seen(client_id: str, now: Optional[float] = None) -> bool:
    """Whether Meta already got (or holds) an add to cart from this browser, or from a checkout
    standing in for it, in the stand-in window. Reads what is_repeat reads."""
    if not client_id:
        return False
    now = now or time.time()
    since = now - STAND_IN_WINDOW
    if now - _claims.get((db.DB_PATH, "AddToCart", str(client_id)), 0.0) < STAND_IN_WINDOW:
        return True                               # one this process just took, its send not on record yet
    return bool(db.recent_pixel_sends("AddToCart", client_id, since)) or db.checkout_add_to_cart_sent(client_id, since)


def page_add_to_cart_seen(checkout_event: dict, client_id: str, session: Optional[dict] = None,
                          now: Optional[float] = None) -> bool:
    """Whether the landing page itself already sent Meta an add to cart for this shopper in the stand-in
    window (POST /lp, source "landing"). The page stores it under its own _fbp; the storefront shares that
    cookie across *.getcoresupps.com, so the checkout's fbp is the join. The session's fbp, the page's
    core_fbp link tag (landing_fbp) and the checkout's own user data all count."""
    session = session or {}
    ids = [(checkout_event.get("user_data") or {}).get("fbp"), session.get("fbp"), session.get("landing_fbp"), client_id]
    return db.landing_add_to_cart_sent([i for i in ids if i], (now or time.time()) - STAND_IN_WINDOW)


def stand_in_add_to_cart(checkout_event: dict, token: str) -> Optional[dict]:
    """The AddToCart a checkout stands in for: the checkout's user data and paid items (its free
    gifts are already left out), page and value, a second earlier. None for a checkout of gifts only."""
    cd = checkout_event.get("custom_data") or {}
    ids = _products(checkout_event)
    if ids and ids <= gift_products():
        return None
    when = checkout_event.get("event_time")
    event = {
        "event_name": "AddToCart",
        "event_time": int(when) - 1 if when else int(time.time()) - 1,
        "event_id": f"atc_checkout_{token}",
        "action_source": checkout_event.get("action_source") or "website",
        "event_source_url": checkout_event.get("event_source_url"),
        "user_data": dict(checkout_event.get("user_data") or {}),
        "custom_data": {k: cd[k] for k in ("value", "currency", "content_type", "content_ids", "contents", "num_items")
                        if k in cd},
    }
    return {k: v for k, v in event.items() if v is not None}


async def send_stand_in_add_to_cart(checkout_event: dict, client_id: str, hold: bool = False) -> bool:
    """Send (or, when the checkout itself is held for the shopper's email, hold) the add to cart
    a checkout stands in for. False when the browser already had one, or it was already sent."""
    if add_to_cart_seen(client_id):
        return False
    session = db.get_session(client_id) or {} if client_id else {}
    # Dec 12 2026: the Untamed page now sends AddToCart on the buy tap; the checkout stand-in only fills in when the page didn't.
    if page_add_to_cart_seen(checkout_event, client_id, session):
        return False
    token = _s(session.get("checkout_token"), 100) or _s(str(checkout_event.get("event_id") or "")[len("InitiateCheckout_"):], 100)
    if not token:
        return False
    atc = stand_in_add_to_cart(checkout_event, token)
    if not atc:
        return False
    if hold and db.event_held_or_sent("AddToCart", atc["event_id"]):
        return False
    if client_id:
        # Taken before the send (no await since the check): on the cash-on-delivery form the tap reports its add to
        # cart and its checkout in the same instant, and the browser's own, landing second, went to Meta too.
        _claims[(db.DB_PATH, "AddToCart", str(client_id))] = time.time()
    if hold:
        db.record_event("AddToCart", atc["event_id"], "pixel", "held", atc, client_id=client_id)
        return True
    sent = False
    for pixel in meta_capi.destinations():
        if db.event_already_sent("AddToCart", atc["event_id"], pixel["pixel_id"]):
            continue
        try:
            await meta_capi.send_event(atc, source=STAND_IN_SOURCE, attempts=2, pixel=pixel, client_id=client_id)
            sent = True
        except meta_capi.MetaError:
            pass                                  # recorded as failed; the checkout goes out regardless
        except Exception:
            log.exception("stand-in add to cart send to %s crashed", pixel["pixel_id"])
    if not sent:
        release_claim(atc, client_id)             # nothing arrived: the browser's own add to cart may go
    return sent


# A storefront event whose send timed out (Oct 23 2026: one shopper's add to cart, checkout
# and page view hit a ConnectTimeout to Meta at once, on both datasets) goes again: every
# RETRY_EVERY seconds, for RETRY_HOURS, at most RETRY_TRIES sends in all. Meta takes events up
# to 7 days old and drops a repeat of the same event_id, so a late copy is safe. A refusal
# from Meta itself is never resent: that is a problem to fix, not to repeat.
RETRY_EVERY = 120
RETRY_HOURS = 24
RETRY_TRIES = 4
_retry_state = {"at": 0.0}


async def retry_timed_out(now: Optional[float] = None) -> int:
    now = now or time.time()
    if now - _retry_state["at"] < RETRY_EVERY:
        return 0
    _retry_state["at"] = now
    pixels = {p["pixel_id"]: p for p in meta_capi.destinations()}
    sent = 0
    for row in db.timed_out_pixel_events(now - RETRY_HOURS * 3600, now - 60, RETRY_TRIES):
        pixel = pixels.get(row["pixel_id"])
        if not pixel or not row["payload"].get("event_name"):
            continue
        # A landing page's, stand-in's or order's event keeps its source: the stand-in looks them up by it.
        source = "pixel-retry" if row["source"] == "pixel" else row["source"]
        try:
            await meta_capi.send_event(row["payload"], source=source, attempts=1, pixel=pixel,
                                       client_id=row.get("client_id") or "", order_id=row.get("order_id") or "")
            sent += 1
        except meta_capi.MetaError:
            pass                                  # recorded as failed again; tried later
        except Exception:
            log.exception("retry of %s crashed", row["event_id"])
    if sent:
        log.info("Resent %d event(s) that had timed out", sent)
    return sent


# --- attribution backfill ------------------------------------------------------

BACKFILL_DAYS = 7


async def refresh_identity(order: dict, rec: Any) -> bool:
    """Name the ad of a sale the tracker sent as a bare click (#c3711: the
    browser kept only its _fbc cookie), from Shopify's visit record and the
    order's landing page, when one of them is provably that same click
    (attribution.sent_click_identity). Only the ad's names, ids and landing
    page are written; the fbc, source and click time stay what Meta got, and
    nothing is sent or resent. True when the record was updated."""
    if not attribution.needs_identity(rec):
        return False
    journey = await journey_for(order)
    found = attribution.sent_click_identity(rec, order, journey, await meta_ads.ad_catalog())
    if not found and rec.get("source") == "browser":
        # A checkout handed from the Facebook app to Chrome whose in-app session
        # the tracker saw late (#c4088): the ad it came from, by name only; the
        # click Meta was sent stays.
        sess, _ = match_session(order)
        if sess.get("client_id") and handoff_session(sess, str(order.get("id") or "")):
            new = (await decide(order, sess, None))["attribution"]
            if new.get("handoff") and (new.get("ad_id") or new.get("ad_name")):
                found = {**{k: new.get(k) for k in attribution.IDENTITY_KEYS}, "identity_refreshed": "handoff"}
    if not found:
        found = await name_from_meta_credit(order, rec)
    return bool(found) and db.refresh_order_identity(str(order["id"]), rec["fbc"], found)


# Meta files a purchase in its per-ad report a while after it happens.
META_CREDIT_AFTER = 20 * 60
META_CREDIT_DAYS = 2


def _value_match(a: float, b: float) -> bool:
    return abs(a - b) <= max(1.0, 0.02 * max(a, b))


async def name_from_meta_credit(order: dict, rec: dict) -> Optional[dict]:
    """The ad of a sale sent with a real click but no ad (#c4095: the link had a
    click ID and nothing else), from Meta's own report: the purchases Meta
    credits to each ad in the hour the sale happened, less the ones the store's
    named sales of that hour explain. When exactly one ad has a purchase left
    over, of this sale's value, Meta credited this sale to it. The identity
    only, by name; nothing is sent. None when it can't be told."""
    if not (isinstance(rec, dict) and rec.get("fbc") and not rec.get("ad_id") and not rec.get("ad_name")):
        return None
    at = _parse_time(order.get("created_at"))
    if not at or not (META_CREDIT_AFTER <= time.time() - at <= META_CREDIT_DAYS * 86400) \
            or not config.META_AD_ACCOUNT_IDS:
        return None
    try:
        value = float(order.get("total_price") or 0)
    except (TypeError, ValueError):
        return None
    tz = await meta_ads.account_tz(config.META_AD_ACCOUNT_IDS[0])
    when = dt.datetime.fromtimestamp(at, tz)
    report = await meta_ads.hourly_ad_purchases(when.date().isoformat())
    if not report:
        return None
    left = {ad_id: dict(e) for (ad_id, hour), e in report.items() if hour == when.hour}
    hour_start = when.replace(minute=0, second=0, microsecond=0).timestamp()
    for row in db.orders_since(hour_start - 3 * 86400, ("sent", "failed", "pending")):
        other = row["order_json"]
        t = _parse_time(other.get("created_at")) or 0
        if str(row["order_id"]) == str(order.get("id")) or not (hour_start <= t < hour_start + 3600):
            continue
        ad = str((row["attribution"] or {}).get("ad_id") or "")
        if ad in left:                          # a purchase this ad got from a sale the store already named
            left[ad]["n"] -= 1
            try:
                left[ad]["value"] -= float(other.get("total_price") or 0)
            except (TypeError, ValueError):
                pass
    found = [e for e in left.values() if e["n"] >= 0.5 and _value_match(e["value"], value)]
    if len(found) != 1:
        return None
    e = found[0]
    log.info("Order %s: its click named no ad; Meta credits it to %s; nothing was sent",
             order.get("name") or order.get("id"), e["ad_name"] or e["ad_id"])
    return {"ad_id": e["ad_id"], "adset_id": e["adset_id"] or None, "campaign_id": e["campaign_id"] or None,
            "ad_name": e["ad_name"], "adset_name": e["adset_name"], "campaign_name": e["campaign_name"],
            "lp": rec.get("lp") or "", "ids_stripped": bool(rec.get("ids_stripped")), "via": rec.get("via") or "",
            "qs": rec.get("qs") or "", "identity_refreshed": "meta_credit"}


# How long after a sale its credit is checked against late pixel events.
REALIGN_DAYS = 2


def _same_credit(a: dict, b: dict) -> bool:
    if a.get("ad_id") or b.get("ad_id"):
        return str(a.get("ad_id") or "") == str(b.get("ad_id") or "")
    return str(a.get("ad_name") or "") == str(b.get("ad_name") or "")


def _without_self_assists(rec: dict, sess: dict) -> dict:
    """The record without assists that are its own closing ad under an older
    link name: an assist with no ad id whose ad set and ad names are the ones
    this browser's link for the closer carried (#c3737: "MOF 3 - Copy" in B1 VSL
    is BOF). `rec` itself when there is nothing to take away."""
    closer = str(rec.get("ad_id") or "")
    if not closer:
        return rec
    names = {(attribution._low(v.get("adset_name")), attribution._low(v.get("ad_name")))
             for v in attribution.ad_history(sess.get("ad_history")) if str(v.get("ad_id") or "") == closer}
    assists = rec.get("assists") or []
    kept = [a for a in assists if a.get("ad_id") or
            (attribution._low(a.get("adset_name")), attribution._low(a.get("ad_name"))) not in names]
    return rec if len(kept) == len(assists) else {**rec, "assists": kept}


def _assist_id(a: dict) -> str:
    return str(a.get("ad_id") or "") or "name:" + str(a.get("ad_name") or "").strip().lower()


def unclicked_without_ad(rec: Any) -> bool:
    """A sale the tracker sent to Meta with no click (its record keeps fbc '')
    that it credits to no ad, and that name_from_ad_links hasn't decided."""
    return (isinstance(rec, dict) and "fbc" in rec and not rec.get("fbc")
            and not rec.get("ad_id") and not rec.get("ad_name") and not rec.get("named_by"))


async def _realign_unclicked(order: dict, rec: dict) -> bool:
    """A sale Meta got without a click that its record credits to no ad,
    decided again once its browser shows the Meta ad visit it came from (a page
    view that came in late, or one replay_dropped_arrivals recovered). Meta got
    no click, so any ad found is credited by the visit alone; nothing is sent."""
    if not unclicked_without_ad(rec):
        return False
    sess, _ = match_session(order)
    if not sess.get("client_id"):
        return False
    new = await decide(order, sess, None)
    if new["fbc"] or not new["attribution"].get("meta"):
        return False
    if not (new["attribution"].get("ad_id") or new["attribution"].get("ad_name")):
        return await name_from_ad_links(order, {**new["attribution"], "fbc": ""})
    if db.realign_unclicked_attribution(str(order["id"]), {**new["attribution"], "fbc": "", "realigned": True}):
        log.info("Order %s: credited to the ad its shopper came from (no click was sent); nothing was sent",
                 order.get("name") or order["id"])
        return True
    return False


# --- a sale whose ad link named no ad (#c4085) --------------------------------------------

NAMED_BY_LINKS = "ad_links"
# Meta files a click under the hour its ad was shown, and its hourly numbers
# arrive late: a sale with several ads to choose from waits this long for them
# before the ad set and campaign they share are credited instead.
SETTLE_SECONDS = 6 * 3600


def _hour_of(at: float, tz) -> tuple[str, int]:
    d = dt.datetime.fromtimestamp(at, tz)
    return d.date().isoformat(), d.hour


async def name_from_ad_links(order: dict, rec: dict) -> bool:
    """Name the ad of a sale from a Meta ad visit whose link carried no ids and
    no names (#c4085: the "top" ads' website URL had no URL parameters, so the
    listicle had only the stand-in fbclid to pass on). By elimination among
    the ads whose link didn't name them when the shopper arrived
    (meta_ads.unnamed_ads_at, from its reads of the live ads): the ones whose
    link leads where the shopper came through (a landing page, or the store
    itself), and, when several do, the one Meta shows a link click for in that
    hour. One ad: the record names it. Several in one campaign, once Meta has
    had SETTLE_SECONDS to file the click: their ad set (when one) and campaign
    are named and the record is marked ambiguous. Written once (named_by
    "ad_links"); nothing is sent, Meta got the sale by the shopper's details."""
    if not (unclicked_without_ad(rec) and rec.get("meta")):
        return False
    at = float(rec.get("click_at") or attribution.order_time(order) or 0)
    if not at:
        return False
    await meta_ads.ad_links()                   # a fresh read when one is due, so today's ads are on record
    through_page = bool(rec.get("lp"))          # came through a landing page, not straight to the store
    cands = [c for c in meta_ads.unnamed_ads_at(at)
             if c["link"] and bool(attribution.referrer_host(c["link"])) == through_page]
    if not cands:
        return False
    if len(cands) > 1:
        day, hour = _hour_of(at, await meta_ads.account_tz(config.META_AD_ACCOUNT_IDS[0]))
        clicks = await meta_ads.hourly_link_clicks(day, [c["ad_id"] for c in cands])
        clicked = [c for c in cands if any(clicks.get(c["ad_id"], {}).get(h) for h in (hour, hour - 1))]
        if clicked:
            cands = clicked
        elif time.time() - at < SETTLE_SECONDS:
            return False                        # Meta hasn't filed the click yet: asked again later
    keys = ("ad_id", "adset_id", "campaign_id", "ad_name", "adset_name", "campaign_name")
    if len(cands) == 1:
        named = {**{k: cands[0][k] for k in keys}, "ambiguous": False}
    else:
        if len({c["campaign_id"] for c in cands}) != 1:
            return False
        one_set = len({c["adset_id"] for c in cands}) == 1
        c = cands[0]
        named = {"ad_id": None, "ad_name": "", "ambiguous": True,
                 "adset_id": c["adset_id"] if one_set else None, "adset_name": c["adset_name"] if one_set else "",
                 "campaign_id": c["campaign_id"], "campaign_name": c["campaign_name"]}
    record = {**rec, **named, "fbc": "", "named_by": NAMED_BY_LINKS, "realigned": True}
    if db.realign_unclicked_attribution(str(order["id"]), record):
        log.info("Order %s: its link named no ad; named %s from the live ads' links; nothing was sent",
                 order.get("name") or order["id"],
                 named["ad_name"] or f"{named['campaign_name']} > {named['adset_name'] or 'several ad sets'}")
        return True
    return False


# The "top" ads of sperm 2 (created Oct 4 2026, 11:23 PM) ran with no URL
# parameters until the owner's edit of Oct 5 went live that night, so their
# shoppers arrived with nothing but the stand-in fbclid (#c4085). That was
# before the tracker read the ads' links, so it is told here, once.
LINKS_SEED = "1"
LINKS_SEED_SPAN = (1791170600.0, 1791259200.0)    # Oct 4 2026 11:23 PM to Oct 6 12:00 AM ET
LINKS_SEED_ROWS = {
    "120250979179220090": {"ad_name": "New Sales Ad - Copy"},
    "120250979236770090": {"ad_name": "New Sales Ad - Copy 2"},
}
LINKS_SEED_WHERE = {"adset_id": "120250978988210090", "adset_name": "top", "campaign_id": "120250978399360090",
                    "campaign_name": "sperm 2", "link": "https://fertility-supplements-ranked.netlify.app/?fbclid=fbclid"}


def seed_unnamed_links() -> None:
    if db.kv_get("ad_links_seed") == LINKS_SEED:
        return
    first, last = LINKS_SEED_SPAN
    for ad_id, row in LINKS_SEED_ROWS.items():
        meta_ads.note_unnamed(ad_id, {**LINKS_SEED_WHERE, **row}, first, last)
    db.kv_set("ad_links_seed", LINKS_SEED)


ARRIVAL_REPLAY = "1"                 # bump to replay again
ARRIVAL_REPLAY_DAYS = 2


def replay_dropped_arrivals() -> int:
    """Once: record again the Meta ad visits the pixel reported whose link's
    only Meta sign was a stand-in fbclid (sperm 2's ads without URL parameters).
    Between 0b3fe84 and its fix they weren't taken as ad visits, so their sales
    were credited to no ad (#c4081). Each goes to its browser in time order,
    never over a newer visit; the hub's checks then credit the sales."""
    if db.kv_get("arrival_replay") == ARRIVAL_REPLAY:
        return 0
    done = 0
    for r in db.stand_in_page_views(time.time() - ARRIVAL_REPLAY_DAYS * 86400):
        ad = attribution.ad_params_from_url(r["url"])
        if not ad:
            continue
        sess = db.get_session(r["client_id"]) or {}
        if float(sess.get("ad_seen_at") or 0) >= float(r["created_at"]) - 0.002:
            continue                                # this visit or a newer one is already on record
        db.upsert_session(r["client_id"], arrival={"params": attribution.with_landing(ad), "fbclid": "",
                                                   "at": float(r["created_at"])})
        done += 1
    db.kv_set("arrival_replay", ARRIVAL_REPLAY)
    if done:
        log.info("Replayed %d Meta ad visit(s) the pixel had reported but the tracker hadn't recorded", done)
    return done


async def realign_sent(order: dict, rec: Any) -> bool:
    """A sent sale's stored credit, decided again from its browser as it is now,
    when the new decision picks the very click Meta was sent (the same fbc) but
    names another ad: the record is corrected to match what Meta got. Late
    pixel events cause it (#c3744: the BOF page view arrived after the sale, so
    the record named the ad clicked 7 minutes before). Nothing is sent or
    resent, and the fbc never changes. True when the record was rewritten."""
    if unclicked_without_ad(rec):
        return await _realign_unclicked(order, rec)
    if not (isinstance(rec, dict) and rec.get("meta") and rec.get("fbc")):
        return False
    sess, _ = match_session(order)
    if not sess.get("client_id"):
        return False
    restored = attribution.restore_click(rec, sess.get("ad_history"))
    if restored is not rec:
        # Its checkout page hid the click (#c5393): the same ad, now with the click Meta was sent.
        if not db.realign_order_attribution(str(order["id"]), rec["fbc"], restored):
            return False
        log.info("Order %s: its ad click was put back on the record; nothing was sent", order.get("name") or order["id"])
        return True
    cleaned = _without_self_assists(rec, sess)
    new = await decide(order, sess, None)
    if new["fbc"] != rec["fbc"]:
        # The browser has moved on since (a later click): only the proven cleanup applies.
        if cleaned is rec:
            return False
        return db.realign_order_attribution(str(order["id"]), rec["fbc"], {**cleaned, "realigned": True})
    tidied, rec = cleaned is not rec, cleaned
    if rec.get("identity_refreshed") and not _same_credit(new["attribution"], rec):
        # Named after the sale from evidence the browser doesn't hold (Meta's own report, Shopify's
        # visit record, a hand-off; #c4095): a decision from the browser alone never undoes it.
        return db.realign_order_attribution(str(order["id"]), rec["fbc"], {**rec, "realigned": True}) if tidied else False
    if _same_credit(new["attribution"], rec):
        # Same closer: only assists that turn out to be wrong are taken away (#c3737: the
        # closer under its old link name). Assists are never added here: this decision
        # doesn't read Shopify's visit record, which the first one may have used.
        old_ids = [_assist_id(a) for a in rec.get("assists") or []]
        new_ids = {_assist_id(a) for a in new["attribution"].get("assists") or []}
        kept = [a for a, k in zip(rec.get("assists") or [], old_ids) if k in new_ids]
        if len(kept) == len(old_ids) and not tidied:
            return False
        fixed = {**rec, "assists": kept, "realigned": True}
        return db.realign_order_attribution(str(order["id"]), rec["fbc"], fixed)
    fixed = {**new["attribution"], "fbc": rec["fbc"], "realigned": True}
    if db.realign_order_attribution(str(order["id"]), rec["fbc"], fixed):
        log.info("Order %s: stored credit corrected to the ad of the click Meta was sent; nothing was sent",
                 order.get("name") or order["id"])
        return True
    return False


async def refresh_identities() -> int:
    """Every sent record of the last BACKFILL_DAYS days that names no ad gets
    refresh_identity. Safe to run any number of times: a named record is left
    alone. Returns how many it named."""
    since = time.time() - BACKFILL_DAYS * 86400
    done = 0
    for row in db.orders_since(since - 3 * 86400, ("sent", "failed")):
        order = row["order_json"]
        if (_parse_time(order.get("created_at")) or 0) < since or not is_new_sale(order, row["reported"] or ""):
            continue
        rec = row["attribution"]
        if isinstance(rec, dict) and rec.get("meta") and not rec.get("fbc"):
            # Decided before records kept the click Meta was sent (#c3711, #c3712 on the first
            # day): take it from the Purchase itself, so the sale can be named and checked
            # like any other. The Purchase is what Meta got; nothing is sent.
            fbc = db.sent_purchase_fbc(row["order_id"])
            if fbc and db.keep_sent_fbc(row["order_id"], fbc):
                rec = {**rec, "fbc": fbc}
        try:
            done += await refresh_identity(order, rec)
            # At startup the whole BACKFILL_DAYS window is checked once; the hub keeps checking
            # the last REALIGN_DAYS as pixel events come in late.
            rec = db.orders_by_id([row["order_id"]]).get(str(row["order_id"]), {}).get("attribution")
            done += await realign_sent(order, rec)
        except Exception:
            log.exception("ad name refresh: order %s failed", row["order_id"])
    return done


async def backfill_attribution() -> int:
    """At startup: name the ads of sent records that name none
    (refresh_identities, every start), then, once per resolver version,
    re-decide the stored credit of the last BACKFILL_DAYS days' new sales
    (sent or skipped) with the current resolver. Records it already wrote stay
    as they are, and so does every record the tracker sent (it carries the
    fbc), whatever version decided it: they are what Meta was sent. Nothing is
    ever sent or resent to Meta here; a Purchase can't be corrected after the
    fact, and a resend under a new id would count twice. Returns how many
    records it rewrote."""
    replay_dropped_arrivals()
    seed_unnamed_links()
    named = await refresh_identities()
    if named:
        log.info("Ad name refresh: named the ad of %d sent sale(s); nothing was sent to Meta", named)
    version = str(attribution.RESOLVER_VERSION)
    if db.kv_get("attribution_backfill") == version:
        return named
    since = time.time() - BACKFILL_DAYS * 86400
    done = 0
    # received_at can trail created_at: the reconciler reads 3 days back.
    for row in db.orders_since(since - 3 * 86400):
        order = row["order_json"]
        if (_parse_time(order.get("created_at")) or 0) < since or not is_new_sale(order, row["reported"] or ""):
            continue
        rec = row["attribution"] or {}
        if "fbc" in rec or rec.get("v", 0) >= attribution.RESOLVER_VERSION:
            continue
        try:
            db.set_order_attribution(row["order_id"], await credit_order(order))
            done += 1
        except Exception:
            log.exception("attribution backfill: order %s failed", row["order_id"])
    db.kv_set("attribution_backfill", version)
    log.info("Attribution backfill v%s: re-decided %d order(s) from the last %d days; nothing was sent to Meta",
             version, done, BACKFILL_DAYS)
    return named + done


# --- operator actions (Claude tools and hub buttons) ------------------------

BEFORE_GO_LIVE_NOTE = ("This order was placed before go-live, so WeTracked already sent it to Meta under its "
                       "own event id. Sending it again makes Meta count it twice.")


def missing_datasets(row: dict) -> list[dict]:
    """The datasets a stored order's event still has to reach: the ones that
    never accepted it, or not since the operator's last resend (resend_mark).
    The event is the one the order was reported as, once it was."""
    order, oid = row["order_json"], str(row["order_id"])
    kind = reported_kind(oid) or classify_order(order, ignore_start=True)
    name, event_id = order_event_key(kind, oid)
    return [p for p in order_destinations(order)
            if not db.event_already_sent(name, event_id, p["pixel_id"], after=row.get("resend_mark") or 0)]


async def resend_order(order_id: str, allow_before_go_live: bool = True, only_missing: bool = False) -> dict:
    """Re-fetch the order from Shopify and send it now, even if it was sent
    before (Meta dedupes on event_id) or falls before the tracking start.
    With `only_missing` (an approved suggestion) it goes only to the datasets
    that don't have it yet, and when none is missing nothing is sent
    (already_sent). WeTracked sent every order placed before go-live under
    its own event id, so resending one counts it twice: the hub refuses
    (allow_before_go_live=False) and Claude's tool gets a warning with the result."""
    oid = shopify.numeric_id(order_id)
    if not oid:
        return {"error": "order_id must be the numeric Shopify order id"}
    try:
        order = await shopify.get_order(oid)
    except Exception as e:
        return {"order_id": oid, "error": f"Could not load the order from Shopify: {e}"}
    before = (_parse_time(order.get("created_at")) or time.time()) < go_live_at()
    if before and not allow_before_go_live:
        return {"order_id": oid, "order_name": order.get("name"), "status": "refused", "before_go_live": True,
                "was_sent_before": False, "note": "", "order": {}, "events": []}
    previous = db.get_order(oid)
    db.upsert_order(order)
    db.reset_order(oid, order=order, forced=True, only_missing=only_missing)
    row = db.get_order(oid)
    nothing_missing = only_missing and not missing_datasets(row)
    status = await process_order(row, force=True, source="manual")
    after = db.get_order(oid) or {}
    after.pop("order_json", None)
    out = {
        "order_id": oid, "order_name": order.get("name"), "status": status,
        "was_sent_before": bool(previous and previous.get("status") == "sent"),
        "already_sent": nothing_missing and status == "sent",
        "note": "Meta dedupes on event_id, so a repeat send is not double-counted." if previous else "",
        "order": after,
        "events": db.events_for_order(oid, limit=5),
    }
    if before:                                  # Meta's dedupe doesn't reach WeTracked's copy
        out.update(before_go_live=True, warning=BEFORE_GO_LIVE_NOTE, note=BEFORE_GO_LIVE_NOTE)
    return out


async def send_test_event(test_event_code: str, pixel_id: Optional[str] = None) -> dict:
    """One PageView tagged with a Test Events code, to prove a pixel's token works."""
    pixel = next((p for p in meta_capi.destinations() if p["pixel_id"] == (pixel_id or config.META_PIXEL_ID)),
                 None)
    if pixel is None:
        return {"ok": False, "error": f"pixel {pixel_id} is not configured"}
    if not _s(test_event_code, 64):
        return {"ok": False, "error": "enter the code from Events Manager > Test events"}
    event = {
        "event_name": "PageView",
        "event_time": int(time.time()),
        "event_id": f"test_{int(time.time() * 1000)}",
        "action_source": "website",
        "event_source_url": config.STORE_URL or f"https://{config.SHOPIFY_STORE}.myshopify.com",
        "user_data": meta_capi.build_user_data(ip="127.0.0.1", user_agent="meta-tracker-test"),
    }
    try:
        trace = await meta_capi.send_event(event, source="test", test_event_code=_s(test_event_code, 64),
                                           attempts=1, pixel=pixel)
        return {"ok": True, "pixel_id": pixel["pixel_id"], "fbtrace_id": trace,
                "next": "Check Events Manager > Test events for a PageView from this server."}
    except meta_capi.MetaError as e:
        return {"ok": False, "pixel_id": pixel["pixel_id"], "error": str(e)}


def fire_and_forget(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


_background: set = set()
