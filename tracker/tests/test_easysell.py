"""The Iraq product pages sell through the EasySell COD Form app, which creates the order itself:
no checkout token, no landing_site, no browser_ip, no customer journey. What it leaves on the order is
the page's own link (`full_url`), the buyer's address (`IP Address`) and any cart attribute (fbp, fbc).
These tests tie such an order to the visit that saw the ad, so its Purchase carries the ad, the click,
the browser's ids, the IP and the user agent, exactly like a checkout order. Orders that are not EasySell
orders must behave as before (the rest of the suite covers them)."""
import asyncio
import json
import time
from urllib.parse import urlencode

import attribution
import db
import tracking
from test_tracker import fresh_db, meta, iso, order as web_order   # noqa: F401  (fixtures)

FBCLID = ("PAZXh0bgNhZW0BMABwZG9mAmZkaWQWUUbjohCU99NjM78tsbRVs4FBtgBNpmFkaWQBqzvGGW8JQXNydGMGYXBwX2lkDzEyNDAyNDU3NDI4"
          "NzQxNAABpzEy9xO5bhc1s-HqbXv_xGO3INJMb-RPen9Xj_0lC0t5SNvRuxmacUrkDnmh_aem_a1hoGGWsD6HJyzbJxGEVFg")
AD = {"utm_source": "facebook", "utm_medium": "paid", "utm_campaign": "Face Tightener Iraq", "utm_term": "B1",
      "utm_content": "3", "campaign_id": "120255536886350769", "adset_id": "120255536886400769",
      "ad_id": "120255536886340769", "utm_id": "120255536886350769", "fbclid": FBCLID}
PAGE = "https://getcoresupps.com/products/face-tightener-iq"
AD_URL = PAGE + "?" + urlencode(AD)
IP = "152.233.13.166"
UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 27_3 like Mac OS X) Instagram 459.1.0.33.64"
FBP = "fb.1.1797717251066.700116804"
CLICK_AT = time.time() - 120                   # never a fixed date: a click older than 7 days gets no sale


def easysell_order(oid=19149451690299, url=AD_URL, ip=IP, extra=None, **over):
    attrs = [{"name": "country", "value": "IQ"}, {"name": "shopify-cart-token", "value": "hWNKSzg5AEo0xoZRIInXAznG?key=6d37"},
             {"name": "full_url", "value": url}, {"name": "_", "value": "236"}, {"name": "IP Address", "value": ip}]
    fields = dict(id=oid, name="#c5340", source_name="4310925", tags="easysell_cod_form", checkout_token=None,
                  browser_ip=None, client_details={}, landing_site=None, email=None, phone="+9647701234567",
                  note_attributes=attrs + (extra or []), customer={"id": 999},
                  billing_address={"first_name": "Ali", "last_name": "H", "city": "Baghdad", "country_code": "IQ"},
                  line_items=[{"product_id": 15607424680189, "variant_id": 72449924497661, "quantity": 1, "price": "20.27"}],
                  total_price="20.27")
    fields.update(over)
    return web_order(**fields)


def seen_session(client_id="b41ad61e", **over):
    """The browser the Meta tracker custom pixel saw arrive on the ad: its click, ids, IP and user agent."""
    ad = attribution.with_landing(attribution.ad_params_from_url(AD_URL))
    fields = dict(fbp=FBP, fbc=f"fb.1.{int(CLICK_AT * 1000)}.{FBCLID}", ip=IP, user_agent=UA, landing_url=AD_URL,
                  arrival={"params": ad, "fbclid": FBCLID, "at": time.time() - 120})
    fields.update(over)
    return db.upsert_session(client_id, **fields)


def sent(meta_fake, name="Purchase"):
    return [e for e in meta_fake.events if e["event_name"] == name]


# --- reading what EasySell wrote ----------------------------------------------------

def test_the_page_link_is_not_cut_at_300_characters():
    o = easysell_order()
    assert len(AD_URL) > 300
    assert attribution.easysell_url(o) == AD_URL                      # fbclid, the last parameter, is whole
    assert attribution.fbclid_of(attribution.order_landing(o)) == FBCLID
    assert attribution.easysell_ip(o) == IP
    assert attribution.is_easysell(o) and not attribution.is_easysell(web_order())


def test_the_landing_site_is_filled_only_for_easysell_orders_without_one():
    filled = attribution.with_landing_site(easysell_order())
    assert filled["landing_site"] == AD_URL
    other = web_order()
    assert attribution.with_landing_site(other) is other                  # a checkout order is untouched
    own = easysell_order(landing_site="/products/x?utm_source=fb")
    assert attribution.with_landing_site(own)["landing_site"] == "/products/x?utm_source=fb"
    assert attribution.easysell_url(easysell_order(url="javascript:alert(1)")) == ""


def test_the_order_ip_is_the_easysell_attribute_when_shopify_has_none():
    assert tracking._order_browser(easysell_order())[0] == IP
    assert tracking._order_browser(web_order())[0] == "203.0.113.9"
    assert tracking._order_browser(easysell_order(browser_ip="198.51.100.4"))[0] == "198.51.100.4"


# --- tying the order to its visit ---------------------------------------------------

def test_the_ad_click_in_the_page_link_finds_the_browser():
    seen_session("the-browser")
    seen_session("someone-else", fbp="fb.1.1.9", fbc="fb.1.1.OTHERCLICK", ip="9.9.9.9", landing_url=PAGE, arrival=None)
    sess, how = tracking.match_session(easysell_order())
    assert how == "easysell_click" and sess["client_id"] == "the-browser"


