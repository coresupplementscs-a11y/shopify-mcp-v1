"""Server copies of the landing pages' own Meta events (the listicles and the quiz).

The pages fire these from the visitor's browser with an eventID, and post the
same event here; the tracker sends it to Core Club through the Conversions API
with that same event_id, so Meta merges the two (one event, never two). Ad
blockers and iPhone privacy settings drop some browser events; the server
copy still arrives, so the "read the listicle" audience and Meta's picture of
who reads are fuller.

Only event names and neutral fields ever leave: no quiz answers, scores or
anything about the visitor's health (the build checklist's rule 5). Test
copies of the pages (localhost, ?jump=, ?noredirect=) never send.
"""
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

import attribution
import meta_capi

# The events a landing page may send. ViewContent stays the store's own product
# view: the pages fire ListicleView / QuizView instead.
# Nov 14 2026: PageView too. The pages' browser PageView is what Meta counts as a landing page view;
# ad blockers and iPhone settings dropped about 1 in 5, so the page now sends a server copy with the
# same event id (Meta merges the pair).
# Dec 12 2026: AddToCart too. The Untamed page links straight to checkout, so its buy tap is the only add to cart
# there is; the page sends it with the bundle's value and items (see _cart_data), and the checkout's stand-in
# (tracking.send_stand_in_add_to_cart) skips a browser whose page already sent one.
EVENTS = {"PageView", "ListicleView", "QuizView", "QuizStart", "ReportRead", "AdvertorialClickout", "QuizComplete",
          "AddToCart"}
NO_CUSTOM = {"QuizComplete"}                  # its labels were health results: nothing rides along
TEST_PAGE = re.compile(r"[?&](jump|noredirect)=")
LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "[::1]", "::1"}
MAX_AGE = 7 * 86400                           # Meta refuses website events older than 7 days
CART_EVENTS = {"AddToCart"}                   # these carry the bundle's money and items
CART_CONTENT_TYPES = {"product", "product_group"}
CART_MAX_ITEMS = 20                           # lines in content_ids / contents
CART_ID = re.compile(r"[A-Za-z0-9_\-]{1,40}")
CART_CURRENCY = re.compile(r"[A-Za-z]{3}")


def _s(v: Any, limit: int) -> str:
    return str(v if v is not None else "").strip()[:limit]


def test_copy(url: str) -> bool:
    """A local preview or a ?jump= test link: its events never reach Meta."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return True
    return host in LOCAL_HOSTS or host.endswith(".localhost") or bool(TEST_PAGE.search(url))


def _num(v: Any, hi: float) -> Optional[float]:
    """A finite number above 0 and at most `hi`; never a bool or a string."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if 0 < v <= hi and v == v else None


def _cart_data(p: dict) -> dict:
    """The money and items of a cart event, each field checked and capped; whatever fails is left out.
    Only these six fields ride along (never free text), so nothing about the visitor's health can."""
    out: dict[str, Any] = {}
    value, currency = _num(p.get("value"), 100000), _s(p.get("currency"), 3)
    if value is not None and CART_CURRENCY.fullmatch(currency):       # Meta wants a value with its currency
        out["value"], out["currency"] = round(value, 2), currency.upper()
    if _s(p.get("content_type"), 20) in CART_CONTENT_TYPES:
        out["content_type"] = _s(p["content_type"], 20)
    ids = p.get("content_ids")
    if isinstance(ids, list):
        ids = [_s(i, 40) for i in ids[:CART_MAX_ITEMS] if isinstance(i, (str, int)) and not isinstance(i, bool)]
        ids = [i for i in ids if CART_ID.fullmatch(i)]
        if ids:
            out["content_ids"] = ids
    lines = p.get("contents")
    if isinstance(lines, list):
        contents = []
        for c in lines[:CART_MAX_ITEMS]:
            if not isinstance(c, dict):
                continue
            cid, qty = _s(c.get("id"), 40), _num(c.get("quantity"), 1000)
            if not CART_ID.fullmatch(cid) or qty is None or qty != int(qty):
                continue
            line: dict[str, Any] = {"id": cid, "quantity": int(qty)}
            price = _num(c.get("item_price"), 100000)
            if price is not None:
                line["item_price"] = round(price, 2)
            contents.append(line)
        if contents:
            out["contents"] = contents
    n = _num(p.get("num_items"), 1000)
    if n is not None and n == int(n):
        out["num_items"] = int(n)
    return out


