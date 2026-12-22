"""The Facebook browser swaps the fbclid of a link for a short tag of its own ("fbY2xjawUwwcxyWJ0"), and
some ad links hold a placeholder (?fbclid=fbclid). Neither is a click: a URL carrying one never wipes the
real click, or the ad, a browser already has."""
import asyncio
import time

import pytest

import db
import tracking
from test_easysell import easysell_order
from test_tracker import client, fresh_db, iso, meta, order, pixel, run_pending  # noqa: F401  (fixtures)

STORE = "https://getcoresupps.com/products/spermfuel"
REAL = "IwZXh0bgNhZW0BMABwZG9mBWZkaWQW" + "a" * 80
NEWER = "IwZXh0bgNhZW0BMABwZG9mBWZkaWQW" + "b" * 80
TAG = "fbY2xjawUwwcxyWJ0"
AD_A, AD_B = "120255536886340001", "120255536886340002"


def link(fbclid, ad_id="", **extra):
    ids = f"&utm_source=fb&utm_medium=paid&ad_id={ad_id}&campaign_id=120255536886350769" if ad_id else ""
    return f"{STORE}?fbclid={fbclid}{ids}" + "".join(f"&{k}={v}" for k, v in extra.items())


def visit(client, url, **payload):
    # The store pixel writes the URL's fbclid, whatever it is, into the _fbc cookie.
    fbclid = url.split("fbclid=")[1].split("&")[0]
    assert pixel(client, name="page_viewed", url=url, fbc=f"fb.1.{int(time.time() * 1000)}.{fbclid}",
                 **payload).status_code == 204
    run_pending(client)


def buy(client, meta, **over):
    pixel(client, name="checkout_started", url=STORE, fbc="", checkout={"token": "chk_abc", "email": "j@x.co"})
    run_pending(client)
    over.setdefault("created_at", iso(-1))              # placed after the visits above
    over.setdefault("processed_at", iso(-1))
    tracking.ingest_order(order(**over))
    asyncio.run(tracking.process_pending())
    bought = [e for e in meta.events if e["event_name"] == "Purchase"]
    assert len(bought) == 1
    return bought[0]["user_data"].get("fbc", ""), db.get_order("5550001")


def attribution_of(row):
    return tracking._record(row["attribution"])


@pytest.mark.parametrize("later", [
    link(TAG),                                  # a bare tag: the listicle's outbound link
    link(TAG, ad_id=AD_B),                      # a tag with ad parameters
    link("fbclid", ad_id=AD_B),                 # the placeholder
])
def test_a_later_tagged_link_leaves_the_real_click_and_its_ad(client, meta, later):
    visit(client, link(REAL, ad_id=AD_A))
    before = db.get_session("shopify-client-1")
    visit(client, later)
    after = db.get_session("shopify-client-1")
    for k in ("fbc", "ad_params", "ad_seen_at", "ad_history"):
        assert after[k] == before[k], k
    fbc, row = buy(client, meta)
    assert fbc.endswith("." + REAL)
    assert attribution_of(row)["ad_id"] == AD_A


def test_shopifys_record_of_the_tagged_page_leaves_the_real_click_and_its_ad(client, meta, monkeypatch):
    visit(client, link(REAL, ad_id=AD_A))
    visit(client, link(TAG))

    async def journey_for(o):
        return {"lastVisit": {"landingPage": link(TAG), "occurredAt": iso(0)}}
    monkeypatch.setattr(tracking, "journey_for", journey_for)
    fbc, row = buy(client, meta)
    assert fbc.endswith("." + REAL)
    assert attribution_of(row)["ad_id"] == AD_A


def test_a_tagged_first_link_sends_no_click_and_keeps_the_ad(client, meta):
    visit(client, link(TAG, ad_id=AD_A))
    assert not db.get_session("shopify-client-1")["fbc"]
    fbc, row = buy(client, meta)
    assert fbc == ""
    assert attribution_of(row)["ad_id"] == AD_A


def test_a_newer_real_click_still_replaces_an_older_one(client, meta):
    visit(client, link(REAL, ad_id=AD_A))
    time.sleep(0.02)
    visit(client, link(NEWER, ad_id=AD_B))
    fbc, row = buy(client, meta)
    assert fbc.endswith("." + NEWER)
    assert attribution_of(row)["ad_id"] == AD_B


def test_an_easysell_order_placed_on_the_tagged_link_still_finds_its_browser(client, meta):
    # The COD order carries only the page link, and that link holds the tag, not the click.
    visit(client, link(REAL, ad_id=AD_A))
    visit(client, link(TAG, ad_id=AD_A))
    db.upsert_session("shopify-client-1", landing_url="https://getcoresupps.com/pages/thanks")
    sess, how = tracking.match_session(easysell_order(url=link(TAG, ad_id=AD_A), ip="203.0.113.50"))
    assert how == "easysell_click" and sess["client_id"] == "shopify-client-1"
    assert sess["fbc"].endswith("." + REAL)
