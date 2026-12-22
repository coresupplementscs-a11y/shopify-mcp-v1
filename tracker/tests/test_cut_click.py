"""A cut click ID matches nothing and Meta flags it, so none is ever sent. Shopify cuts landing_site at
255 characters; our own code must not cut an fbc or fbclid at all (read first, 2000 at most, else none)."""
import asyncio
import json
import time

import attribution
import db
import evoria
import landing
import meta_capi
import tracking
from test_easysell import easysell_order
from test_tracker import client, fresh_db, meta, order, pixel, run_pending  # noqa: F401  (fixtures)

LONG = "IwZXh0bgNhZW0BMABwZG9mBWZkaWQW" + "a" * 500           # 530 characters
TOO_LONG = "IwZXh0bgNhZW0BMABwZG9mBWZkaWQW" + "b" * 2100
STORE = "https://getcoresupps.com/products/spermfuel"
PAGE = "https://fertilityinmen.netlify.app/"


def cut_site(length=255):
    full = ("/products/spermfuel?utm_source=fb&utm_medium=paid_social&utm_campaign=sperm&ad_id=120250787597660001"
            "&campaign_id=120250787597660002&fbclid=IwZXh0bgNhZW0BMABwZG9mBWZkaWQW" + "c" * 300)
    return full[:length]


def shop_order(**over):
    over.setdefault("landing_site", cut_site())
    over.setdefault("checkout_token", "chk_none")
    return order(**over)


def test_a_cut_landing_page_gives_no_click_but_still_names_the_ad():
    o = shop_order()
    assert len(o["landing_site"]) == 255
    d = attribution.resolve(o, {})
    assert d["fbc"] == ""
    assert d["attribution"]["ad_id"] == "120250787597660001"
    assert tracking.fbc_from_landing_site(o) == ""
    assert "fbc" not in tracking.build_order_event(o, "purchase", {})["user_data"]


def test_a_whole_landing_page_still_gives_its_click():
    o = shop_order(landing_site="/products/spermfuel?utm_source=fb&ad_id=1&fbclid=IwZXh0bgNhZW0BMABwZG9mBWZkaWQW")
    assert attribution.resolve(o, {})["fbc"].endswith(".IwZXh0bgNhZW0BMABwZG9mBWZkaWQW")
    assert tracking.fbc_from_landing_site(o).endswith(".IwZXh0bgNhZW0BMABwZG9mBWZkaWQW")


def test_an_easysell_page_link_is_whole_at_any_length():
    # Not Shopify's landing_site: the page's own link, never cut at 255, and read before any limit.
    url = "https://getcoresupps.com/products/face-tightener-iq?ad_id=1&x=" + "y" * 2000 + "&fbclid=" + LONG
    o = easysell_order(url=url)
    assert attribution.easysell_url(o) == url
    assert attribution.resolve(o, {})["fbc"].endswith("." + LONG)


def test_an_order_notes_fbc_is_not_cut():
    o = order(note_attributes=[{"name": "fbc", "value": "fb.1.1797000000000." + LONG}])
    assert attribution.note_attributes(o)["fbc"].endswith("." + LONG)


def test_the_stores_cookie_and_link_clicks_go_whole(client, meta):
    cookie = "fb.1.%d.%s" % (int(time.time() * 1000), LONG)
    pixel(client, name="page_viewed", url=STORE, fbc=cookie, cid="a")
    pixel(client, name="page_viewed", url=STORE + "?fbclid=" + LONG, fbc="", cid="b")
    pixel(client, name="page_viewed", url=STORE + "?x=" + "y" * 1100 + "&fbclid=" + LONG, fbc="", cid="c")
    run_pending(client)
    assert len(meta.events) == 3
    for e in meta.events:
        assert e["user_data"]["fbc"].endswith("." + LONG)
    assert meta.events[2]["event_source_url"].endswith("&fbclid=" + LONG)


def test_a_click_too_long_to_keep_is_not_sent_at_all(client, meta):
    pixel(client, name="page_viewed", url=STORE + "?fbclid=" + TOO_LONG, cid="a",
          fbc="fb.1.%d.%s" % (int(time.time() * 1000), TOO_LONG))
    run_pending(client)
    assert "fbc" not in meta.events[0]["user_data"]
    assert attribution.real_fbc("fb.1.1797000000000." + TOO_LONG) == ""


def test_the_landing_pages_clicks_go_whole():
    now = time.time()
    base = {"name": "PageView", "id": "p1", "ts": int(now * 1000), "fbp": "fb.1.10.99999"}
    cookie = landing.build_event({**base, "url": PAGE, "fbc": f"fb.1.{int(now * 1000)}.{LONG}"}, "1.2.3.4", "UA")
    assert cookie["user_data"]["fbc"].endswith("." + LONG)
    deep = landing.build_event({**base, "url": PAGE + "?x=" + "y" * 1100 + "&fbclid=" + LONG}, "1.2.3.4", "UA")
    assert deep["user_data"]["fbc"].endswith("." + LONG)
    # The fbclid is read from the whole address, even past the length the page address is kept at.
    past = landing.build_event({**base, "url": PAGE + "?x=" + "y" * 2100 + "&fbclid=" + LONG}, "1.2.3.4", "UA")
    assert past["user_data"]["fbc"].endswith("." + LONG)
    none = landing.build_event({**base, "url": PAGE + "?fbclid=" + TOO_LONG}, "1.2.3.4", "UA")
    assert "fbc" not in none["user_data"]


def test_evorias_clicks_go_whole(monkeypatch):
    monkeypatch.setattr(evoria, "_ready", False)            # this test's own database
    evoria.init()
    now = time.time()
    base = {"name": "page_viewed", "id": "e1", "ts": int(now * 1000), "fbp": "fb.1.10.99"}
    url = f"https://{evoria.STORE_HOST}/products/x"
    cookie = evoria.ingest_pixel({**base, "cid": "a", "url": url, "fbc": f"fb.1.{int(now * 1000)}.{LONG}"},
                                 "1.2.3.4", "Mozilla/5.0")
    assert cookie["user_data"]["fbc"].endswith("." + LONG)
    link = evoria.ingest_pixel({**base, "cid": "b", "url": url + "?x=" + "y" * 1100 + "&fbclid=" + LONG},
                               "1.2.3.4", "Mozilla/5.0")
    assert link["user_data"]["fbc"].endswith("." + LONG)
    assert evoria._lasso_fbclid(order(note_attributes=[{"name": "fbclid", "value": LONG}])) == LONG