def test_an_older_click_in_the_browsers_history_finds_it_too():
    seen_session("the-browser")
    newer = "IwNEWERCLICKaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    db.upsert_session("the-browser", fbc=f"fb.1.{int(time.time() * 1000)}.{newer}",
                      arrival={"params": attribution.with_landing(attribution.ad_params_from_url(
                          PAGE + "?" + urlencode({**AD, "fbclid": newer, "ad_id": "120255536886340999"}))),
                          "fbclid": newer, "at": time.time()})
    sess, how = tracking.match_session(easysell_order())          # the order came from the first click
    assert how == "easysell_click" and sess["client_id"] == "the-browser"


def test_the_cart_attribute_fbp_still_finds_the_browser_first():
    seen_session("the-browser")
    sess, how = tracking.match_session(easysell_order(extra=[{"name": "fbp", "value": FBP}]))
    assert how == "note_attributes" and sess["client_id"] == "the-browser"


def test_a_link_without_the_click_finds_the_browser_by_ip_and_page_only():
    plain = PAGE + "?variant=72449924497661"
    seen_session("the-browser", landing_url=plain)
    assert tracking.match_session(easysell_order(url=plain))[1] == "easysell_ip"
    assert tracking.match_session(easysell_order(url=plain, ip="1.2.3.4")) == ({}, "none")   # another buyer's IP
    seen_session("elsewhere", landing_url="https://getcoresupps.com/products/untamed-hunter", ip="5.5.5.5", arrival=None)
    assert tracking.match_session(easysell_order(url=PAGE + "?x=1", ip="5.5.5.5")) == ({}, "none")  # not this page
    db.upsert_session("old", fbp="fb.1.1.1", ip="6.6.6.6", user_agent="x", landing_url=plain)
    with db._lock:
        db._c().execute("UPDATE sessions SET last_seen=? WHERE client_id='old'", (time.time() - 5 * 3600,))
    assert tracking.match_session(easysell_order(url=plain, ip="6.6.6.6")) == ({}, "none")   # seen too long before


def test_a_checkout_order_never_matches_by_page_or_ip():
    seen_session("the-browser")
    assert tracking.match_session(web_order(checkout_token="nope", note_attributes=[], browser_ip="152.233.13.166",
                                            landing_site=AD_URL)) == ({}, "none")


# --- the Purchase -------------------------------------------------------------------

def test_the_purchase_carries_the_ad_the_click_and_the_browser(meta):
    seen_session()
    o = easysell_order(created_at=iso(60), processed_at=iso(60))
    db.upsert_order(o)
    assert asyncio.run(tracking.process_pending()) == {"sent": 1}
    ev = sent(meta)[0]
    ud = ev["user_data"]
    assert ev["event_id"] == "order_19149451690299"
    assert ev["action_source"] == "website"
    assert ev["event_source_url"] == AD_URL
    assert ud["client_ip_address"] == IP and ud["client_user_agent"] == UA
    assert ud["fbp"] == FBP and ud["fbc"].endswith("." + FBCLID)
    assert "external_id" in ud and "ph" in ud
    rec = json.loads(db.get_order("19149451690299")["attribution"])
    assert rec["meta"] and rec["click"] and rec["source"] == "browser"
    assert rec["ad_id"] == "120255536886340769" and rec["adset_id"] == "120255536886400769"
    assert rec["campaign_id"] == "120255536886350769"


def test_an_unmatched_ad_order_still_names_the_ad_and_sends_the_click_and_ip(meta):
    """Nothing was seen from this click (an ad blocker): the page link alone names the ad, and the order's IP rides."""
    o = easysell_order(created_at=iso(9 * 3600), processed_at=iso(9 * 3600))      # past every retry step: decide now
    db.upsert_order(o)
    assert asyncio.run(tracking.process_pending()) == {"sent": 1}
    ev = sent(meta)[0]
    assert ev["user_data"]["client_ip_address"] == IP
    assert ev["user_data"]["fbc"].endswith("." + FBCLID)
    rec = json.loads(db.get_order("19149451690299")["attribution"])
    assert rec["meta"] and rec["ad_id"] == "120255536886340769"


def test_an_easysell_order_with_no_ad_and_no_browser_is_still_one_plain_purchase(meta):
    o = easysell_order(url=PAGE + "?variant=1", ip="", created_at=iso(9 * 3600), processed_at=iso(9 * 3600))
    db.upsert_order(o)
    assert asyncio.run(tracking.process_pending()) == {"sent": 1}
    ev = sent(meta)
    assert len(ev) >= 1
    assert ev[0]["action_source"] == "other" and "client_ip_address" not in ev[0]["user_data"]
    assert not json.loads(db.get_order("19149451690299")["attribution"])["meta"]


def test_one_purchase_per_order_per_pixel(meta):
    seen_session()
    db.upsert_order(easysell_order(created_at=iso(60), processed_at=iso(60)))
    asyncio.run(tracking.process_pending())
    row = db.get_order("19149451690299")
    asyncio.run(tracking.process_order(row, force=True, source="manual"))
    by_pixel = {}
    for pid, _, names in meta.calls:
        by_pixel[pid] = by_pixel.get(pid, 0) + names.count("Purchase")
    assert by_pixel and all(n == 1 for n in by_pixel.values())      # a resend never doubles it (same event id)