def _fbc(p: dict, url: str, now: float) -> str:
    """The page link's click is the truth about this visit, as on the store side
    (tracking.ingest_pixel_event): the _fbc cookie may still hold an older one (Dec 23 2026: 1 in 10
    landing events with a link click sent the previous click). The cookie stays when it holds that
    very click (it has the time first seen) or the link carries none. Never a stand-in or the
    Facebook browser's link tag."""
    cookie = attribution.real_fbc(p.get("fbc"))       # never cut
    click = attribution.fbclid_of(url)
    if not click or attribution.stand_in(click) or attribution.link_tag(click):
        return cookie
    if cookie and attribution.organic_fbclid(url):
        return cookie                   # an organic link (Instagram's bio link) never replaces an ad's click
    return cookie if cookie.split(".", 3)[-1] == click else attribution.make_fbc(click, now)


def build_event(p: dict, ip: str, user_agent: str, now: Optional[float] = None) -> Optional[dict]:
    """The Meta event for one landing-page post; None for a test copy.
    Raises ValueError on payloads we refuse."""
    now = now or time.time()
    name = _s(p.get("name"), 64)
    if name not in EVENTS:
        raise ValueError(f"unknown event {name!r}")
    event_id = _s(p.get("id"), 100)
    if not event_id:
        raise ValueError("missing event id")
    full = str(p.get("url") or "").strip()      # the fbclid is read from this, before any cutting
    url = full[:attribution.CLICK_MAX]
    if not url.startswith("https://"):
        raise ValueError("missing page url")
    if test_copy(full):
        return None
    ts = p.get("ts")
    at = float(ts) / 1000 if isinstance(ts, (int, float)) and ts > 0 else now
    at = now if at > now + 60 or at < now - MAX_AGE else at
    fbp = _s(p.get("fbp"), 100)
    event: dict[str, Any] = {
        "event_name": name,
        "event_time": int(at),
        "event_id": event_id,                 # the browser's eventID: Meta merges the pair
        "action_source": "website",
        "event_source_url": url,
        # external_id = this page's browser id: the store's events carry the same one once the
        # visitor clicks through (attribution.landing_fbp_of), so Meta ties the two sites together.
        "user_data": meta_capi.build_user_data(ip=_s(ip, 64), user_agent=_s(user_agent, 400),
                                               fbp=fbp, fbc=_fbc(p, full, now),
                                               external_ids=[fbp] if attribution.LANDING_FBP.fullmatch(fbp) else []),
    }
    if name not in NO_CUSTOM:
        custom: dict[str, Any] = {}
        if _s(p.get("content_name"), 120):
            custom["content_name"] = _s(p["content_name"], 120)
        try:
            pct = int(p.get("percent"))
            if 0 < pct <= 100:
                custom["percent"] = pct
        except (TypeError, ValueError):
            pass
        if name in CART_EVENTS:
            custom.update(_cart_data(p))
        if custom:
            event["custom_data"] = custom
    return event


# Dec 30 2026 (Marwan: "let's do whatever is best you think, just to protect us"): Meta put uro.getcoresupps.com
# in a health category (full block of its data from about Jan 27 2027) and loadvadv4gags.pages.dev on core
# setup. Core Club's sales all come from getcoresupps.com, so the UroControl landing pages stop sending Meta
# their page events: less health-category data in Core Club, so Meta has less reason to widen the block to
# the dataset or the store. Their events are still stored (status "kept") and the visit, its ad and its click
# still reach the store's events exactly as before. The pages' browser pixel comes off separately.
NO_META_HOSTS = frozenset({
    "uro.getcoresupps.com", "uroquiz.getcoresupps.com",
    "loadvadv2hy.pages.dev", "loadvadv4gags.pages.dev", "loadvusmtadv6hy.pages.dev", "loadvurocontrolsmnlp.pages.dev",
})
# Any UroControl page made later too (Page Ripper adds new ones: urocontrol-gag.pages.dev on Dec 30).
UROCONTROL_HOST = re.compile(r"uro(control|quiz|\.)")
KEPT = "kept"


def kept_from_meta(event: dict) -> bool:
    """A landing event from a page whose data no longer goes to Meta."""
    try:
        host = (urlparse(str(event.get("event_source_url") or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in NO_META_HOSTS or bool(UROCONTROL_HOST.search(host))


def keep(event: dict, client_id: str = "") -> None:
    """Store the event for the dashboard and our own checks, without sending it."""
    meta_capi._record(event, "landing", KEPT, "", meta_capi.primary_pixel()["pixel_id"], client_id)


async def send(event: dict, client_id: str = "") -> None:
    """To Core Club only: the pages' browser pixel is Core Club, so that is where
    the pair meets. A failure is recorded like any other and never retried in a loop."""
    if kept_from_meta(event):
        keep(event, client_id)
        return
    try:
        await meta_capi.send_event(event, source="landing", attempts=2,
                                   pixel=meta_capi.primary_pixel(), client_id=client_id)
    except meta_capi.MetaError:
        pass
